"""The importer behind watched folders: it turns the videos of a project's folders into assets.

One pass (`run_pass`) does four things, in this order:

1. Discovery. Each enabled folder that is due is scanned, and what the scan saw is written to
   the import ledger (`WatchedFolderFile`): new files as `pending`, files that changed as
   pending again, and files that disappeared before being imported forgotten. A file is
   imported only once its size and modification time have stayed the same for
   MEDIA_IMPORT_STABLE_SECONDS, so a copy that is still going is left alone.
2. Housekeeping. Ledger rows no folder watches any more are dropped.
3. Copies to links. A folder switched from copy to link mode has files it already copied into
   storage. Each one whose file on the server is still the one that was copied, and that a
   browser plays as it is, becomes a link and its copy is deleted (`_relink`); the others stay
   copies, with the reason on the folder's page.
4. Import. Files that are due are taken one at a time. In link mode (the default of a folder)
   nothing is copied: the file is read to learn what it is and to take one thumbnail frame, and
   the asset is created `ready` at once, pointing at the file where it is (`_link_file`). In
   copy mode they are sent to storage with the same steps as a browser upload: an asset and a
   version are created, the original goes to S3 as a multipart upload, the version is claimed
   as `processing` and the transcode is queued. The source file is only ever read.

Properties this module is built to keep:

* A restart never duplicates anything. In copy mode the multipart upload is created first, then
  one transaction writes the asset, the version, its media file and the link from the ledger
  row, so a crash leaves either nothing the database knows of (the stale-upload reaper aborts
  the orphan multipart) or a version the ledger row points at, which the next pass resumes from
  the parts storage already holds. The row turns `imported`, in the transaction that claims the
  version, and a file that is `imported` is never imported again for the same content. In link
  mode one transaction writes everything, the `imported` row included.
* Every file is opened through `media_source.open_source_file`, so links are never followed,
  and the folder that covers it, the project's role-independent limit and the project itself are
  checked again while the file is going out, so disabling or removing a folder, or deleting the
  project, stops the transfer within seconds. What was sent stays where it is for a resume.
* No database transaction is held while a file or storage is being read or written. Every step
  opens a short session of its own through `session_factory` and closes it.
* A file or storage that fails is retried later with a growing delay and the reason is kept on
  the ledger row, where the settings page shows it. One bad file never blocks the others.

The functions are lock-agnostic: `tasks.media_import_tasks` makes sure only one pass runs.
"""
import logging
import os
import re
import time
import unicodedata
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator, Optional

from botocore.exceptions import BotoCoreError, ClientError
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import exists, func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session

from ..config import settings
from ..database import SessionLocal
from ..models.asset import (
    Asset, AssetType, AssetVersion, FileType, MediaFile, ProcessingStatus,
)
from ..models.media_source import (
    ProjectMediaScope, StorageMode, WatchedFileStatus, WatchedFolder, WatchedFolderFile,
)
from ..models.project import Project, ProjectMember, ProjectRole
from ..models.user import User, UserStatus
from ..tasks.cleanup_tasks import _dispose_version_files, _strip_asset_with_no_versions
from . import linked_media
from . import media_source as source
from . import s3_service
from .storage import choose_part_size, upload_guard_error
from .versions import next_version_number
from .watched_folders import (
    OUTSIDE_SCOPE_MESSAGE, covering_folder, get_scope, project_folders, scope_allows,
)

log = logging.getLogger("celery.media_import")

SessionFactory = Callable[[], Session]
Clock = Callable[[], float]
Dispatch = Callable[[uuid.UUID, uuid.UUID], None]
# (project, asset, version) of a linked file that is ready as soon as it is imported.
Announce = Callable[[uuid.UUID, uuid.UUID, uuid.UUID], None]

# A scan of one folder that takes longer than this stops and says so: a tree that big needs a
# narrower folder, and the other folders are waiting.
SCAN_TIME_LIMIT_SECONDS = 300
# Videos written to the ledger per transaction.
SCAN_WRITE_CHUNK = 500
# While a file is going to storage its project, its folder and its version are looked at again
# this often.
HEARTBEAT_SECONDS = 15.0
# A failed file is tried again after 60 s, then 2, 4, 8 ... minutes, never later than 6 hours.
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600
# Storage refusing this many files in a row ends the pass rather than being asked for every
# file there is.
STORAGE_FAILURES_BEFORE_STOP = 3
# Rows the housekeeping step forgets per pass.
FORGET_BATCH = 1000
ERROR_CHARS = 500

VANISHED_MESSAGE = (
    "This file is no longer in the watched folder. The import resumes if it comes back."
)
NO_AUTHOR_MESSAGE = (
    "No active owner or editor of the project can take this import. "
    "Add one, or ask an administrator."
)
UNSUPPORTED_MESSAGE = "This file type is not supported."
UNEXPECTED_MESSAGE = "The import failed unexpectedly."
SCAN_FAILED_MESSAGE = "The folder could not be scanned."
STORAGE_SILENT_MESSAGE = "Storage did not answer."

# Copies a pass turns into links at most, before it imports anything. Each is quick: a sample of
# the file, ffprobe and, without a thumbnail, one frame.
RELINK_PER_PASS = 50
# A copy kept for a reason that may pass (the file is changing or missing, storage or the mount
# failed) is looked at again after this.
RELINK_RETRY = timedelta(hours=1)

KEPT_PREFIX = "Kept as a copy: "
KEPT_GONE_MESSAGE = KEPT_PREFIX + "the file is no longer in the folder."
KEPT_CHANGED_MESSAGE = KEPT_PREFIX + "the file in the folder is no longer the one that was copied."
KEPT_CHANGING_MESSAGE = KEPT_PREFIX + "the file is being changed. It is looked at again later."

# What the importer works on. `imported` is the memory that stops a second import.
WORK_STATUSES = (
    WatchedFileStatus.pending, WatchedFileStatus.importing, WatchedFileStatus.failed,
)


class _PassOver(Exception):
    """The rest of this pass cannot go ahead: nothing is mounted, or storage keeps refusing."""


class _Paused(Exception):
    """Leave this file for a later pass. Its state is already what a resume needs."""


class _Failed(Exception):
    """This attempt failed in a way waiting may fix. The version stays, so a retry resumes it."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _Restart(_Failed):
    """The version cannot be resumed (storage lost it, or holds it in a form that cannot be
    completed): drop it, and start again after the delay."""


class _Changed(Exception):
    """The file is no longer what the ledger row says. `state` is (size, mtime_ns) now."""

    def __init__(self, state: tuple[int, int]):
        super().__init__("the file changed")
        self.state = state


@dataclass
class PassStats:
    """What one pass did, for the log and for the task's result."""
    folders: int = 0
    queued: int = 0
    changed: int = 0
    imported: int = 0
    failed: int = 0
    paused: int = 0
    forgotten: int = 0
    # Copies turned into links, and copies that had to stay copies.
    relinked: int = 0
    kept_copies: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Pass:
    factory: SessionFactory
    clock: Clock
    dispatch: Dispatch
    announce: Announce
    stats: PassStats = field(default_factory=PassStats)
    # When no new work is started and a transfer pauses at its next part.
    deadline: float = 0.0
    # Ledger rows already tried in this pass: each gets one attempt per pass.
    seen: set = field(default_factory=set)
    storage_failures: int = 0

    def out_of_time(self) -> bool:
        return self.clock() >= self.deadline


@dataclass(frozen=True)
class _Folder:
    """A watched folder as a scan sees it. Scanning takes no transaction, so this is a copy."""
    id: uuid.UUID
    project_id: uuid.UUID
    path: str
    recursive: bool
    scope: Optional[str]


@dataclass
class _VersionInfo:
    version_id: uuid.UUID
    asset_id: uuid.UUID
    status: ProcessingStatus
    deleted: bool
    upload_id: Optional[str]
    chunk_size: Optional[int]
    s3_key: Optional[str]
    file_size: Optional[int]


