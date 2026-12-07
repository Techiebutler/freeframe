"""What the database holds about a project's watched folders, for the API and the importer.

The path rules live in `media_source`; this module is the part that needs a session: the
limit an administrator set on a project, which of a project's folders would cover the same
files, and the figures the settings page shows for each folder.
"""
import uuid
from typing import Optional

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from ..models.asset import Asset, AssetVersion, MediaFile
from ..models.media_source import (
    ProjectMediaScope, WatchedFileStatus, WatchedFolder, WatchedFolderFile,
)
from ..schemas.media_source import (
    WatchedFolderCounts, WatchedFolderResponse, WatchedFoldersResponse,
)
from . import media_source as source

# What one project may watch. Each folder is scanned on its own, and the page lists them all.
MAX_FOLDERS_PER_PROJECT = 100
# Sub-folders the picker lists at once.
BROWSE_LIMIT = 500

OUTSIDE_SCOPE_MESSAGE = (
    "This folder is outside the area available to this project. "
    "Ask an administrator to change the limit."
)

_LAST_IMPORT_ERROR_CHARS = 500


def lock_project_watched_folders(db: Session, project_id: uuid.UUID) -> None:
    """Serialize changes to one project's watched folders until the caller's transaction ends.

    The overlap rule is checked against the project's other folders, so two requests that each
    add a folder the other overlaps would both pass it. The unique index only catches the
    identical path.
    """
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"watched-folders:{project_id}"},
    )


def get_scope(db: Session, project_id: uuid.UUID) -> Optional[str]:
    """The folder an administrator limited the project to, or None for the whole root."""
    row = (
        db.query(ProjectMediaScope.relative_path)
        .filter(ProjectMediaScope.project_id == project_id)
        .first()
    )
    return row[0] if row else None


def scope_allows(scope: Optional[str], path: str) -> bool:
    return scope is None or source.is_within(path, scope)


def project_folders(db: Session, project_id: uuid.UUID) -> list[WatchedFolder]:
    return (
        db.query(WatchedFolder)
        .filter(WatchedFolder.project_id == project_id)
        .order_by(WatchedFolder.relative_path, WatchedFolder.created_at)
        .all()
    )


def covering_folder(folders: list[WatchedFolder], file_path: str) -> Optional[WatchedFolder]:
    """The enabled folder that imports `file_path`. Folders of one project never overlap, so
    there is at most one."""
    for folder in folders:
        if folder.enabled and source.folder_covers_file(
            folder.relative_path, folder.include_subfolders, file_path
        ):
            return folder
    return None


# ── Overlaps ─────────────────────────────────────────────────────────────────

def describe_path(path: str) -> str:
    return "the media folder itself" if path == "" else f"'{path}'"


def _at_sentence_start(text_: str) -> str:
    # Not str.capitalize(): it would lower-case the rest of a path.
    return text_[:1].upper() + text_[1:]


