import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.media_source import (
    ProjectMediaScope, WatchedFileStatus, WatchedFolder, WatchedFolderFile,
)
from ..models.project import ProjectRole
from ..models.user import User
from ..schemas.media_source import (
    MediaBrowseResponse, MediaFolderEntry, MediaScopeResponse, MediaScopeUpdate,
    WatchedFolderCreate, WatchedFolderResponse, WatchedFoldersResponse, WatchedFolderUpdate,
)
from ..services import media_source as source
from ..services import watched_folders as folders_service
from ..services.activity_service import log_activity
from ..services.permissions import is_instance_admin, require_live_project, require_project_role

# The folders of the server's media root a project imports new videos from, the picker that
# chooses them and the limit an administrator can put on what a project may reach. Every
# route is for the project's owners (and instance administrators), and every path in and out
# is relative to the media root: the rules that keep it that way are in services/media_source.
router = APIRouter(prefix="/projects/{project_id}/watched-folders", tags=["watched-folders"])


def _http(exc: source.MediaSourceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


def _outside_scope() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=folders_service.OUTSIDE_SCOPE_MESSAGE)


def _get_folder(db: Session, project_id: uuid.UUID, folder_id: uuid.UUID) -> WatchedFolder:
    folder = (
        db.query(WatchedFolder)
        .filter(WatchedFolder.id == folder_id, WatchedFolder.project_id == project_id)
        .first()
    )
    if folder is None:
        raise HTTPException(status_code=404, detail="Watched folder not found")
    return folder


def _normalized(path: Optional[str]) -> str:
    try:
        return source.normalize_relative_path(path if path is not None else "")
    except source.MediaSourceError as exc:
        raise _http(exc) from None


# Declared before the routes with a folder id in them, so that a literal segment is never
# taken for one.