@dataclass
class _Job:
    """One ledger row being imported: what it said when it was taken, and what is known since."""
    row_id: uuid.UUID
    project_id: uuid.UUID
    path: str
    size: int
    mtime_ns: int
    fingerprint: Optional[str]
    version: Optional[_VersionInfo]
    attempts: int
    # How the folder that covers the file imports it, when the job was taken.
    mode: str = StorageMode.copy

def _now() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def _session(factory: SessionFactory) -> Iterator[Session]:
    db = factory()
    try:
        yield db
    finally:
        db.close()


def _backoff(attempts: int) -> timedelta:
    seconds = BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0))
    return timedelta(seconds=min(seconds, BACKOFF_MAX_SECONDS))


def _describe(exc: BaseException) -> str:
    """What to tell the folder's owner about an exception. Never an S3 key or a server path."""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", "") or "error")
        return f"Storage refused the request ({code})."
    if isinstance(exc, BotoCoreError):
        return STORAGE_SILENT_MESSAGE
    if isinstance(exc, source.MediaSourceError):
        return exc.message
    if isinstance(exc, OSError):
        return "The file could not be read."
    return UNEXPECTED_MESSAGE


def _quietly(fn: Callable, *args) -> None:
    try:
        fn(*args)
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup, the reaper is the backstop
        log.warning("watched folder import: %s failed: %s", getattr(fn, "__name__", fn), exc)


# ── Discovery ────────────────────────────────────────────────────────────────

def _due_folders(ctx: _Pass) -> list[_Folder]:
    """Enabled folders of live projects that were not scanned in the last half interval, the
    one waiting longest first. The half interval keeps a pass that starts a little early from
    skipping a folder until the next."""
    due_before = _now() - timedelta(seconds=settings.media_import_scan_interval_seconds / 2)
    with _session(ctx.factory) as db:
        rows = (
            db.query(
                WatchedFolder.id, WatchedFolder.project_id, WatchedFolder.relative_path,
                WatchedFolder.include_subfolders, ProjectMediaScope.relative_path,
            )
            .join(Project, Project.id == WatchedFolder.project_id)
            .outerjoin(ProjectMediaScope, ProjectMediaScope.project_id == WatchedFolder.project_id)
            .filter(
                WatchedFolder.enabled.is_(True),
                Project.deleted_at.is_(None),
                or_(
                    WatchedFolder.last_scan_at.is_(None),
                    WatchedFolder.last_scan_at <= due_before,
                ),
            )
            .order_by(
                WatchedFolder.last_scan_at.asc().nullsfirst(),
                WatchedFolder.created_at,
                WatchedFolder.id,
            )
            .all()
        )
    return [_Folder(*row) for row in rows]


def _record_scan(ctx: _Pass, folder: _Folder, error: Optional[str]) -> None:
    with _session(ctx.factory) as db:
        db.query(WatchedFolder).filter(WatchedFolder.id == folder.id).update(
            {
                "last_scan_at": _now(),
                "last_error": error[:ERROR_CHARS] if error else None,
                # A scan is not a change of the folder's settings.
                "updated_at": WatchedFolder.updated_at,
            },
            synchronize_session=False,
        )
        db.commit()
    ctx.stats.folders += 1


def _mark_changed(row: WatchedFolderFile, video: source.FoundVideo, now: datetime) -> None:
    """The file at this path is not the one the row described: wait for it to settle again."""
    row.size_bytes = video.size
    row.mtime_ns = video.mtime_ns
    row.stable_since = now
    row.fingerprint = None
    row.updated_at = now
    if row.status == WatchedFileStatus.failed:
        row.status = WatchedFileStatus.pending
        row.attempts = 0
        row.next_attempt_at = None
        row.last_error = None


def _write_found(
    ctx: _Pass, folder: _Folder, videos: list[source.FoundVideo]
) -> Optional[tuple[int, int]]:
    """Record one chunk of a scan in the ledger: (new files, changed files).

    None when the folder, its project or the project's limit changed while the scan was
    running; the rest of that scan is then dropped and the next pass does it again. The folder
    row is locked for the chunk, so removing or disabling it waits for the chunk and then wins.
    """
    now = _now()
    with _session(ctx.factory) as db:
        current = (
            db.query(WatchedFolder).filter(WatchedFolder.id == folder.id).with_for_update().first()
        )
        if (
            current is None
            or not current.enabled
            or current.relative_path != folder.path
            or current.include_subfolders != folder.recursive
            or not _project_live(db, folder.project_id)
            or get_scope(db, folder.project_id) != folder.scope
        ):
            return None
        folder_id = current.id
        known: dict[str, list[WatchedFolderFile]] = defaultdict(list)
        for row in (
            db.query(WatchedFolderFile)
            .filter(
                WatchedFolderFile.project_id == folder.project_id,
                WatchedFolderFile.relative_path.in_([v.path for v in videos]),
            )
            .all()
        ):
            known[row.relative_path].append(row)

        new_rows: list[dict] = []
        changed = 0
        for video in videos:
            if video.size <= 0:
                continue
            rows = known.get(video.path, [])
            seen_state = (video.size, video.mtime_ns)
            open_row = next((r for r in rows if r.status != WatchedFileStatus.imported), None)
            if open_row is not None:
                if (open_row.size_bytes, open_row.mtime_ns) != seen_state:
                    changed += 1
                    _mark_changed(open_row, video, now)
                if (
                    open_row.status == WatchedFileStatus.failed
                    and open_row.watched_folder_id != folder_id
                ):
                    # The folder was removed and added again, perhaps in the other mode, which
                    # may be what this file needed: try it now rather than after its delay.
                    open_row.attempts = 0
                    open_row.next_attempt_at = None
                open_row.watched_folder_id = folder_id
                continue
            twin = next((r for r in rows if (r.size_bytes, r.mtime_ns) == seen_state), None)
            if twin is not None:
                # Already imported, and still as it was: only keep track of who watches it.
                twin.watched_folder_id = folder_id
                continue
            new_rows.append({
                "id": uuid.uuid4(),
                "project_id": folder.project_id,
                "watched_folder_id": folder_id,
                "relative_path": video.path,
                "size_bytes": video.size,
                "mtime_ns": video.mtime_ns,
                "stable_since": now,
                "status": WatchedFileStatus.pending,
                "attempts": 0,
            })
        queued = 0
        if new_rows:
            inserted = db.execute(
                pg_insert(WatchedFolderFile.__table__)
                .values(new_rows)
                .on_conflict_do_nothing()
                .returning(WatchedFolderFile.__table__.c.id)
            ).all()
            queued = len(inserted)
        db.commit()
    return queued, changed


def _forget_vanished(ctx: _Pass, folder: _Folder, found: set[str]) -> int:
    """After a scan that saw the whole folder: drop the files that were waiting to be imported
    and are not there any more. A file with a version in storage is left to the importer, which
    knows how to give it up."""
    with _session(ctx.factory) as db:
        gone = [
            row_id
            for row_id, path in (
                db.query(WatchedFolderFile.id, WatchedFolderFile.relative_path)
                .filter(
                    WatchedFolderFile.watched_folder_id == folder.id,
                    WatchedFolderFile.status.in_(
                        (WatchedFileStatus.pending, WatchedFileStatus.failed)
                    ),
                    WatchedFolderFile.version_id.is_(None),
                )
                .all()
            )
            if path not in found
        ]
        for start in range(0, len(gone), FORGET_BATCH):
            db.query(WatchedFolderFile).filter(
                WatchedFolderFile.id.in_(gone[start:start + FORGET_BATCH]),
                WatchedFolderFile.status.in_(
                    (WatchedFileStatus.pending, WatchedFileStatus.failed)
                ),
                WatchedFolderFile.version_id.is_(None),
            ).delete(synchronize_session=False)
        db.commit()
    return len(gone)