def find_conflict(
    folders: list[WatchedFolder],
    path: str,
    recursive: bool,
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[WatchedFolder]:
    """A folder of the project that would cover files `path` also covers, enabled or not.

    Disabled ones count: turning one back on must not be able to create the overlap that
    was refused when it was added.
    """
    for other in folders:
        if exclude_id is not None and other.id == exclude_id:
            continue
        if source.folders_overlap(path, recursive, other.relative_path, other.include_subfolders):
            return other
    return None


def conflict_message(path: str, recursive: bool, other: WatchedFolder) -> str:
    if other.relative_path == path:
        return f"This project already watches {describe_path(path)}."
    if other.include_subfolders and source.is_within(path, other.relative_path):
        return (
            f"{_at_sentence_start(describe_path(other.relative_path))} already includes its "
            f"subfolders, so it covers {describe_path(path)}."
        )
    return (
        f"Including the subfolders would also cover {describe_path(other.relative_path)}, "
        "which this project already watches."
    )


# ── What the page shows ──────────────────────────────────────────────────────

def folder_counts(db: Session, project_id: uuid.UUID) -> dict[uuid.UUID, WatchedFolderCounts]:
    rows = (
        db.query(
            WatchedFolderFile.watched_folder_id, WatchedFolderFile.status, func.count()
        )
        .filter(
            WatchedFolderFile.project_id == project_id,
            WatchedFolderFile.watched_folder_id.isnot(None),
        )
        .group_by(WatchedFolderFile.watched_folder_id, WatchedFolderFile.status)
        .all()
    )
    counts: dict[uuid.UUID, WatchedFolderCounts] = {}
    for folder_id, file_status, total in rows:
        if file_status in WatchedFileStatus.ALL:
            entry = counts.setdefault(folder_id, WatchedFolderCounts())
            setattr(entry, file_status, int(total))
    for folder_id, total in (
        db.query(WatchedFolderFile.watched_folder_id, func.count())
        .join(AssetVersion, AssetVersion.id == WatchedFolderFile.version_id)
        .join(Asset, Asset.id == AssetVersion.asset_id)
        .join(MediaFile, MediaFile.version_id == AssetVersion.id)
        .filter(
            WatchedFolderFile.project_id == project_id,
            WatchedFolderFile.watched_folder_id.isnot(None),
            WatchedFolderFile.status == WatchedFileStatus.imported,
            AssetVersion.deleted_at.is_(None),
            Asset.deleted_at.is_(None),
            MediaFile.s3_key_raw.isnot(None),
        )
        .group_by(WatchedFolderFile.watched_folder_id)
        .all()
    ):
        counts.setdefault(folder_id, WatchedFolderCounts()).copied = int(total)
    return counts


def retry_in_new_mode(db: Session, folder_id: uuid.UUID) -> None:
    """After a folder's storage mode was switched: its files that failed are tried again at
    once, since the other mode may be what they needed, and so are the copies that could not be
    turned into links. The caller commits."""
    db.query(WatchedFolderFile).filter(
        WatchedFolderFile.watched_folder_id == folder_id,
        WatchedFolderFile.status == WatchedFileStatus.failed,
    ).update(
        {WatchedFolderFile.attempts: 0, WatchedFolderFile.next_attempt_at: None},
        synchronize_session=False,
    )
    db.query(WatchedFolderFile).filter(
        WatchedFolderFile.watched_folder_id == folder_id,
        WatchedFolderFile.status == WatchedFileStatus.imported,
        WatchedFolderFile.last_error.isnot(None),
    ).update(
        {WatchedFolderFile.last_error: None, WatchedFolderFile.next_attempt_at: None},
        synchronize_session=False,
    )


def kept_copy_reasons(db: Session, project_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """Why a folder's newest copy that could not be turned into a link stays a copy, as
    "path: reason"."""
    rows = (
        db.query(
            WatchedFolderFile.watched_folder_id,
            WatchedFolderFile.relative_path,
            WatchedFolderFile.last_error,
        )
        .filter(
            WatchedFolderFile.project_id == project_id,
            WatchedFolderFile.status == WatchedFileStatus.imported,
            WatchedFolderFile.last_error.isnot(None),
            WatchedFolderFile.watched_folder_id.isnot(None),
        )
        .distinct(WatchedFolderFile.watched_folder_id)
        .order_by(WatchedFolderFile.watched_folder_id, WatchedFolderFile.updated_at.desc())
        .all()
    )
    return {
        folder_id: f"{path}: {reason}"[:_LAST_IMPORT_ERROR_CHARS]
        for folder_id, path, reason in rows
    }


def last_import_errors(db: Session, project_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """The newest failed file of each folder, as "path: reason"."""
    rows = (
        db.query(
            WatchedFolderFile.watched_folder_id,
            WatchedFolderFile.relative_path,
            WatchedFolderFile.last_error,
        )
        .filter(
            WatchedFolderFile.project_id == project_id,
            WatchedFolderFile.status == WatchedFileStatus.failed,
            WatchedFolderFile.watched_folder_id.isnot(None),
        )
        .distinct(WatchedFolderFile.watched_folder_id)
        .order_by(WatchedFolderFile.watched_folder_id, WatchedFolderFile.updated_at.desc())
        .all()
    )
    return {
        folder_id: f"{path}: {reason or 'import failed'}"[:_LAST_IMPORT_ERROR_CHARS]
        for folder_id, path, reason in rows
    }


def live_problems(
    scope: Optional[str], paths: list[str]
) -> tuple[bool, dict[str, Optional[str]]]:
    """Whether the root is mounted, and what is wrong with each folder right now."""
    root_ok = source.root_available()
    problems: dict[str, Optional[str]] = {}
    for path in paths:
        if not scope_allows(scope, path):
            problems[path] = OUTSIDE_SCOPE_MESSAGE
        else:
            problems[path] = source.folder_problem(path)
    return root_ok, problems


def check_live(scope: Optional[str], items: list[WatchedFolderResponse]) -> bool:
    """Put what is wrong with each folder right now into its `error`, and say whether the
    root is mounted.

    A mount that fails, a folder that is deleted or a limit that is set shows at once, without
    waiting for the importer's next pass. What this does not find is left as the last scan
    remembered it: that is where a scan that found too many videos, or took too long, is said.
    It reads the file system, so it goes through `source.bounded` and runs after the request
    has let go of its database session. A mount that does not answer is said so on every folder.
    """
    try:
        root_ok, problems = source.bounded(live_problems, scope, [i.path for i in items])
    except source.MediaSourceError as exc:
        for item in items:
            item.error = exc.message
        return True
    for item in items:
        item.error = problems.get(item.path) or item.error
    return root_ok


def to_response(
    folder: WatchedFolder,
    *,
    counts: dict[uuid.UUID, WatchedFolderCounts],
    failures: dict[uuid.UUID, str],
    kept_copies: Optional[dict[uuid.UUID, str]] = None,
) -> WatchedFolderResponse:
    """The folder as the database knows it. `error` is only what the last scan remembered;
    `check_live` adds what the file system says now."""
    return WatchedFolderResponse(
        id=folder.id,
        project_id=folder.project_id,
        path=folder.relative_path,
        enabled=folder.enabled,
        include_subfolders=folder.include_subfolders,
        storage_mode=folder.storage_mode,
        error=folder.last_error,
        last_scan_at=folder.last_scan_at,
        last_import_error=failures.get(folder.id),
        kept_copy_reason=(kept_copies or {}).get(folder.id),
        counts=counts.get(folder.id) or WatchedFolderCounts(),
        created_at=folder.created_at,
    )


def overview(db: Session, project_id: uuid.UUID) -> WatchedFoldersResponse:
    scope = get_scope(db, project_id)
    folders = project_folders(db, project_id)
    counts = folder_counts(db, project_id) if folders else {}
    failures = last_import_errors(db, project_id) if folders else {}
    kept = kept_copy_reasons(db, project_id) if folders else {}
    return WatchedFoldersResponse(
        root_available=True,
        scope_path=scope,
        folders=[
            to_response(f, counts=counts, failures=failures, kept_copies=kept) for f in folders
        ],
    )


def folder_view(db: Session, folder: WatchedFolder) -> WatchedFolderResponse:
    return to_response(
        folder,
        counts=folder_counts(db, folder.project_id),
        failures=last_import_errors(db, folder.project_id),
        kept_copies=kept_copy_reasons(db, folder.project_id),
    )
