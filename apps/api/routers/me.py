from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select
from datetime import datetime, timezone, timedelta
from typing import Optional
from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.user import User
from ..models.asset import Asset, AssetVersion
from ..models.folder import Folder
from ..models.project import Project, ProjectMember
from ..models.share import AssetShare
from ..models.activity import Mention, Notification
from ..models.comment import Comment
from ..schemas.asset import AssetResponse, NotificationResponse
from ..routers.assets import _build_asset_response, _build_asset_responses_bulk
from ..services.search import escape_like
from ..services.permissions import accessible_asset_clause

router = APIRouter(prefix="/me", tags=["me"])


@router.get("/assets", response_model=list[AssetResponse])
def list_my_assets(
    filter: Optional[str] = Query(default=None, description="owned|uploaded|shared|mentioned|assigned|due_soon"),
    q: Optional[str] = Query(default=None, description="Search by asset name"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Newest first, by when the asset was created; `uploaded` pages by its own time.
    newest_first = Asset.created_at.desc()

    if filter == "owned":
        query = db.query(Asset).filter(
            Asset.created_by == current_user.id,
            Asset.deleted_at.is_(None),
        )

    elif filter == "uploaded":
        # Every asset the caller has uploaded a live version of, whoever created
        # the asset: a new version of a colleague's asset is the caller's upload,
        # and `owned` (the asset's creator) leaves it out. Newest upload first,
        # so an asset created long ago that the caller sent a version of today is
        # on the first page. A version deleted on its own, a discarded upload
        # included, no longer counts. Each response carries the version it is
        # listed for as `uploaded_version`.
        uploads = (
            db.query(
                AssetVersion.asset_id,
                func.max(AssetVersion.created_at).label("uploaded_at"),
            )
            .filter(
                AssetVersion.created_by == current_user.id,
                AssetVersion.deleted_at.is_(None),
            )
            .group_by(AssetVersion.asset_id)
            .subquery()
        )
        query = db.query(Asset).join(uploads, uploads.c.asset_id == Asset.id).filter(
            Asset.deleted_at.is_(None),
        )
        newest_first = uploads.c.uploaded_at.desc()

    elif filter == "shared":
        shared_ids = db.query(AssetShare.asset_id).filter(
            AssetShare.shared_with_user_id == current_user.id,
            AssetShare.deleted_at.is_(None),
        ).subquery()
        query = db.query(Asset).filter(
            Asset.id.in_(shared_ids),
            Asset.deleted_at.is_(None),
        )

    elif filter == "mentioned":
        # Only a mention in a comment the asset's listing still shows: the rule
        # of `_comment_is_listed`, so the two change together, but in one query
        # for every mention at once rather than a walk per comment. From each
        # mentioned comment it goes up `parent_id` only through comments that
        # are live and on the same asset, and the mention counts when that
        # reaches a root on a live version of the asset. The root decides, not
        # the comment's own `version_id`: the listings select a thread by its
        # root. UNION, not UNION ALL, so a cycle in bad data ends.
        #
        # Seeded only from assets the user can still open, so the walk covers
        # nothing the filters below would drop anyway: nothing in a trashed
        # project, and nothing the user has lost access to.
        chain = (
            select(Comment.id, Comment.parent_id, Comment.asset_id, Comment.version_id)
            .join(Asset, Asset.id == Comment.asset_id)
            .join(Mention, Mention.comment_id == Comment.id)
            .where(
                Mention.mentioned_user_id == current_user.id,
                Comment.deleted_at.is_(None),
                Asset.deleted_at.is_(None),
                accessible_asset_clause(current_user),
            )
            .cte("mentioned_chain", recursive=True)
        )
        chain = chain.union(
            select(Comment.id, Comment.parent_id, Comment.asset_id, Comment.version_id)
            .where(
                Comment.id == chain.c.parent_id,
                Comment.asset_id == chain.c.asset_id,
                Comment.deleted_at.is_(None),
            )
        )
        # Materialized, so the version check runs once over the roots rather
        # than once per asset when the planner misjudges the table sizes.
        listed = (
            select(chain.c.asset_id)
            .join(AssetVersion, AssetVersion.id == chain.c.version_id)
            .where(
                chain.c.parent_id.is_(None),
                AssetVersion.asset_id == chain.c.asset_id,
                AssetVersion.deleted_at.is_(None),
            )
            .cte("mentioned_listed")
            .prefix_with("MATERIALIZED")
        )
        query = db.query(Asset).filter(Asset.id.in_(select(listed.c.asset_id)), Asset.deleted_at.is_(None))

    elif filter == "assigned":
        query = db.query(Asset).filter(
            Asset.assignee_id == current_user.id,
            Asset.deleted_at.is_(None),
        )

    elif filter == "due_soon":
        now = datetime.now(timezone.utc)
        query = db.query(Asset).filter(
            Asset.assignee_id == current_user.id,
            Asset.due_date.isnot(None),
            Asset.due_date <= now + timedelta(days=7),
            Asset.deleted_at.is_(None),
        )

    else:
        # All accessible: member of project OR directly shared OR assigned
        project_ids = db.query(ProjectMember.project_id).filter(
            ProjectMember.user_id == current_user.id,
            ProjectMember.deleted_at.is_(None),
        ).subquery()
        shared_ids = db.query(AssetShare.asset_id).filter(
            AssetShare.shared_with_user_id == current_user.id,
            AssetShare.deleted_at.is_(None),
        ).subquery()
        query = db.query(Asset).filter(
            Asset.deleted_at.is_(None),
        ).filter(
            or_(
                Asset.project_id.in_(project_ids),
                Asset.id.in_(shared_ids),
                Asset.assignee_id == current_user.id,
            )
        )

    # Nothing from a project in the trash, whichever filter found it.
    query = query.join(Project, Project.id == Asset.project_id).filter(Project.deleted_at.is_(None))
    # And nothing the user can no longer open, whichever filter found it. Being
    # mentioned on an asset, or assigned to it, is a record of the past and not a
    # way in: once someone has left the project or their share has ended, the
    # asset leaves these lists with it, as it does GET /assets/{id}.
    query = query.filter(accessible_asset_clause(current_user))

    # Apply search filter
    if q and q.strip():
        query = query.filter(Asset.name.ilike(f"%{escape_like(q.strip())}%"))

    assets = query.order_by(newest_first).offset(skip).limit(limit).all()
    return _build_asset_responses_bulk(
        assets, db, uploaded_by=current_user.id if filter == "uploaded" else None,
    )


@router.get("/folders")
def search_my_folders(
    q: Optional[str] = Query(default=None, description="Search by folder name"),
    limit: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Search folders across all projects the user has access to."""
    project_ids = db.query(ProjectMember.project_id).filter(
        ProjectMember.user_id == current_user.id,
        ProjectMember.deleted_at.is_(None),
    ).subquery()

    query = db.query(Folder).join(Project, Project.id == Folder.project_id).filter(
        Folder.project_id.in_(project_ids),
        Folder.deleted_at.is_(None),
        Project.deleted_at.is_(None),
    )
    if q and q.strip():
        query = query.filter(Folder.name.ilike(f"%{escape_like(q.strip())}%"))

    folders = query.order_by(Folder.name).limit(limit).all()

    # Include project name for context
    results = []
    for f in folders:
        project = db.query(Project).filter(Project.id == f.project_id).first()
        results.append({
            "id": str(f.id),
            "name": f.name,
            "project_id": str(f.project_id),
            "project_name": project.name if project else None,
            "item_count": f.item_count if hasattr(f, 'item_count') else 0,
        })
    return results


## Notification endpoints moved to routers/notifications.py (enriched responses)
