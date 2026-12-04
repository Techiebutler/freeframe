from collections import deque
from contextlib import contextmanager
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.asset import Asset
from ..models.folder import Folder
from ..models.project import Project, ProjectRole
from ..models.user import User
from ..schemas.folder import (
    AssetMoveRequest,
    BulkMoveRequest,
    FolderCreate,
    FolderResponse,
    FolderTreeNode,
    FolderUpdate,
)
from ..services.permissions import require_project_role
from ..tasks.purge_tasks import purge_trashed_assets

router = APIRouter(tags=["folders"])

MAX_FOLDER_DEPTH = 10


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _get_folder(db: Session, folder_id: uuid.UUID) -> Folder:
    folder = (
        db.query(Folder)
        .filter(Folder.id == folder_id, Folder.deleted_at.is_(None))
        .first()
    )
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    return folder


def _get_deleted_folder(db: Session, folder_id: uuid.UUID) -> Folder:
    # allow-soft-deleted: lookup trashed folder for restore/purge
    folder = (
        db.query(Folder)
        .filter(Folder.id == folder_id, Folder.deleted_at.isnot(None))
        .first()
    )
    if not folder:
        raise HTTPException(status_code=404, detail="Deleted folder not found")
    return folder


def _folder_name_conflict(name: Optional[str]) -> HTTPException:
    if name is None:
        return HTTPException(status_code=409, detail="A folder with that name already exists here")
    return HTTPException(status_code=409, detail=f"A folder named '{name}' already exists here")


def _ensure_folder_name_free(
    db: Session,
    project_id: uuid.UUID,
    parent_id: Optional[uuid.UUID],
    name: str,
    exclude_ids: tuple[uuid.UUID, ...] = (),
) -> None:
    """Refuse a second live folder called `name` under `parent_id`.

    uq_folder_name_per_parent allows one live folder per name and parent (a
    trashed folder frees its name). Left to the index, a collision is a 500.
    Root level is exempt, as in the index: a NULL parent never equals another.
    """
    if parent_id is None:
        return
    query = db.query(Folder.id).filter(
        Folder.project_id == project_id,
        Folder.parent_id == parent_id,
        Folder.name == name,
        Folder.deleted_at.is_(None),
    )
    if exclude_ids:
        query = query.filter(Folder.id.notin_(exclude_ids))
    if query.first() is not None:
        raise _folder_name_conflict(name)


@contextmanager
def _folder_name_guard(db: Session, name: Optional[str]):
    """Turn the index's own refusal into the same 409, for a sibling a concurrent
    request created after _ensure_folder_name_free looked."""
    try:
        yield
    except IntegrityError as e:
        db.rollback()
        if "uq_folder_name_per_parent" not in str(e.orig):
            raise
        raise _folder_name_conflict(name) from e


def _get_descendant_ids(db: Session, folder_id: uuid.UUID) -> list[uuid.UUID]:
    """Get all descendant folder IDs (BFS)."""
    descendants: list[uuid.UUID] = []
    queue = deque([folder_id])
    visited: set[uuid.UUID] = set()
    while queue:
        current = queue.popleft()
        if current in visited:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder hierarchy contains a cycle",
            )
        visited.add(current)
        children = (
            db.query(Folder.id)
            .filter(Folder.parent_id == current, Folder.deleted_at.is_(None))
            .all()
        )
        for (child_id,) in children:
            descendants.append(child_id)
            queue.append(child_id)
    return descendants


def _get_depth(db: Session, folder_id: Optional[uuid.UUID]) -> int:
    """Count depth from root to folder_id."""
    depth = 0
    current_id = folder_id
    visited: set[uuid.UUID] = set()
    while current_id:
        if current_id in visited:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder hierarchy contains a cycle",
            )
        visited.add(current_id)
        depth += 1
        folder = db.query(Folder.parent_id).filter(
            Folder.id == current_id,
            Folder.deleted_at.is_(None),
        ).first()
        if not folder:
            break
        current_id = folder.parent_id
    return depth