@router.get("", response_model=WatchedFoldersResponse)
def list_watched_folders(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    result = folders_service.overview(db, project_id)
    # The session is let go before the file system is asked anything.
    db.commit()
    result.root_available = folders_service.check_live(result.scope_path, result.folders)
    return result


@router.get("/browse", response_model=MediaBrowseResponse)
def browse_media_folders(
    project_id: uuid.UUID,
    path: Optional[str] = Query(None, max_length=4096),
    whole_root: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The folders directly inside `path`, for the picker. With no path, the top of what
    the project may reach: its limit, or the whole media root."""
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    if whole_root and not is_instance_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an instance administrator can browse the whole media folder.",
        )
    scope = None if whole_root else folders_service.get_scope(db, project_id)
    top = scope or ""
    current = _normalized(path) if path else top
    if not folders_service.scope_allows(scope, current):
        raise _outside_scope()
    db.commit()
    try:
        names, truncated = source.bounded(
            source.list_subdirectories, current, folders_service.BROWSE_LIMIT
        )
    except source.MediaSourceError as exc:
        raise _http(exc) from None
    return MediaBrowseResponse(
        path=current,
        root_path=top,
        parent_path=None if current == top else source.parent_path(current),
        entries=[MediaFolderEntry(name=n, path=source.join_path(current, n)) for n in names],
        truncated=truncated,
    )


@router.put("/scope", response_model=MediaScopeResponse)
def set_media_scope(
    project_id: uuid.UUID,
    body: MediaScopeUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Limit the project to one folder of the media root and what is under it, or lift the
    limit. Instance administrators only: it is what keeps teams that share a mount apart."""
    require_live_project(db, project_id)
    if not is_instance_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an instance administrator can limit the folders a project may use.",
        )
    path = _normalized(body.path)
    if path:
        db.commit()
        try:
            source.bounded(source.resolve_directory, path, exact_names=True)
        except source.MediaSourceError as exc:
            raise _http(exc) from None
    folders_service.lock_project_watched_folders(db, project_id)
    current = db.get(ProjectMediaScope, project_id)
    if path != (current.relative_path if current is not None else ""):
        if path == "":
            db.delete(current)
        elif current is None:
            db.add(ProjectMediaScope(project_id=project_id, relative_path=path, updated_by=current_user.id))
        else:
            current.relative_path = path
            current.updated_by = current_user.id
        # Each folder is looked at again by the importer's next pass, which is what tells it
        # whether it is inside the new limit, and what it remembered of the old one is dropped.
        db.query(WatchedFolder).filter(WatchedFolder.project_id == project_id).update(
            {"last_scan_at": None, "last_error": None, "updated_at": WatchedFolder.updated_at},
            synchronize_session=False,
        )
        log_activity(
            db, "media_scope_updated", user_id=current_user.id, project_id=project_id,
            payload={"path": path or None},
        )
        db.commit()
    return MediaScopeResponse(scope_path=path or None)


@router.post("", response_model=WatchedFolderResponse, status_code=status.HTTP_201_CREATED)
def add_watched_folder(
    project_id: uuid.UUID,
    body: WatchedFolderCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    path = _normalized(body.path)
    scope = folders_service.get_scope(db, project_id)
    if not folders_service.scope_allows(scope, path):
        raise _outside_scope()
    db.commit()
    # The folder has to exist as it is spelled, and be reachable without a link.
    try:
        source.bounded(source.resolve_directory, path, exact_names=True)
    except source.MediaSourceError as exc:
        raise _http(exc) from None

    folders_service.lock_project_watched_folders(db, project_id)
    existing = folders_service.project_folders(db, project_id)
    if len(existing) >= folders_service.MAX_FOLDERS_PER_PROJECT:
        raise HTTPException(
            status_code=409,
            detail=f"A project can watch at most {folders_service.MAX_FOLDERS_PER_PROJECT} folders.",
        )
    conflict = folders_service.find_conflict(existing, path, body.include_subfolders)
    if conflict is not None:
        raise HTTPException(
            status_code=409,
            detail=folders_service.conflict_message(path, body.include_subfolders, conflict),
        )
    folder = WatchedFolder(
        project_id=project_id,
        relative_path=path,
        enabled=body.enabled,
        include_subfolders=body.include_subfolders,
        storage_mode=body.storage_mode,
        created_by=current_user.id,
    )
    db.add(folder)
    log_activity(
        db, "watched_folder_added", user_id=current_user.id, project_id=project_id,
        payload={
            "path": path, "include_subfolders": body.include_subfolders, "enabled": body.enabled,
            "storage_mode": body.storage_mode,
        },
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=folders_service.conflict_message(path, body.include_subfolders, folder)
        ) from None
    result = folders_service.folder_view(db, folder)
    db.commit()
    folders_service.check_live(scope, [result])
    return result


@router.patch("/{folder_id}", response_model=WatchedFolderResponse)
def update_watched_folder(
    project_id: uuid.UUID,
    folder_id: uuid.UUID,
    body: WatchedFolderUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    folders_service.lock_project_watched_folders(db, project_id)
    folder = _get_folder(db, project_id, folder_id)

    changes: dict[str, object] = {}
    if body.include_subfolders is not None and body.include_subfolders != folder.include_subfolders:
        if body.include_subfolders:
            conflict = folders_service.find_conflict(
                folders_service.project_folders(db, project_id),
                folder.relative_path, True, exclude_id=folder.id,
            )
            if conflict is not None:
                raise HTTPException(
                    status_code=409,
                    detail=folders_service.conflict_message(folder.relative_path, True, conflict),
                )
        folder.include_subfolders = body.include_subfolders
        changes["include_subfolders"] = body.include_subfolders
    if body.enabled is not None and body.enabled != folder.enabled:
        folder.enabled = body.enabled
        changes["enabled"] = body.enabled
    if body.storage_mode is not None and body.storage_mode != folder.storage_mode:
        folder.storage_mode = body.storage_mode
        changes["storage_mode"] = body.storage_mode
        folders_service.retry_in_new_mode(db, folder.id)
    if changes:
        # Looked at again by the importer's next pass, ahead of the folders it has seen.
        folder.last_scan_at = None
        folder.last_error = None
        log_activity(
            db, "watched_folder_updated", user_id=current_user.id, project_id=project_id,
            payload={"path": folder.relative_path, **changes},
        )
        db.commit()
    scope = folders_service.get_scope(db, project_id)
    result = folders_service.folder_view(db, folder)
    db.commit()
    folders_service.check_live(scope, [result])
    return result


@router.delete("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_watched_folder(
    project_id: uuid.UUID,
    folder_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stop importing from a folder. What it already imported stays in the project, and the
    record of it stays too, so adding the folder back does not import it twice."""
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    folders_service.lock_project_watched_folders(db, project_id)
    folder = _get_folder(db, project_id, folder_id)
    # Files that were seen but never started have nothing to keep; the next scan finds them
    # again if the folder is added back.
    db.query(WatchedFolderFile).filter(
        WatchedFolderFile.watched_folder_id == folder.id,
        WatchedFolderFile.status.in_((WatchedFileStatus.pending, WatchedFileStatus.failed)),
        WatchedFolderFile.version_id.is_(None),
    ).delete(synchronize_session=False)
    log_activity(
        db, "watched_folder_removed", user_id=current_user.id, project_id=project_id,
        payload={"path": folder.relative_path},
    )
    db.delete(folder)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