def _scan_one(ctx: _Pass, folder: _Folder) -> None:
    if folder.scope is not None and not scope_allows(folder.scope, folder.path):
        _record_scan(ctx, folder, OUTSIDE_SCOPE_MESSAGE)
        return
    try:
        scan = source.scan_folder(
            folder.path,
            recursive=folder.recursive,
            max_files=settings.media_import_max_files_per_folder,
            deadline=time.monotonic() + SCAN_TIME_LIMIT_SECONDS,
        )
    except source.MediaSourceError as exc:
        if exc.code == "not_mounted":
            raise _PassOver() from None
        _record_scan(ctx, folder, exc.message)
        return
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001 - one folder must not stop the others
        log.exception("watched folder %s: the scan failed", folder.id)
        _record_scan(ctx, folder, SCAN_FAILED_MESSAGE)
        return

    try:
        for start in range(0, len(scan.videos), SCAN_WRITE_CHUNK):
            written = _write_found(ctx, folder, scan.videos[start:start + SCAN_WRITE_CHUNK])
            if written is None:
                return
            ctx.stats.queued += written[0]
            ctx.stats.changed += written[1]
        if scan.complete:
            ctx.stats.forgotten += _forget_vanished(ctx, folder, {v.path for v in scan.videos})
    except (OperationalError, InterfaceError, SoftTimeLimitExceeded):
        raise
    except Exception:  # noqa: BLE001 - one folder must not stop the others
        log.exception("watched folder %s: its scan could not be recorded", folder.id)
        _record_scan(ctx, folder, SCAN_FAILED_MESSAGE)
        return
    _record_scan(ctx, folder, scan.note)


def _discover(ctx: _Pass) -> None:
    for folder in _due_folders(ctx):
        if ctx.out_of_time():
            return
        _scan_one(ctx, folder)


def _forget_unwatched(ctx: _Pass) -> int:
    """Drop ledger rows that no folder watches any more, unless a version of theirs is still
    uploading: that one may resume if the folder comes back, and the stale-upload reaper clears
    it, and then this, if it does not."""
    live_upload = exists().where(
        AssetVersion.id == WatchedFolderFile.version_id,
        AssetVersion.deleted_at.is_(None),
        AssetVersion.processing_status == ProcessingStatus.uploading,
    )
    with _session(ctx.factory) as db:
        ids = [
            row_id
            for (row_id,) in db.query(WatchedFolderFile.id)
            .filter(
                WatchedFolderFile.watched_folder_id.is_(None),
                WatchedFolderFile.status != WatchedFileStatus.imported,
                ~live_upload,
            )
            .limit(FORGET_BATCH)
            .all()
        ]
        if ids:
            db.query(WatchedFolderFile).filter(WatchedFolderFile.id.in_(ids)).delete(
                synchronize_session=False
            )
        db.commit()
    return len(ids)


# ── Who may import what ──────────────────────────────────────────────────────

def _project_live(db: Session, project_id: uuid.UUID) -> bool:
    return (
        db.query(Project.id)
        .filter(Project.id == project_id, Project.deleted_at.is_(None))
        .first()
        is not None
    )


def _authorized(db: Session, row: WatchedFolderFile) -> Optional[WatchedFolder]:
    """The enabled folder that gives this file the right to be imported, or None. A folder that
    is off, a limit that excludes the file, a project that is gone: the file waits. The row's
    link to its folder is brought up to date; the caller commits it."""
    if not _project_live(db, row.project_id):
        return None
    folder = covering_folder(project_folders(db, row.project_id), row.relative_path)
    if folder is None:
        row.watched_folder_id = None
        return None
    if not scope_allows(get_scope(db, row.project_id), row.relative_path):
        return None
    row.watched_folder_id = folder.id
    return folder


def _importing_user(db: Session, project_id: uuid.UUID, folder: WatchedFolder) -> Optional[uuid.UUID]:
    """Who the imported assets belong to: whoever set the folder up, while they can still add
    media to the project; else the project's longest-standing owner; else its creator."""
    active = (User.deleted_at.is_(None), User.status == UserStatus.active)
    if folder.created_by is not None:
        creator = db.query(User).filter(User.id == folder.created_by, *active).first()
        if creator is not None:
            if creator.is_superadmin:
                return creator.id
            member = (
                db.query(ProjectMember.id)
                .filter(
                    ProjectMember.project_id == project_id,
                    ProjectMember.user_id == creator.id,
                    ProjectMember.deleted_at.is_(None),
                    ProjectMember.role.in_((ProjectRole.owner, ProjectRole.editor)),
                )
                .first()
            )
            if member is not None:
                return creator.id
    owner = (
        db.query(User.id)
        .join(ProjectMember, ProjectMember.user_id == User.id)
        .filter(
            ProjectMember.project_id == project_id,
            ProjectMember.deleted_at.is_(None),
            ProjectMember.role == ProjectRole.owner,
            *active,
        )
        .order_by(ProjectMember.invited_at, ProjectMember.id)
        .first()
    )
    if owner is not None:
        return owner[0]
    founder = (
        db.query(User.id)
        .join(Project, Project.created_by == User.id)
        .filter(Project.id == project_id, *active)
        .first()
    )
    return founder[0] if founder is not None else None


# ── Choosing what to import ──────────────────────────────────────────────────

def _inside_scope():
    """SQL: the ledger row is inside its project's limit, or the project has none."""
    scope = ProjectMediaScope.relative_path
    path = WatchedFolderFile.relative_path
    return or_(
        scope.is_(None),
        scope == "",
        path == scope,
        func.left(path, func.length(scope) + 1) == func.concat(scope, "/"),
    )


def _select_candidate(ctx: _Pass) -> Optional[uuid.UUID]:
    """The next ledger row to work on, or None.

    One candidate per project is chosen first, the one that was touched longest ago, and the
    one touched longest ago among those after that. Every state change of a file touches it, so
    a project with a hundred small files and a project with one huge file take turns instead of
    the first waiting for the second. A row of a folder that is off, of a project that is gone
    or outside the project's limit is not a candidate at all.
    """
    now = _now()
    stable_before = now - timedelta(seconds=settings.media_import_stable_seconds)
    with _session(ctx.factory) as db:
        query = (
            db.query(
                WatchedFolderFile.id.label("id"),
                WatchedFolderFile.project_id.label("project_id"),
                WatchedFolderFile.updated_at.label("updated_at"),
            )
            .join(WatchedFolder, WatchedFolder.id == WatchedFolderFile.watched_folder_id)
            .join(Project, Project.id == WatchedFolderFile.project_id)
            .outerjoin(ProjectMediaScope, ProjectMediaScope.project_id == WatchedFolderFile.project_id)
            .filter(
                WatchedFolderFile.status.in_(WORK_STATUSES),
                WatchedFolder.enabled.is_(True),
                Project.deleted_at.is_(None),
                _inside_scope(),
                WatchedFolderFile.stable_since <= stable_before,
                or_(
                    WatchedFolderFile.next_attempt_at.is_(None),
                    WatchedFolderFile.next_attempt_at <= now,
                ),
            )
        )
        if ctx.seen:
            query = query.filter(WatchedFolderFile.id.notin_(list(ctx.seen)))
        per_project = (
            query.distinct(WatchedFolderFile.project_id)
            .order_by(
                WatchedFolderFile.project_id, WatchedFolderFile.updated_at, WatchedFolderFile.id
            )
            .subquery()
        )
        found = (
            db.query(per_project.c.id).order_by(per_project.c.updated_at, per_project.c.id).first()
        )
    return found[0] if found is not None else None


def _load_version(db: Session, version_id: uuid.UUID) -> Optional[_VersionInfo]:
    found = (
        db.query(AssetVersion, MediaFile)
        .outerjoin(MediaFile, MediaFile.version_id == AssetVersion.id)
        .filter(AssetVersion.id == version_id)
        .first()
    )
    if found is None:
        return None
    version, media = found
    return _VersionInfo(
        version_id=version.id,
        asset_id=version.asset_id,
        status=version.processing_status,
        deleted=version.deleted_at is not None,
        upload_id=version.upload_id,
        chunk_size=version.chunk_size_bytes,
        s3_key=media.s3_key_raw if media is not None else None,
        file_size=media.file_size_bytes if media is not None else None,
    )