def _compute_item_count(db: Session, folder_id: uuid.UUID) -> int:
    """Count immediate subfolders + assets in a folder."""
    subfolder_count = (
        db.query(func.count(Folder.id))
        .filter(Folder.parent_id == folder_id, Folder.deleted_at.is_(None))
        .scalar()
        or 0
    )
    asset_count = (
        db.query(func.count(Asset.id))
        .filter(Asset.folder_id == folder_id, Asset.deleted_at.is_(None))
        .scalar()
        or 0
    )
    return subfolder_count + asset_count


def _batch_item_counts(
    db: Session,
    folder_ids: list[uuid.UUID],
) -> dict[uuid.UUID, int]:
    if not folder_ids:
        return {}
    subfolder_counts = dict(
        db.query(Folder.parent_id, func.count(Folder.id))
        .filter(
            Folder.parent_id.in_(folder_ids),
            Folder.deleted_at.is_(None),
        )
        .group_by(Folder.parent_id)
        .all()
    )
    asset_counts = dict(
        db.query(Asset.folder_id, func.count(Asset.id))
        .filter(
            Asset.folder_id.in_(folder_ids),
            Asset.deleted_at.is_(None),
        )
        .group_by(Asset.folder_id)
        .all()
    )
    return {
        folder_id: (
            subfolder_counts.get(folder_id, 0)
            + asset_counts.get(folder_id, 0)
        )
        for folder_id in folder_ids
    }


def _folder_to_response(db: Session, folder: Folder) -> FolderResponse:
    resp = FolderResponse.model_validate(folder)
    resp.item_count = _compute_item_count(db, folder.id)
    return resp


def _parse_folder_filter(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid folder ID",
        ) from exc


def _get_descendant_ids_including_deleted(db: Session, folder_id: uuid.UUID) -> list[uuid.UUID]:
    """Get all descendant folder IDs including soft-deleted ones."""
    descendants: list[uuid.UUID] = []
    queue = deque([folder_id])
    visited: set[uuid.UUID] = set()
    while queue:
        current = queue.popleft()
        if current in visited:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder hierarchy contains a cycle",
            )
        visited.add(current)
        # allow-soft-deleted: function intentionally traverses soft-deleted descendants
        children = db.query(Folder.id).filter(Folder.parent_id == current).all()
        for (child_id,) in children:
            descendants.append(child_id)
            queue.append(child_id)
    return descendants


def _max_subtree_depth(
    db: Session,
    folder_id: uuid.UUID,
    excluded_ids: set[uuid.UUID] | None = None,
) -> int:
    """Get the max depth of the subtree rooted at folder_id."""
    max_depth = 0
    queue = deque([(folder_id, 0)])
    visited: set[uuid.UUID] = set()
    excluded = excluded_ids or set()
    while queue:
        current, depth = queue.popleft()
        if current in visited:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Folder hierarchy contains a cycle",
            )
        visited.add(current)
        children = (
            db.query(Folder.id)
            .filter(Folder.parent_id == current, Folder.deleted_at.is_(None))
            .all()
        )
        for (child_id,) in children:
            if child_id in excluded:
                continue
            child_depth = depth + 1
            if child_depth > max_depth:
                max_depth = child_depth
            queue.append((child_id, child_depth))
    return max_depth


def _lock_active_project(db: Session, project_id: uuid.UUID) -> Project:
    project = db.query(Project).filter(
        Project.id == project_id,
        Project.deleted_at.is_(None),
    ).with_for_update().first()
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


# ─── CRUD ─────────────────────────────────────────────────────────────────────


@router.post(
    "/projects/{project_id}/folders",
    response_model=FolderResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_folder(
    project_id: uuid.UUID,
    body: FolderCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.editor)
    _lock_active_project(db, project_id)

    # Validate parent exists and belongs to project
    if body.parent_id:
        parent = _get_folder(db, body.parent_id)
        if parent.project_id != project_id:
            raise HTTPException(status_code=400, detail="Parent folder not in this project")
        # Check depth
        depth = _get_depth(db, body.parent_id)
        if depth >= MAX_FOLDER_DEPTH:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum folder depth of {MAX_FOLDER_DEPTH} exceeded",
            )

    _ensure_folder_name_free(db, project_id, body.parent_id, body.name)

    folder = Folder(
        project_id=project_id,
        parent_id=body.parent_id,
        name=body.name,
        created_by=current_user.id,
    )
    db.add(folder)
    with _folder_name_guard(db, body.name):
        db.commit()
    db.refresh(folder)
    return _folder_to_response(db, folder)


