from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session
from ..database import get_db
from ..middleware.auth import get_current_user
from ..models.user import User, GuestUser
from ..models.asset import Asset
from ..models.project import Project
from ..models.activity import Notification
from ..models.comment import Comment
from ..schemas.asset import NotificationResponse
from ..services.permissions import accessible_asset_clause
from .comments import _comment_is_listed
import uuid

router = APIRouter(tags=["notifications"])


_LIMIT = 50
_PAGE = 100


def _notification_item(
    db: Session,
    n: Notification,
    asset: Asset,
    comment: "Comment | None",
) -> "NotificationResponse | None":
    """The notification as the bell shows it, or None when it must be left out.

    `asset` is one the user can open and `comment`, when the notification names
    one, is live and on that asset: the query has already seen to both. What is
    left is what only a walk up the thread can tell.
    """
    actor_name = None
    actor_is_guest = False
    comment_preview = None

    if comment is not None:
        if not _comment_is_listed(db, comment):
            return None
        comment_preview = comment.body[:100] if comment.body else None
        # Get actor from comment author
        if comment.author_id:
            author = db.query(User).filter(User.id == comment.author_id).first()
            if author:
                actor_name = author.name
        # A share-link guest has no account; the comment names them instead
        elif comment.guest_author_id:
            guest = db.query(GuestUser).filter(GuestUser.id == comment.guest_author_id).first()
            if guest:
                actor_name = guest.name
                actor_is_guest = True

    # A notification that stored its own actor (a verdict) names it directly: the
    # actor may be a guest with no comment to resolve a name from, and the stored
    # name already carries any "(guest)" tag.
    if n.actor_name:
        actor_name = n.actor_name

    return NotificationResponse(
        id=n.id,
        type=n.type,
        asset_id=n.asset_id,
        comment_id=n.comment_id,
        read=n.read,
        created_at=n.created_at,
        asset_name=asset.name,
        actor_name=actor_name,
        actor_is_guest=actor_is_guest,
        comment_preview=comment_preview,
        project_id=asset.project_id,
        detail=n.detail,
    )


@router.get("/me/notifications", response_model=list[NotificationResponse], operation_id="get_my_notifications")
def list_notifications(
    unread_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Only notifications about live content the user can still open. Each one
    # names its asset and quotes its comment as it stands now, so once the asset
    # is in the trash, its project is deleted, or the user has been removed from
    # the project or their share has ended, the notification is left out: it
    # would otherwise go on quoting the team's comments and every later edit of
    # them. Access is `accessible_asset_clause`, the SQL form of
    # `can_access_asset`, so the database pages past whatever is left out.
    #
    # A notification about a comment is left out with the comment once it is
    # deleted, and when it is not on the notification's asset: the listing
    # hangs a comment under its own asset only.
    query = (
        db.query(Notification, Asset, Comment)
        .join(Asset, Asset.id == Notification.asset_id)
        .join(Project, Project.id == Asset.project_id)
        .outerjoin(Comment, Comment.id == Notification.comment_id)
        .filter(
            Notification.user_id == current_user.id,
            Asset.deleted_at.is_(None),
            Project.deleted_at.is_(None),
            accessible_asset_clause(current_user),
            or_(
                Notification.comment_id.is_(None),
                and_(
                    Comment.deleted_at.is_(None),
                    Comment.asset_id == Notification.asset_id,
                ),
            ),
        )
    )
    if unread_only:
        query = query.filter(Notification.read == False)
    # The id breaks ties, so paging by offset never shows a row twice or skips one.
    query = query.order_by(Notification.created_at.desc(), Notification.id)

    # What SQL cannot see is a comment whose thread the listing has stopped
    # showing: one under a deleted comment, or in a thread that begins on a
    # deleted version. Those are dropped here, reading on page by page until the
    # 50 are found, rather than filtering one page and coming back short.
    results = []
    offset = 0
    while len(results) < _LIMIT:
        page = query.offset(offset).limit(_PAGE).all()
        if not page:
            break
        offset += len(page)
        for n, asset, comment in page:
            item = _notification_item(db, n, asset, comment)
            if item is not None:
                results.append(item)
                if len(results) == _LIMIT:
                    break
        if len(page) < _PAGE:
            break

    return results


@router.post("/me/notifications/{notification_id}/read", status_code=status.HTTP_204_NO_CONTENT)
def mark_notification_read(
    notification_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    notification = db.query(Notification).filter(
        Notification.id == notification_id,
        Notification.user_id == current_user.id,
    ).first()
    if not notification:
        raise HTTPException(status_code=404, detail="Notification not found")
    notification.read = True
    db.commit()


@router.post("/me/notifications/read-all", status_code=status.HTTP_204_NO_CONTENT)
def mark_all_notifications_read(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    db.query(Notification).filter(
        Notification.user_id == current_user.id,
        Notification.read == False,
    ).update({"read": True})
    db.commit()