def _claim_job(ctx: _Pass, row_id: uuid.UUID) -> Optional[_Job]:
    """Take a ledger row to work on, after checking that it may be."""
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, row_id)
        if row is None or row.status == WatchedFileStatus.imported:
            return None
        folder = _authorized(db, row)
        job = None
        if folder is not None:
            job = _Job(
                row_id=row.id,
                project_id=row.project_id,
                path=row.relative_path,
                size=row.size_bytes,
                mtime_ns=row.mtime_ns,
                fingerprint=row.fingerprint,
                version=_load_version(db, row.version_id) if row.version_id else None,
                attempts=row.attempts,
                mode=folder.storage_mode,
            )
        db.commit()
    return job


def _next_job(ctx: _Pass) -> Optional[_Job]:
    while True:
        row_id = _select_candidate(ctx)
        if row_id is None:
            return None
        ctx.seen.add(row_id)
        job = _claim_job(ctx, row_id)
        if job is not None:
            return job


# ── Ledger transitions ───────────────────────────────────────────────────────

def _mark_failed(row: WatchedFolderFile, message: str, now: datetime) -> None:
    row.attempts = (row.attempts or 0) + 1
    row.status = WatchedFileStatus.failed
    row.next_attempt_at = now + _backoff(row.attempts)
    row.last_error = message[:ERROR_CHARS]
    row.updated_at = now


def _fail(ctx: _Pass, job: _Job, message: str) -> None:
    """This attempt failed: say why, and try again later. The version, if there is one, stays
    so that the retry carries on from the parts storage already holds."""
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        if row is not None and row.status != WatchedFileStatus.imported:
            _mark_failed(row, message, _now())
            db.commit()
    ctx.stats.failed += 1


def _drop_attempt(
    ctx: _Pass,
    job: _Job,
    *,
    new_state: Optional[tuple[int, int]] = None,
    error: Optional[str] = None,
    forget: bool = False,
) -> None:
    """Throw away what an attempt left behind, and send the row where it goes next.

    A version that is still uploading is disposed of as the stale-upload reaper does it: its
    multipart upload aborted, whatever object it assembled deleted, the version soft-deleted
    and the asset with it when it has no other version. A version that is already `failed` is
    not ours to destroy and is only let go of. Then the row:

    * `new_state`: the file changed. Pending again, waiting to settle at its new size and time.
    * `error`: the attempt cannot go on. Failed, to start again from nothing after the delay.
    * `forget`: the file is gone. The row is deleted.
    * none of these: unlinked, and the caller carries on with a fresh attempt.
    """
    version = job.version
    now = _now()
    with _session(ctx.factory) as db:
        if (
            version is not None
            and not version.deleted
            and version.status == ProcessingStatus.uploading
        ):
            live = db.get(AssetVersion, version.version_id)
            if (
                live is not None
                and live.deleted_at is None
                and live.processing_status == ProcessingStatus.uploading
            ):
                _dispose_version_files(db, live)
                db.flush()
                _strip_asset_with_no_versions(db, live.asset_id)
        row = db.get(WatchedFolderFile, job.row_id)
        if row is not None and row.status != WatchedFileStatus.imported:
            if forget:
                db.delete(row)
            else:
                row.version_id = None
                row.asset_id = None
                row.fingerprint = None
                row.updated_at = now
                if new_state is not None:
                    row.size_bytes, row.mtime_ns = new_state
                    row.stable_since = now
                    row.status = WatchedFileStatus.pending
                    row.attempts = 0
                    row.next_attempt_at = None
                    row.last_error = None
                elif error is not None:
                    _mark_failed(row, error, now)
                elif row.status == WatchedFileStatus.importing:
                    row.status = WatchedFileStatus.pending
        db.commit()
    job.version = None
    job.fingerprint = None
    if new_state is not None:
        job.size, job.mtime_ns = new_state
    if error is not None:
        ctx.stats.failed += 1


# ── Importing one file ───────────────────────────────────────────────────────

def _asset_name(path: str) -> str:
    """The asset's name, the way the web upload names one: the file name without its last
    extension, kept whole when nothing is left."""
    base = unicodedata.normalize("NFC", source.base_name(path))
    stem = re.sub(r"\.[^/.]+$", "", base)
    return (stem or base)[:255]


def _previous_asset_id(db: Session, job: _Job) -> Optional[uuid.UUID]:
    """Use the source path, not the editable display name, to find a file's asset."""
    found = (
        db.query(Asset.id)
        .join(WatchedFolderFile, WatchedFolderFile.asset_id == Asset.id)
        .filter(
            WatchedFolderFile.project_id == job.project_id,
            WatchedFolderFile.relative_path == job.path,
            WatchedFolderFile.status == WatchedFileStatus.imported,
            Asset.project_id == job.project_id,
            Asset.deleted_at.is_(None),
        )
        .order_by(WatchedFolderFile.imported_at.desc(), WatchedFolderFile.id.desc())
        .first()
    )
    return found[0] if found is not None else None