@router.get("/projects/{project_id}/folders", response_model=list[FolderResponse])
def list_folders(
    project_id: uuid.UUID,
    parent_id: Optional[str] = Query(None, description="Filter by parent_id. 'root' for root level."),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    query = db.query(Folder).filter(
        Folder.project_id == project_id,
        Folder.deleted_at.is_(None),
    )
    if parent_id == "root":
        query = query.filter(Folder.parent_id.is_(None))
    elif parent_id is not None:
        query = query.filter(Folder.parent_id == _parse_folder_filter(parent_id))

    folders = query.order_by(Folder.created_at.desc()).all()
    counts = _batch_item_counts(db, [folder.id for folder in folders])
    responses = []
    for folder in folders:
        response = FolderResponse.model_validate(folder)
        response.item_count = counts.get(folder.id, 0)
        responses.append(response)
    return responses


@router.get("/projects/{project_id}/folder-tree", response_model=list[FolderTreeNode])
def get_folder_tree(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    all_folders = db.query(Folder).filter(
        Folder.project_id == project_id,
        Folder.deleted_at.is_(None),
    ).all()

    # Batch-compute item counts (avoid N+1 queries)
    folder_ids = [f.id for f in all_folders]

    subfolder_counts = dict(
        db.query(Folder.parent_id, func.count(Folder.id))
        .filter(Folder.parent_id.in_(folder_ids), Folder.deleted_at.is_(None))
        .group_by(Folder.parent_id)
        .all()
    ) if folder_ids else {}

    asset_counts = dict(
        db.query(Asset.folder_id, func.count(Asset.id))
        .filter(Asset.folder_id.in_(folder_ids), Asset.deleted_at.is_(None))
        .group_by(Asset.folder_id)
        .all()
    ) if folder_ids else {}

    # Build tree in Python
    folder_map: dict[uuid.UUID, FolderTreeNode] = {}
    for f in all_folders:
        folder_map[f.id] = FolderTreeNode(
            id=f.id,
            name=f.name,
            parent_id=f.parent_id,
            item_count=(subfolder_counts.get(f.id, 0) + asset_counts.get(f.id, 0)),
        )

    roots: list[FolderTreeNode] = []
    for node in folder_map.values():
        if node.parent_id and node.parent_id in folder_map:
            folder_map[node.parent_id].children.append(node)
        else:
            roots.append(node)

    # Name order at every level, the same order the project grid shows
    def by_name(nodes: list[FolderTreeNode]) -> list[FolderTreeNode]:
        nodes.sort(key=lambda n: n.name.casefold())
        for n in nodes:
            by_name(n.children)
        return nodes

    return by_name(roots)


@router.patch("/folders/{folder_id}", response_model=FolderResponse)
def update_folder(
    folder_id: uuid.UUID,
    body: FolderUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)

    # The name and parent the folder ends up with, checked together below
    name = body.name if body.name is not None else folder.name
    parent_id = folder.parent_id

    # Handle parent_id move (only if explicitly set)
    if "parent_id" in body.model_fields_set:
        _lock_active_project(db, folder.project_id)
        folder = _get_folder(db, folder_id)
        new_parent_id = body.parent_id
        descendants = _get_descendant_ids(db, folder_id)
        max_subtree = _max_subtree_depth(db, folder_id)
        depth = 0
        if new_parent_id is not None:
            # Can't move into self or descendant
            if new_parent_id == folder_id or new_parent_id in descendants:
                raise HTTPException(status_code=400, detail="Cannot move folder into itself or a subfolder")
            parent = _get_folder(db, new_parent_id)
            if parent.project_id != folder.project_id:
                raise HTTPException(status_code=400, detail="Target folder not in same project")
            # Check depth
            depth = _get_depth(db, new_parent_id)
        if depth + max_subtree + 1 > MAX_FOLDER_DEPTH:
            raise HTTPException(
                status_code=400,
                detail=f"Move would exceed maximum folder depth of {MAX_FOLDER_DEPTH}",
            )
        parent_id = new_parent_id

    _ensure_folder_name_free(db, folder.project_id, parent_id, name, exclude_ids=(folder_id,))

    folder.name = name
    folder.parent_id = parent_id
    with _folder_name_guard(db, name):
        db.commit()
    db.refresh(folder)
    return _folder_to_response(db, folder)


@router.delete("/folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_folder(
    folder_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)
    _lock_active_project(db, folder.project_id)
    folder = _get_folder(db, folder_id)

    now = datetime.now(timezone.utc)

    # Cascade soft-delete: folder + all descendants + their assets. Items
    # already in trash keep their own deleted_at, so restoring this folder
    # (which matches on this cascade's timestamp) won't resurrect them.
    all_folder_ids = [folder_id] + _get_descendant_ids(db, folder_id)

    db.query(Folder).filter(Folder.id.in_(all_folder_ids), Folder.deleted_at.is_(None)).update(
        {"deleted_at": now}, synchronize_session="fetch"
    )
    db.query(Asset).filter(Asset.folder_id.in_(all_folder_ids), Asset.deleted_at.is_(None)).update(
        {"deleted_at": now}, synchronize_session="fetch"
    )

    db.commit()


# ─── Move ─────────────────────────────────────────────────────────────────────


@router.patch("/assets/{asset_id}/move", response_model=dict)
def move_asset(
    asset_id: uuid.UUID,
    body: AssetMoveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")

    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    _lock_active_project(db, asset.project_id)

    if body.folder_id is not None:
        target = _get_folder(db, body.folder_id)
        if target.project_id != asset.project_id:
            raise HTTPException(status_code=400, detail="Target folder not in same project")

    asset.folder_id = body.folder_id
    db.commit()
    return {"ok": True}


@router.post("/projects/{project_id}/bulk-move", response_model=dict)
def bulk_move(
    project_id: uuid.UUID,
    body: BulkMoveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.editor)
    _lock_active_project(db, project_id)

    # Validate target folder
    if body.target_folder_id is not None:
        target = _get_folder(db, body.target_folder_id)
        if target.project_id != project_id:
            raise HTTPException(status_code=400, detail="Target folder not in this project")

    assets: list[Asset] = []
    if body.asset_ids:
        assets = (
            db.query(Asset)
            .filter(
                Asset.id.in_(body.asset_ids),
                Asset.project_id == project_id,
                Asset.deleted_at.is_(None),
            )
            .all()
        )
        if len(assets) != len(body.asset_ids):
            raise HTTPException(status_code=400, detail="Some assets not found in this project")

    moved_folders: list[Folder] = []
    if body.folder_ids:
        moved_folders = (
            db.query(Folder)
            .filter(
                Folder.id.in_(body.folder_ids),
                Folder.project_id == project_id,
                Folder.deleted_at.is_(None),
            )
            .all()
        )
        if len(moved_folders) != len(body.folder_ids):
            raise HTTPException(status_code=400, detail="Some folders not found in this project")

    target_depth = _get_depth(db, body.target_folder_id) if body.target_folder_id else 0
    selected_ids = {folder.id for folder in moved_folders}
    for folder in moved_folders:
        descendants = set(_get_descendant_ids(db, folder.id))
        if body.target_folder_id == folder.id or body.target_folder_id in descendants:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot move folder '{folder.name}' into itself or a subfolder",
            )
        subtree_depth = _max_subtree_depth(
            db,
            folder.id,
            selected_ids - {folder.id},
        )
        if target_depth + 1 + subtree_depth > MAX_FOLDER_DEPTH:
            raise HTTPException(
                status_code=400,
                detail=f"Move would exceed maximum folder depth of {MAX_FOLDER_DEPTH}",
            )

    # Moved folders may not collide with what is already in the target, nor with
    # each other (root is exempt, as in the index).
    moving_ids = tuple(folder.id for folder in moved_folders)
    moving_names: set[str] = set()
    for folder in moved_folders:
        if body.target_folder_id is not None and folder.name in moving_names:
            raise _folder_name_conflict(folder.name)
        moving_names.add(folder.name)
        _ensure_folder_name_free(
            db, project_id, body.target_folder_id, folder.name, exclude_ids=moving_ids,
        )

    for asset in assets:
        asset.folder_id = body.target_folder_id
    for folder in moved_folders:
        folder.parent_id = body.target_folder_id

    # The name a collision at commit is reported under: unknown when several moved.
    only_name = moved_folders[0].name if len(moved_folders) == 1 else None
    with _folder_name_guard(db, only_name):
        db.commit()
    return {"ok": True, "moved_assets": len(body.asset_ids), "moved_folders": len(body.folder_ids)}


# ─── Trash & Restore ─────────────────────────────────────────────────────────


@router.get("/projects/{project_id}/trash", response_model=dict)
def list_trash(
    project_id: uuid.UUID,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    # allow-soft-deleted: list trashed folders
    deleted_folders = (
        db.query(Folder)
        .filter(Folder.project_id == project_id, Folder.deleted_at.isnot(None))
        .order_by(Folder.deleted_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    # allow-soft-deleted: list trashed assets
    deleted_assets = (
        db.query(Asset)
        .filter(Asset.project_id == project_id, Asset.deleted_at.isnot(None))
        .order_by(Asset.deleted_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    return {
        "folders": [
            {
                "id": str(f.id),
                "name": f.name,
                "type": "folder",
                "parent_id": str(f.parent_id) if f.parent_id else None,
                "deleted_at": f.deleted_at.isoformat() if f.deleted_at else None,
            }
            for f in deleted_folders
        ],
        "assets": [
            {
                "id": str(a.id),
                "name": a.name,
                "type": a.asset_type,
                "folder_id": str(a.folder_id) if a.folder_id else None,
                "deleted_at": a.deleted_at.isoformat() if a.deleted_at else None,
            }
            for a in deleted_assets
        ],
    }


@router.post("/projects/{project_id}/trash/empty", response_model=dict)
def empty_trash(
    project_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.owner)
    _lock_active_project(db, project_id)
    return purge_trashed_assets(
        db,
        project_id=project_id,
        older_than=datetime.now(timezone.utc),
    )


@router.post("/assets/{asset_id}/restore", response_model=dict)
def restore_asset(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # allow-soft-deleted: lookup trashed asset for restore
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.isnot(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Deleted asset not found")

    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    # If parent folder is deleted, move to root
    if asset.folder_id:
        parent_folder = (
            db.query(Folder)
            .filter(Folder.id == asset.folder_id, Folder.deleted_at.is_(None))
            .first()
        )
        if not parent_folder:
            asset.folder_id = None

    asset.deleted_at = None
    db.commit()
    return {"ok": True}


@router.post("/folders/{folder_id}/restore", response_model=dict)
def restore_folder(
    folder_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_deleted_folder(db, folder_id)

    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)
    _lock_active_project(db, folder.project_id)
    folder = _get_deleted_folder(db, folder_id)

    descendant_ids = _get_descendant_ids_including_deleted(db, folder_id)

    # If parent folder is deleted, restore to root
    if folder.parent_id:
        parent = (
            db.query(Folder)
            .filter(Folder.id == folder.parent_id, Folder.deleted_at.is_(None))
            .first()
        )
        if not parent:
            folder.parent_id = None

    # Its name may have been taken while it sat in the trash
    _ensure_folder_name_free(db, folder.project_id, folder.parent_id, folder.name)

    # Restore only what this folder's delete cascaded (same deleted_at);
    # things trashed separately before it stay in trash.
    cascade_deleted_at = folder.deleted_at
    folder.deleted_at = None
    all_ids = [folder_id] + descendant_ids

    # allow-soft-deleted: restore folders deleted in the same cascade
    db.query(Folder).filter(Folder.id.in_(all_ids), Folder.deleted_at == cascade_deleted_at).update(
        {"deleted_at": None}, synchronize_session="fetch"
    )
    # allow-soft-deleted: restore assets deleted in the same cascade
    db.query(Asset).filter(Asset.folder_id.in_(all_ids), Asset.deleted_at == cascade_deleted_at).update(
        {"deleted_at": None}, synchronize_session="fetch"
    )

    with _folder_name_guard(db, folder.name):
        db.commit()
    return {"ok": True}