def _record_asset(
    db: Session, job: _Job, asset_id: uuid.UUID, author: uuid.UUID, *, new: bool,
) -> Asset:
    if new:
        asset = Asset(
            id=asset_id,
            project_id=job.project_id,
            name=_asset_name(job.path),
            asset_type=AssetType.video,
            created_by=author,
            folder_id=None,
        )
        db.add(asset)
        db.flush()
        return asset
    asset = (
        db.query(Asset)
        .filter(
            Asset.id == asset_id,
            Asset.project_id == job.project_id,
            Asset.deleted_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    if asset is None:
        # It was removed or moved while the file was being prepared. Do not resurrect it.
        raise _Paused()
    return asset


def _stored_size(key: str) -> Optional[int]:
    try:
        return s3_service.head_object_size(key)
    except (ClientError, BotoCoreError, s3_service.ObjectSizeUnavailable):
        return None


def _assembled(key: str, size: int) -> Optional[bool]:
    """Whether an object of exactly `size` bytes is in storage: True, False, or None when
    storage cannot say."""
    try:
        return s3_service.head_object_size(key) == size
    except (ClientError, BotoCoreError, s3_service.ObjectSizeUnavailable):
        return None


def _require_assembled(job: _Job) -> None:
    """For a multipart upload that no longer exists: it is complete, or it was reclaimed.
    Returns when the object is there at the right size and raises otherwise."""
    assembled = _assembled(job.version.s3_key, job.size)
    if assembled:
        return
    if assembled is None:
        raise _Failed(STORAGE_SILENT_MESSAGE)
    raise _Restart("The upload was reclaimed by storage and starts again.")


def _held_parts(stored: list[dict], part_size: int, size: int) -> dict[int, str]:
    """The parts storage holds that are exactly what this upload needs: {number: ETag}.

    Size, not ETag: it is the one thing every S3-compatible store reports the same way. A part
    listed twice, outside 1..N or of another size is left out, and sent again.
    """
    total = -(-size // part_size)
    counts: dict[int, int] = defaultdict(int)
    for part in stored:
        counts[part["PartNumber"]] += 1
    held: dict[int, str] = {}
    for part in stored:
        number = part["PartNumber"]
        if number < 1 or number > total or counts[number] > 1:
            continue
        expected = size - (total - 1) * part_size if number == total else part_size
        if part.get("Size") == expected:
            held[number] = part["ETag"]
    return held


def _completion_parts(stored: list[dict], part_size: int, size: int) -> list[dict]:
    """The list CompleteMultipartUpload takes, after checking storage holds exactly the file:
    parts 1..N, once each, every one but the last `part_size` long and the last what remains.
    Completing with a gap is not an error on most stores, it silently truncates the video."""
    total = -(-size // part_size)
    held = _held_parts(stored, part_size, size)
    if len(stored) != len(held):
        raise _Restart("Storage holds the upload in a form that cannot be completed.")
    if len(held) != total:
        raise _Failed("Storage lost some parts of the upload. They are sent again.")
    return [{"PartNumber": n, "ETag": held[n]} for n in range(1, total + 1)]


def _resumable(job: _Job) -> bool:
    version = job.version
    return bool(
        version is not None
        and not version.deleted
        and version.status == ProcessingStatus.uploading
        and version.upload_id
        and version.chunk_size
        and version.s3_key
        and version.file_size == job.size
        and job.fingerprint is not None
    )


def _fingerprint(ctx: _Pass, job: _Job, src: source.SourceFile) -> bool:
    """Take the file's fingerprint and keep it on the row. True when the project already
    imported this very content from this path, as when a file is touched: the row is then
    merged into that import and there is nothing to do."""
    digest = source.fingerprint(src, src.size)
    observed = src.current_state()
    if observed != (job.size, job.mtime_ns):
        raise _Changed(observed)
    now = _now()
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        if row is None or row.status == WatchedFileStatus.imported:
            return True
        twin = (
            db.query(WatchedFolderFile)
            .filter(
                WatchedFolderFile.project_id == row.project_id,
                WatchedFolderFile.relative_path == row.relative_path,
                WatchedFolderFile.fingerprint == digest,
                WatchedFolderFile.status == WatchedFileStatus.imported,
                WatchedFolderFile.id != row.id,
            )
            .first()
        )
        if twin is not None:
            twin.size_bytes = row.size_bytes
            twin.mtime_ns = row.mtime_ns
            twin.watched_folder_id = row.watched_folder_id
            twin.updated_at = now
            db.delete(row)
            db.commit()
            return True
        row.fingerprint = digest
        row.updated_at = now
        db.commit()
    job.fingerprint = digest
    return False


def _initiate(ctx: _Pass, job: _Job) -> _VersionInfo:
    """Create a version and multipart upload, reusing the asset of a replaced source file.

    The multipart upload is created first and the rows after, in one transaction that also
    links them to the ledger row. A crash before that commit leaves an upload nothing refers
    to, which the stale-upload reaper aborts; a crash after it leaves a version the ledger row
    points at, which the next pass resumes. Either way a restart cannot create a second one.
    """
    base = source.base_name(job.path)
    mime = source.video_mime_type(base)
    if mime is None:
        raise _Failed(UNSUPPORTED_MESSAGE)
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        folder = _authorized(db, row) if row is not None else None
        if folder is None:
            raise _Paused()
        if _importing_user(db, job.project_id, folder) is None:
            raise _Failed(NO_AUTHOR_MESSAGE)
        guard = upload_guard_error(db, job.size)
        if guard:
            raise _Failed(guard)
        part_size, part_error = choose_part_size(db, job.size)
        if part_error:
            raise _Failed(part_error)
        previous_asset_id = _previous_asset_id(db, job)

    asset_id, version_id = previous_asset_id or uuid.uuid4(), uuid.uuid4()
    key = f"raw/{job.project_id}/{asset_id}/{version_id}/original{os.path.splitext(base)[1].lower()}"
    upload_id = s3_service.create_multipart_upload(key, mime)
    recorded = False
    try:
        now = _now()
        with _session(ctx.factory) as db:
            row = (
                db.query(WatchedFolderFile)
                .filter(WatchedFolderFile.id == job.row_id)
                .with_for_update()
                .first()
            )
            if (
                row is None
                or row.status == WatchedFileStatus.imported
                or row.version_id is not None
            ):
                raise _Paused()
            folder = _authorized(db, row)
            author = _importing_user(db, job.project_id, folder) if folder is not None else None
            if folder is None or author is None:
                raise _Paused()
            _record_asset(db, job, asset_id, author, new=previous_asset_id is None)
            number = next_version_number(db, asset_id)
            db.add(AssetVersion(
                id=version_id,
                asset_id=asset_id,
                version_number=number,
                processing_status=ProcessingStatus.uploading,
                upload_id=upload_id,
                last_activity_at=now,
                chunk_size_bytes=part_size,
                created_by=author,
            ))
            db.flush()
            db.add(MediaFile(
                version_id=version_id,
                file_type=FileType.video,
                original_filename=unicodedata.normalize("NFC", base)[:500],
                mime_type=mime,
                file_size_bytes=job.size,
                s3_key_raw=key,
            ))
            row.status = WatchedFileStatus.importing
            row.asset_id = asset_id
            row.version_id = version_id
            row.last_error = None
            row.updated_at = now
            db.commit()
            recorded = True
    finally:
        if not recorded:
            _quietly(s3_service.abort_multipart_upload, key, upload_id)
    return _VersionInfo(
        version_id=version_id,
        asset_id=asset_id,
        status=ProcessingStatus.uploading,
        deleted=False,
        upload_id=upload_id,
        chunk_size=part_size,
        s3_key=key,
        file_size=job.size,
    )


def _set_importing(ctx: _Pass, job: _Job) -> None:
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        if row is not None and row.status != WatchedFileStatus.imported:
            row.status = WatchedFileStatus.importing
            row.last_error = None
            row.next_attempt_at = None
            row.updated_at = _now()
        db.commit()


def _beat(ctx: _Pass, job: _Job) -> None:
    """While a file is going out: is it still allowed to, and is its version still alive? Also
    what keeps the stale-upload reaper away from an upload that takes longer than its window."""
    now = _now()
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        if row is None or row.status == WatchedFileStatus.imported or _authorized(db, row) is None:
            raise _Paused()
        alive = (
            db.query(AssetVersion)
            .filter(
                AssetVersion.id == job.version.version_id,
                AssetVersion.processing_status == ProcessingStatus.uploading,
                AssetVersion.deleted_at.is_(None),
            )
            .update({AssetVersion.last_activity_at: now}, synchronize_session=False)
        )
        if not alive:
            raise _Restart("The upload was removed while the file was being sent. It starts again.")
        row.updated_at = now
        db.commit()


def _check_unchanged(job: _Job, src: source.SourceFile) -> None:
    observed = src.current_state()
    if observed != (job.size, job.mtime_ns):
        raise _Changed(observed)
    if source.fingerprint(src, src.size) != job.fingerprint:
        raise _Changed(observed)


def _upload(ctx: _Pass, job: _Job, src: source.SourceFile) -> Optional[list[dict]]:
    """Put every part of the file in storage and return what completing the upload needs, or
    None when the object is already assembled there.

    Resumes from the parts storage holds. A pass that runs out of time stops at a part
    boundary and the next one carries on; only a store that cannot list parts has to send the
    file in one go.
    """
    version = job.version
    key, upload_id, part_size, size = version.s3_key, version.upload_id, version.chunk_size, job.size
    total = -(-size // part_size)
    try:
        stored = s3_service.list_upload_parts(key, upload_id)
        listing = True
    except s3_service.MultipartListingUnsupported:
        stored, listing = [], False
    except s3_service.MultipartUploadGone:
        _require_assembled(job)
        return None
    held = _held_parts(stored, part_size, size)
    etags = dict(held)
    beat_at: Optional[float] = None
    for number in range(1, total + 1):
        if number in held:
            continue
        if listing and ctx.out_of_time():
            raise _Paused()
        if beat_at is None or ctx.clock() - beat_at >= HEARTBEAT_SECONDS:
            _beat(ctx, job)
            beat_at = ctx.clock()
        offset = (number - 1) * part_size
        length = min(part_size, size - offset)
        body = src.read_at(offset, length)
        if len(body) != length:
            raise _Changed(src.current_state())
        etags[number] = s3_service.upload_part(key, upload_id, number, body)
        del body
    _check_unchanged(job, src)
    if not listing:
        return [{"PartNumber": n, "ETag": etags[n]} for n in range(1, total + 1)]
    try:
        stored = s3_service.list_upload_parts(key, upload_id)
    except s3_service.MultipartUploadGone:
        _require_assembled(job)
        return None
    return _completion_parts(stored, part_size, size)


def _complete(job: _Job, parts: list[dict]) -> None:
    version = job.version
    try:
        s3_service.complete_multipart_upload(version.s3_key, version.upload_id, parts)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code not in s3_service.UPLOAD_GONE_CODES:
            raise
        # Completed already, with the answer lost, or reclaimed: the object says which.
        _require_assembled(job)
    except BotoCoreError as exc:
        # Assembling a very large object can outlast the read timeout without failing.
        if _assembled(version.s3_key, job.size) is not True:
            raise
        log.warning("watched folder import: completing %s did not answer (%s) but the object is "
                    "assembled; carrying on", job.path, exc)


def _finish(ctx: _Pass, job: _Job) -> None:
    """Claim the version as `processing` and the ledger row as `imported` together, then queue
    the transcode. One commit, so a file is never imported without being remembered as imported
    nor remembered without having been imported."""
    version = job.version
    actual = _stored_size(version.s3_key)
    now = _now()
    claimed = False
    with _session(ctx.factory) as db:
        claimed = bool(
            db.query(AssetVersion)
            .filter(
                AssetVersion.id == version.version_id,
                AssetVersion.processing_status == ProcessingStatus.uploading,
                AssetVersion.deleted_at.is_(None),
            )
            .update(
                {
                    AssetVersion.processing_status: ProcessingStatus.processing,
                    AssetVersion.last_activity_at: now,
                },
                synchronize_session=False,
            )
        )
        if not claimed:
            current = (
                db.query(AssetVersion.processing_status)
                .filter(AssetVersion.id == version.version_id)
                .scalar()
            )
            if current not in (ProcessingStatus.processing, ProcessingStatus.ready):
                raise _Restart("The version was removed while its file was being sent. It starts again.")
        elif actual is not None and actual != job.size:
            # What storage holds is what the storage figures have to count.
            log.warning("watched folder import: %s was sent as %d bytes but storage holds %d",
                        job.path, job.size, actual)
            db.query(MediaFile).filter(MediaFile.version_id == version.version_id).update(
                {MediaFile.file_size_bytes: actual}, synchronize_session=False
            )
        recorded = (
            db.query(WatchedFolderFile)
            .filter(
                WatchedFolderFile.id == job.row_id,
                WatchedFolderFile.status != WatchedFileStatus.imported,
            )
            .update(
                {
                    WatchedFolderFile.status: WatchedFileStatus.imported,
                    WatchedFolderFile.asset_id: version.asset_id,
                    WatchedFolderFile.version_id: version.version_id,
                    WatchedFolderFile.imported_at: now,
                    WatchedFolderFile.last_error: None,
                    WatchedFolderFile.next_attempt_at: None,
                    WatchedFolderFile.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        if not recorded:
            # The row went while the file was being sent; nothing may be queued for it.
            raise _Paused()
        db.commit()
    ctx.storage_failures = 0
    if claimed:
        ctx.stats.imported += 1
        log.info("watched folder import: %s is imported, version %s", job.path, version.version_id)
        ctx.dispatch(version.asset_id, version.version_id)


def _link_file(ctx: _Pass, job: _Job, src: source.SourceFile) -> None:
    """Import a file of a folder in link mode: nothing of it is copied.

    The file is read just enough to know what it is: ffprobe says whether a browser plays it as
    it is and gives its size in pixels, duration and rate, and one frame becomes the thumbnail,
    the only thing that goes to storage. One transaction then creates or reuses the asset and
    writes a version that is `ready` at once (there is no transcode to wait for), its media file at the
    path, and the ledger row as `imported`, so a crash leaves either nothing or all of it and a
    restart cannot create a second asset. A thumbnail that outlives a crash is an orphan object
    that the storage sweep removes.
    """
    base = source.base_name(job.path)
    mime = source.video_mime_type(base)
    if mime is None:
        raise _Failed(UNSUPPORTED_MESSAGE)
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, job.row_id)
        folder = _authorized(db, row) if row is not None else None
        if folder is None or folder.storage_mode != StorageMode.link:
            raise _Paused()
        if _importing_user(db, job.project_id, folder) is None:
            raise _Failed(NO_AUTHOR_MESSAGE)
    if job.version is not None:
        # A copy that was started before the folder was linked: not ours to resume.
        _drop_attempt(ctx, job)
    if job.fingerprint is None and _fingerprint(ctx, job, src):
        return

    try:
        probe = linked_media.parse_probe(linked_media.run_ffprobe(src))
        reason = linked_media.unplayable_reason(base, probe)
        if reason:
            raise _Failed(reason)
        thumbnail = linked_media.make_thumbnail(src, probe.duration_seconds)
    except linked_media.LinkedMediaError as exc:
        raise _Failed(exc.message) from None
    observed = src.current_state()
    if observed != (job.size, job.mtime_ns):
        raise _Changed(observed)

    with _session(ctx.factory) as db:
        previous_asset_id = _previous_asset_id(db, job)
    asset_id, version_id = previous_asset_id or uuid.uuid4(), uuid.uuid4()
    thumbnail_key = (
        f"processed/{job.project_id}/{asset_id}/{version_id}/{linked_media.THUMBNAIL_KEY_NAME}"
    )
    s3_service.put_object(
        thumbnail_key, thumbnail, content_type="image/jpeg", cache_control="max-age=86400",
        media=True,
    )
    recorded = False
    try:
        now = _now()
        with _session(ctx.factory) as db:
            row = (
                db.query(WatchedFolderFile)
                .filter(WatchedFolderFile.id == job.row_id)
                .with_for_update()
                .first()
            )
            if (
                row is None
                or row.status == WatchedFileStatus.imported
                or row.version_id is not None
            ):
                raise _Paused()
            folder = _authorized(db, row)
            author = _importing_user(db, job.project_id, folder) if folder is not None else None
            if folder is None or author is None or folder.storage_mode != StorageMode.link:
                raise _Paused()
            asset = _record_asset(db, job, asset_id, author, new=previous_asset_id is None)
            number = next_version_number(db, asset_id)
            asset.updated_at = now
            db.add(AssetVersion(
                id=version_id,
                asset_id=asset_id,
                version_number=number,
                processing_status=ProcessingStatus.ready,
                last_activity_at=now,
                created_by=author,
            ))
            db.flush()
            db.add(MediaFile(
                version_id=version_id,
                file_type=FileType.video,
                original_filename=unicodedata.normalize("NFC", base)[:500],
                mime_type=mime,
                file_size_bytes=job.size,
                s3_key_raw=None,
                linked_path=job.path,
                s3_key_thumbnail=thumbnail_key,
                width=probe.width or None,
                height=probe.height or None,
                duration_seconds=probe.duration_seconds or None,
                fps=probe.fps or None,
                # What this version holds in storage, which is the thumbnail: it keeps the
                # size backfill from measuring a prefix that has nothing else in it.
                derived_size_bytes=len(thumbnail),
            ))
            row.status = WatchedFileStatus.imported
            row.asset_id = asset_id
            row.version_id = version_id
            row.imported_at = now
            row.last_error = None
            row.next_attempt_at = None
            row.updated_at = now
            db.commit()
            recorded = True
    finally:
        if not recorded:
            _quietly(s3_service.delete_object, thumbnail_key)
    ctx.storage_failures = 0
    ctx.stats.imported += 1
    log.info("watched folder import: %s is linked, version %s", job.path, version_id)
    _quietly(ctx.announce, job.project_id, asset_id, version_id)


def _run_job(ctx: _Pass, job: _Job) -> None:
    version = job.version
    if version is not None and version.status in (ProcessingStatus.processing, ProcessingStatus.ready):
        # An earlier attempt got as far as claiming the version and not as far as saying so.
        _finish_known(ctx, job)
        return
    try:
        src = source.open_source_file(job.path)
    except source.MediaSourceError as exc:
        if exc.code == "not_mounted":
            raise _PassOver() from None
        if exc.code in ("not_found", "not_a_file"):
            if version is not None and not version.deleted and version.status == ProcessingStatus.uploading:
                raise _Failed(VANISHED_MESSAGE) from None
            _drop_attempt(ctx, job, forget=True)
            return
        raise _Failed(exc.message) from None
    with src:
        observed = src.current_state()
        if observed[0] <= 0 or observed != (job.size, job.mtime_ns):
            raise _Changed(observed)
        if job.mode == StorageMode.link:
            _link_file(ctx, job, src)
            return
        if job.version is not None and not _resumable(job):
            _drop_attempt(ctx, job)
        if job.fingerprint is None and _fingerprint(ctx, job, src):
            return
        if job.version is None:
            job.version = _initiate(ctx, job)
        else:
            _set_importing(ctx, job)
        parts = _upload(ctx, job, src)
        if parts is not None:
            _complete(job, parts)
        _finish(ctx, job)


def _finish_known(ctx: _Pass, job: _Job) -> None:
    """The version was already claimed: record the file as imported, without queueing anything."""
    now = _now()
    with _session(ctx.factory) as db:
        db.query(WatchedFolderFile).filter(
            WatchedFolderFile.id == job.row_id,
            WatchedFolderFile.status != WatchedFileStatus.imported,
        ).update(
            {
                WatchedFolderFile.status: WatchedFileStatus.imported,
                WatchedFolderFile.asset_id: job.version.asset_id,
                WatchedFolderFile.version_id: job.version.version_id,
                WatchedFolderFile.imported_at: now,
                WatchedFolderFile.last_error: None,
                WatchedFolderFile.next_attempt_at: None,
                WatchedFolderFile.updated_at: now,
            },
            synchronize_session=False,
        )
        db.commit()


def _import_job(ctx: _Pass, job: _Job) -> None:
    """Import one file, and turn whatever goes wrong into a state of its ledger row."""
    try:
        _run_job(ctx, job)
    except (_PassOver, _Paused, SoftTimeLimitExceeded):
        raise
    except _Changed as exc:
        if exc.state[0] <= 0:
            _drop_attempt(ctx, job, forget=True)
        else:
            _drop_attempt(ctx, job, new_state=exc.state)
            ctx.stats.changed += 1
    except _Restart as exc:
        _drop_attempt(ctx, job, error=exc.message)
    except _Failed as exc:
        _fail(ctx, job, exc.message)
    except (ClientError, BotoCoreError) as exc:
        log.warning("watched folder import of %s failed in storage: %s", job.path, exc)
        _fail(ctx, job, _describe(exc))
        ctx.storage_failures += 1
        if ctx.storage_failures >= STORAGE_FAILURES_BEFORE_STOP:
            raise _PassOver() from None
    except (OperationalError, InterfaceError):
        raise
    except Exception as exc:  # noqa: BLE001 - one bad file must not stop the others
        if not isinstance(exc, (source.MediaSourceError, OSError)):
            log.exception("watched folder import of %s failed", job.path)
        _fail(ctx, job, _describe(exc))


def _import_files(ctx: _Pass) -> None:
    while not ctx.out_of_time():
        job = _next_job(ctx)
        if job is None:
            return
        try:
            _import_job(ctx, job)
        except _Paused:
            ctx.stats.paused += 1


# ── Turning copies into links ────────────────────────────────────────────────

@dataclass(frozen=True)
class _Copy:
    """A file a folder copied into storage, now that the folder links instead: what turning it
    into a link needs to know, read in one short transaction."""
    row_id: uuid.UUID
    project_id: uuid.UUID
    path: str
    fingerprint: str
    asset_id: uuid.UUID
    version_id: uuid.UUID
    media_id: uuid.UUID
    raw_key: str
    processed_key: Optional[str]
    download_key: Optional[str]
    thumbnail_key: Optional[str]


def _still_a_copy(media: Optional[MediaFile], version: Optional[AssetVersion], asset: Optional[Asset]) -> bool:
    """A copy that is done and still in the project: a version that is still transcoding is
    left until it is ready, and a deleted one is left to the clean-up."""
    return bool(
        media is not None and version is not None and asset is not None
        and media.s3_key_raw and not media.linked_path
        and version.deleted_at is None and asset.deleted_at is None
        and version.processing_status == ProcessingStatus.ready
    )


def _copies_to_relink(ctx: _Pass, limit: int) -> list[uuid.UUID]:
    """Imported files of enabled folders in link mode whose video is still a copy in storage,
    the ones touched longest ago first. A copy kept for a reason that does not pass by itself
    is left out until the folder's mode is switched again."""
    now = _now()
    with _session(ctx.factory) as db:
        found = (
            db.query(WatchedFolderFile.id)
            .join(WatchedFolder, WatchedFolder.id == WatchedFolderFile.watched_folder_id)
            .join(Project, Project.id == WatchedFolderFile.project_id)
            .outerjoin(ProjectMediaScope, ProjectMediaScope.project_id == WatchedFolderFile.project_id)
            .join(AssetVersion, AssetVersion.id == WatchedFolderFile.version_id)
            .join(Asset, Asset.id == AssetVersion.asset_id)
            .join(MediaFile, MediaFile.version_id == AssetVersion.id)
            .filter(
                WatchedFolderFile.status == WatchedFileStatus.imported,
                WatchedFolderFile.fingerprint.isnot(None),
                WatchedFolder.enabled.is_(True),
                WatchedFolder.storage_mode == StorageMode.link,
                Project.deleted_at.is_(None),
                _inside_scope(),
                AssetVersion.deleted_at.is_(None),
                AssetVersion.processing_status == ProcessingStatus.ready,
                Asset.deleted_at.is_(None),
                MediaFile.s3_key_raw.isnot(None),
                MediaFile.linked_path.is_(None),
                or_(
                    WatchedFolderFile.last_error.is_(None),
                    WatchedFolderFile.next_attempt_at <= now,
                ),
            )
            .order_by(WatchedFolderFile.updated_at, WatchedFolderFile.id)
            .limit(limit)
            .all()
        )
    return [row_id for (row_id,) in found]


def _load_copy(ctx: _Pass, row_id: uuid.UUID) -> Optional[_Copy]:
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, row_id)
        if (
            row is None
            or row.status != WatchedFileStatus.imported
            or row.version_id is None
            or row.fingerprint is None
        ):
            return None
        folder = _authorized(db, row)
        found = None
        if folder is not None and folder.storage_mode == StorageMode.link:
            found = (
                db.query(MediaFile, AssetVersion, Asset)
                .join(AssetVersion, AssetVersion.id == MediaFile.version_id)
                .join(Asset, Asset.id == AssetVersion.asset_id)
                .filter(MediaFile.version_id == row.version_id)
                .first()
            )
        copy = None
        if found is not None and _still_a_copy(*found):
            media, version, asset = found
            copy = _Copy(
                row_id=row.id,
                project_id=row.project_id,
                path=row.relative_path,
                fingerprint=row.fingerprint,
                asset_id=asset.id,
                version_id=version.id,
                media_id=media.id,
                raw_key=media.s3_key_raw,
                processed_key=media.s3_key_processed,
                download_key=media.s3_key_download,
                thumbnail_key=media.s3_key_thumbnail,
            )
        db.commit()
    return copy


def _keep_copy(ctx: _Pass, row_id: uuid.UUID, message: str, *, retry: bool) -> None:
    """The copy stays, and the folder's page says why. With `retry` the reason may pass and
    the copy is looked at again after RELINK_RETRY; without, only switching the folder's mode
    again brings it back."""
    now = _now()
    with _session(ctx.factory) as db:
        row = db.get(WatchedFolderFile, row_id)
        if row is not None and row.status == WatchedFileStatus.imported:
            row.last_error = message[:ERROR_CHARS]
            row.next_attempt_at = now + RELINK_RETRY if retry else None
            row.updated_at = now
            db.commit()
    ctx.stats.kept_copies += 1


def _reclaim_copy(copy: _Copy, keep: str) -> list[str]:
    """Delete what storage held for the copy: the original, the transcoded ladder and the
    download file. `keep` is the thumbnail, which the link goes on using. Returns the keys
    storage could not delete."""
    keys = {copy.raw_key}
    if copy.download_key:
        keys.add(copy.download_key)
    if copy.processed_key:
        prefix = copy.processed_key.rstrip("/")
        keys.add(prefix)
        keys.update(key for key, _modified, _size in s3_service.list_keys(prefix + "/"))
    keys.discard(keep)
    return s3_service.delete_keys(sorted(keys))


def _relink(ctx: _Pass, row_id: uuid.UUID) -> bool:
    """Turn one copy into a link to the file it was copied from, and free its storage.

    The file has to be the very one that was copied (the fingerprint the import took) and one
    a browser plays as it is; otherwise the copy stays, with the reason on the folder's page.
    The asset, its version, comments and share links are kept: only where the video is read
    from changes, in one transaction. The objects of the copy are deleted after it commits, so
    a crash in between leaves a link that works and objects nothing refers to any more.
    """
    copy = _load_copy(ctx, row_id)
    if copy is None:
        return False
    base = source.base_name(copy.path)
    try:
        src = source.open_source_file(copy.path)
    except source.MediaSourceError as exc:
        if exc.code == "not_mounted":
            raise _PassOver() from None
        if exc.code in ("not_found", "not_a_file"):
            _keep_copy(ctx, row_id, KEPT_GONE_MESSAGE, retry=True)
        else:
            _keep_copy(ctx, row_id, KEPT_PREFIX + exc.message, retry=True)
        return False
    with src:
        state = src.current_state()
        same = source.fingerprint(src, src.size) == copy.fingerprint
        if src.current_state() != state:
            _keep_copy(ctx, row_id, KEPT_CHANGING_MESSAGE, retry=True)
            return False
        if not same:
            _keep_copy(ctx, row_id, KEPT_CHANGED_MESSAGE, retry=False)
            return False
        try:
            probe = linked_media.parse_probe(linked_media.run_ffprobe(src))
            reason = linked_media.unplayable_reason(base, probe, advice=False)
            if reason:
                _keep_copy(ctx, row_id, KEPT_PREFIX + reason, retry=False)
                return False
            thumbnail = (
                linked_media.make_thumbnail(src, probe.duration_seconds)
                if copy.thumbnail_key is None else None
            )
        except linked_media.LinkedMediaError as exc:
            _keep_copy(ctx, row_id, KEPT_PREFIX + exc.message, retry=True)
            return False
        if src.current_state() != state:
            _keep_copy(ctx, row_id, KEPT_CHANGING_MESSAGE, retry=True)
            return False

    new_thumbnail = None
    if thumbnail is not None:
        new_thumbnail = (
            f"processed/{copy.project_id}/{copy.asset_id}/{copy.version_id}/"
            f"{linked_media.THUMBNAIL_KEY_NAME}"
        )
        s3_service.put_object(
            new_thumbnail, thumbnail, content_type="image/jpeg", cache_control="max-age=86400",
            media=True,
        )
        thumbnail_key, thumbnail_size = new_thumbnail, len(thumbnail)
    else:
        thumbnail_key, thumbnail_size = copy.thumbnail_key, _stored_size(copy.thumbnail_key)

    recorded = False
    try:
        now = _now()
        with _session(ctx.factory) as db:
            row = (
                db.query(WatchedFolderFile)
                .filter(WatchedFolderFile.id == row_id)
                .with_for_update()
                .first()
            )
            if (
                row is None
                or row.status != WatchedFileStatus.imported
                or row.version_id != copy.version_id
            ):
                return False
            folder = _authorized(db, row)
            media = (
                db.query(MediaFile).filter(MediaFile.id == copy.media_id).with_for_update().first()
            )
            version = db.get(AssetVersion, copy.version_id)
            asset = db.get(Asset, copy.asset_id)
            if (
                folder is None
                or folder.storage_mode != StorageMode.link
                or not _still_a_copy(media, version, asset)
                or media.s3_key_raw != copy.raw_key
            ):
                db.commit()
                return False
            media.linked_path = copy.path
            media.s3_key_raw = None
            media.s3_key_processed = None
            media.s3_key_download = None
            media.s3_key_thumbnail = thumbnail_key
            media.width = media.width or probe.width or None
            media.height = media.height or probe.height or None
            media.duration_seconds = media.duration_seconds or probe.duration_seconds or None
            media.fps = media.fps or probe.fps or None
            # Storage now holds the thumbnail of this version and nothing else.
            media.derived_size_bytes = thumbnail_size
            row.last_error = None
            row.next_attempt_at = None
            row.updated_at = now
            db.commit()
            recorded = True
    finally:
        if not recorded and new_thumbnail is not None:
            _quietly(s3_service.delete_object, new_thumbnail)
    # The link works whatever happens here: objects left behind are orphans nothing refers to.
    try:
        left = _reclaim_copy(copy, keep=thumbnail_key)
        if left:
            log.warning("watched folder import: %s is linked but %d object(s) of its copy could "
                        "not be deleted, %s among them", copy.path, len(left), left[0])
    except (ClientError, BotoCoreError) as exc:
        log.warning("watched folder import: %s is linked but its copy could not be deleted: %s",
                    copy.path, exc)
    log.info("watched folder import: the copy of %s is now a link, version %s",
             copy.path, copy.version_id)
    return True


def _relink_copies(ctx: _Pass) -> None:
    """Turn the copies of folders that were switched to link mode into links, a few per pass,
    before the imports take the rest of it."""
    for row_id in _copies_to_relink(ctx, RELINK_PER_PASS):
        if ctx.out_of_time():
            return
        try:
            if _relink(ctx, row_id):
                ctx.stats.relinked += 1
        except (_PassOver, SoftTimeLimitExceeded, OperationalError, InterfaceError):
            raise
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the others
            if not isinstance(exc, (ClientError, BotoCoreError, source.MediaSourceError, OSError)):
                log.exception("watched folder import: the copy of row %s could not be linked", row_id)
            _keep_copy(ctx, row_id, KEPT_PREFIX + _describe(exc), retry=True)


def _dispatch_processing(asset_id: uuid.UUID, version_id: uuid.UUID) -> None:
    """Queue the transcode, as the upload route does after it claims a version. A dispatch that
    is lost is picked up again by `requeue_stuck_processing`."""
    from ..tasks.celery_app import send_task_safe
    from ..tasks.transcode_tasks import process_asset

    send_task_safe(process_asset, str(asset_id), str(version_id))


def _announce_ready(project_id: uuid.UUID, asset_id: uuid.UUID, version_id: uuid.UUID) -> None:
    """Tell the project's open pages and the webhook that a linked file is ready, as the
    transcoder does when it finishes. Best effort: the import is already committed."""
    from ..tasks.transcode_tasks import _notify_webhook, _publish_event

    _publish_event(str(project_id), "transcode_complete", {
        "asset_id": str(asset_id),
        "version_id": str(version_id),
    })
    _notify_webhook("transcode_complete", str(asset_id), str(version_id))


def run_pass(
    session_factory: SessionFactory = SessionLocal,
    *,
    slice_seconds: Optional[float] = None,
    clock: Clock = time.monotonic,
    dispatch: Optional[Dispatch] = None,
    announce: Optional[Announce] = None,
) -> PassStats:
    """One discovery of the due folders, then as much importing as `slice_seconds` allows.

    The slice is when the pass stops starting files and pauses the one it is sending at its next
    part, so that a very large file never keeps the housekeeping tasks that share the worker
    waiting; the next pass resumes it. Discovery has a slice of its own, and the folders it did
    not reach are the first ones of the next.
    """
    stats = PassStats()
    if not settings.media_import_enabled or not source.root_available():
        return stats
    budget = float(slice_seconds if slice_seconds is not None else settings.media_import_slice_seconds)
    ctx = _Pass(
        factory=session_factory,
        clock=clock,
        dispatch=dispatch or _dispatch_processing,
        announce=announce or _announce_ready,
        stats=stats,
    )
    try:
        ctx.deadline = clock() + budget
        _discover(ctx)
        stats.forgotten += _forget_unwatched(ctx)
        ctx.deadline = clock() + budget
        _relink_copies(ctx)
        _import_files(ctx)
    except _PassOver:
        log.warning("watched folder import: the pass ended early")
    return stats
