import json
import logging
import re
import subprocess
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_current_user, get_optional_user, optional_bearer_scheme
from ..middleware.share_auth import get_share_link
from .share_verdicts import _refuse_stale_sign_in
from .share import shown_versions
from ..services import event_service
from ..models.asset import Asset, AssetType, AssetVersion, MediaFile, ProcessingStatus
from ..models.instance_branding import InstanceBranding
from ..models.project import ProjectRole
from ..models.comment import (
    Annotation,
    Comment,
    CommentAttachment,
    CommentReaction,
    CommentVisibility,
    COMMENT_TREE_MAX_DEPTH,
)
from ..models.activity import Mention, Notification, NotificationType, ActivityLog, ActivityAction
from ..models.user import User, GuestUser
from ..models.share import ShareLink, ShareLinkActivity, ShareActivityAction, SharePermission
from ..schemas.comment import (
    AnnotationResponse,
    AttachmentResponse,
    AttachmentUploadRequest,
    AttachmentUploadResponse,
    AuthorInfo,
    GuestAuthorInfo,
    CommentCreate,
    CommentResponse,
    CommentUpdate,
    GuestCommentCreate,
    ReactionCreate,
    ReactionResponse,
)
from ..services import s3_service
from ..services import comment_export
from ..services.branding_service import DEFAULT_ORG_NAME
from ..services.guests import resolve_guest
from ..services.permissions import (
    require_asset_access, can_access_asset, can_access_asset_audited,
    validate_share_link_with_session, validate_asset_in_share,
    asset_project_is_live, require_project_role,
)
from ..tasks.email_tasks import send_mention_email, send_comment_email
from ..tasks.celery_app import send_task_safe

log = logging.getLogger(__name__)

router = APIRouter(tags=["comments"])

EXPORT_FORMATS = {
    "edl": ("text/plain; charset=utf-8", "edl"),
    "fcpxml": ("application/xml", "fcpxml"),
    "premiere_xml": ("application/xml", "xml"),
    "csv": ("text/csv; charset=utf-8", "csv"),
}
_START_TC_RE = re.compile(r"^\d{2}[:;]\d{2}[:;]\d{2}[:;]\d{2}$")


# ── Helpers ────────────────────────────────────────────────────────────────────

_DEFAULT_EDL_START_TC = "01:00:00:00"


def _start_timecode_is_valid(start_tc: str, spec) -> bool:
    if not _START_TC_RE.fullmatch(start_tc):
        return False
    hh, mm, ss, ff = (int(part) for part in re.split(r"[:;]", start_tc))
    return hh <= 23 and mm < 60 and ss < 60 and ff < spec.timebase


def _probe_linked_file(media_file, linked_path: str) -> Optional[dict]:
    """ffprobe's JSON for a linked file, read from the watched folder, or None when it cannot
    be read (the export then falls back to the default start timecode)."""
    from ..services import linked_media
    from ..services import media_source as source

    try:
        src = source.bounded(source.open_source_file, linked_path)
        try:
            return linked_media.run_ffprobe(src, timeout=15)
        finally:
            src.close()
    except (source.MediaSourceError, linked_media.LinkedMediaError) as exc:
        log.warning(
            "Could not probe embedded timecode for linked media file %s (%s)",
            getattr(media_file, "id", None),
            type(exc).__name__,
        )
        return None


def _probe_source_timecode(media_file: Optional[MediaFile], spec) -> Optional[str]:
    linked_path = getattr(media_file, "linked_path", None)
    if isinstance(linked_path, str) and linked_path:
        return _first_valid_timecode(_probe_linked_file(media_file, linked_path), spec)

    raw_key = getattr(media_file, "s3_key_raw", None)
    if not isinstance(raw_key, str) or not raw_key:
        return None

    try:
        source_url = s3_service.generate_internal_presigned_get_url(raw_key, expires_in=300)
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type:stream_tags=timecode:format_tags=timecode",
                "-of",
                "json",
                source_url,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:
        log.warning(
            "Could not probe embedded timecode for media file %s (%s)",
            getattr(media_file, "id", None),
            type(exc).__name__,
        )
        return None

    if result.returncode != 0:
        log.warning(
            "ffprobe exited with status %s for media file %s",
            result.returncode,
            getattr(media_file, "id", None),
        )
        return None

    try:
        probe_data = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        log.warning(
            "ffprobe returned invalid JSON for media file %s",
            getattr(media_file, "id", None),
        )
        return None

    return _first_valid_timecode(probe_data, spec)


def _first_valid_timecode(probe_data: Optional[dict], spec) -> Optional[str]:
    if not isinstance(probe_data, dict):
        return None

    candidates = []
    streams = probe_data.get("streams")
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("codec_type") != "video":
                continue
            tags = stream.get("tags")
            if isinstance(tags, dict) and isinstance(tags.get("timecode"), str):
                candidates.append(tags["timecode"])

    format_data = probe_data.get("format")
    if isinstance(format_data, dict):
        tags = format_data.get("tags")
        if isinstance(tags, dict) and isinstance(tags.get("timecode"), str):
            candidates.append(tags["timecode"])

    return next(
        (candidate for candidate in candidates if _start_timecode_is_valid(candidate, spec)),
        None,
    )


def _get_asset(db: Session, asset_id: uuid.UUID) -> Asset:
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset


def _on_a_live_version(asset_id: uuid.UUID):
    """Comments on a version that has not been deleted on its own (#419).

    A deleted version keeps its comments until the retention purge, so a
    restore brings them back. Until then a listing must leave them out: they
    belong to a cut nobody can open any more.
    """
    return Comment.version_id.in_(
        select(AssetVersion.id).where(
            AssetVersion.asset_id == asset_id,
            AssetVersion.deleted_at.is_(None),
        )
    )


def _thread_starts_on_a_live_version(db: Session, comment: Comment) -> bool:
    """Whether the thread `comment` sits in begins on a version that is not deleted.

    The comment listings select a thread by its root's version (`_on_a_live_version`
    on the top-level comments) and hang every reply under it by `parent_id` alone,
    whatever version the reply itself carries. So a comment is listed exactly when
    its root is on a live version, and a reply to it is only ever seen then. A
    reply's own `version_id` does not tell: rows written before replies took their
    parent's version can sit on v1 under a root on a deleted v2.

    One recursive query up the `parent_id` chain; UNION, not UNION ALL, so a cycle
    in bad data ends instead of looping.
    """
    chain = (
        select(Comment.id, Comment.parent_id, Comment.version_id)
        .where(Comment.id == comment.id)
        .cte("thread_chain", recursive=True)
    )
    chain = chain.union(
        select(Comment.id, Comment.parent_id, Comment.version_id)
        .where(Comment.id == chain.c.parent_id)
    )
    root_version = select(chain.c.version_id).where(chain.c.parent_id.is_(None))
    return db.query(AssetVersion.id).filter(
        AssetVersion.id.in_(root_version),
        AssetVersion.asset_id == comment.asset_id,
        AssetVersion.deleted_at.is_(None),
    ).first() is not None


def _comment_is_listed(db: Session, comment: Comment) -> bool:
    """Whether the asset's comment listing would show `comment` at all.

    It does when the comment and every comment above it are live and on the
    same asset (the listings hang a reply under its parent, and a deleted
    parent takes its whole thread with it), and the thread begins on a version
    that is not deleted. For a reader outside the listing that quotes a comment
    by id, such as a notification's preview, so it never quotes one the
    listing has stopped showing. Mentioned (`/me/assets`) applies the same rule
    to every mention in one query; change the two together.
    """
    if comment.deleted_at is not None:
        return False
    chain = (
        select(Comment.id, Comment.parent_id, Comment.asset_id, Comment.deleted_at)
        .where(Comment.id == comment.id)
        .cte("listed_chain", recursive=True)
    )
    chain = chain.union(
        select(Comment.id, Comment.parent_id, Comment.asset_id, Comment.deleted_at)
        .where(Comment.id == chain.c.parent_id)
    )
    broken = db.query(chain.c.id).filter(
        (chain.c.deleted_at.isnot(None)) | (chain.c.asset_id != comment.asset_id)
    ).first()
    if broken is not None:
        return False
    return _thread_starts_on_a_live_version(db, comment)


def _get_comment(db: Session, comment_id: uuid.UUID) -> Comment:
    comment = db.query(Comment).filter(Comment.id == comment_id, Comment.deleted_at.is_(None)).first()
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found")
    return comment


def _get_reachable_comment(
    db: Session, comment_id: uuid.UUID, current_user: User,
) -> tuple[Comment, Asset]:
    """The comment and its asset, for a caller who can reach that asset right now.

    For every route that takes a bare comment id. Anyone else gets the 404 an
    unknown id gets, the detail included, so the answer does not say whether
    the comment exists. Writing a comment once is not a standing grant: an
    author who has since been removed from the project, or whose share has
    ended, is refused like anybody else. What they may do with a comment they
    can still reach (edit it, delete it) is decided by the route after this.

    A comment in a deleted project gets the same 404, whoever asks: answering
    "Project not found" told a real id in a trashed project apart from an
    unknown one. A trashed asset is refused here because `can_access_asset`
    looks at the project and not the asset.

    So is a comment the asset's listing no longer shows (`_comment_is_listed`):
    one in a thread that begins on a deleted version, or under a deleted
    comment. Nobody can read those in the listing, so nobody resolves, reacts
    to, attaches to or edits them by id either, and their replies are not
    handed back in the response. Checked before access so that a refused
    request is not logged as an administrator's reach.

    Audited: this is the gate the request is let through on, so an
    administrator's reach into a project they are not in is logged here.
    """
    comment = _get_comment(db, comment_id)
    asset = db.query(Asset).filter(
        Asset.id == comment.asset_id, Asset.deleted_at.is_(None),
    ).first()
    if (
        asset is None
        or not asset_project_is_live(db, asset.id)
        or not _comment_is_listed(db, comment)
        or not can_access_asset_audited(db, asset, current_user)
    ):
        raise HTTPException(status_code=404, detail="Comment not found")
    return comment, asset


def _build_attachment_response(attachment: CommentAttachment) -> AttachmentResponse:
    # Pass download_filename so S3 returns Content-Disposition: attachment
    # and the browser downloads instead of rendering. Without it an
    # attacker who uploads an attachment with content_type=text/html gets
    # a URL the browser renders as HTML — a stored-XSS surface on the S3
    # origin.
    url = s3_service.generate_presigned_get_url(
        attachment.s3_key,
        expires_in=3600,
        download_filename=attachment.original_filename or "attachment",
    )
    return AttachmentResponse(
        id=attachment.id,
        file_name=attachment.original_filename,
        file_size=attachment.file_size_bytes,
        content_type=attachment.file_type,
        url=url,
    )


def _build_reaction_responses(
    reactions: list[CommentReaction],
    current_user_id: uuid.UUID | None,
) -> list[ReactionResponse]:
    counts: dict[str, int] = defaultdict(int)
    reacted: dict[str, bool] = defaultdict(bool)
    for r in reactions:
        counts[r.emoji] += 1
        if current_user_id and r.user_id == current_user_id:
            reacted[r.emoji] = True
    return [
        ReactionResponse(emoji=emoji, count=cnt, reacted=reacted[emoji])
        for emoji, cnt in counts.items()
    ]


def _build_comment_response(
    comment: Comment,
    db: Session,
    current_user_id: uuid.UUID | None = None,
    depth: int = COMMENT_TREE_MAX_DEPTH,
    *,
    exclude_internal: bool = False,
    include_guest_email: bool = False,
) -> CommentResponse:
    """One comment and the replies under it, built exactly as the listings build
    a thread: by `_build_comment_responses_batched`, so a reply is in this
    response only when the same caller's listing would show it.

    This used to walk the replies with a query of its own and no visibility
    rule, so a response built here could carry replies that the caller's
    listing leaves out. Two builders meant two rules; there is one now.

    `exclude_internal` and `include_guest_email` mean what they mean there: a
    caller reading through a share link gets neither internal replies nor guest
    emails, and nobody gets a guest's email unless the route says so.
    """
    return _build_comment_responses_batched(
        comment.asset_id,
        [comment],
        db,
        current_user_id=current_user_id,
        max_depth=depth,
        exclude_internal=exclude_internal,
        include_guest_email=include_guest_email,
    )[0]


def _get_annotations_map(comment_ids: list[uuid.UUID], db: Session) -> dict:
    """Batch-load annotations for a list of comment IDs."""
    if not comment_ids:
        return {}
    annotations = db.query(Annotation).filter(Annotation.comment_id.in_(comment_ids)).all()
    return {a.comment_id: a for a in annotations}


def _build_comment_responses_batched(
    asset_id: uuid.UUID,
    top_level: list[Comment],
    db: Session,
    current_user_id: uuid.UUID | None = None,
    max_depth: int = COMMENT_TREE_MAX_DEPTH,
    exclude_internal: bool = False,
    include_guest_email: bool = False,
) -> list[CommentResponse]:
    """Build the comment tree for `top_level` with a FIXED number of queries
    instead of one-per-comment. Field-for-field equivalent to calling
    _build_comment_response on each top-level comment, but ~6 queries total
    regardless of how many comments the asset has (avoids the N+1 that made the
    list endpoint slow — and it's re-fetched after every comment save).

    exclude_internal drops visibility="internal" comments (and their whole subtree, since a
    reply to a team-only comment is team-only too) — set for guest/public callers so an
    internal note never reaches a share link, no matter how deep in the thread it is.

    include_guest_email puts a share-link guest's email on `guest_author`. Off unless
    the route asks: a share link's own listing never does, because every guest on the
    link would read every other guest's address."""
    if not top_level:
        return []

    # One query for every non-deleted comment on the asset → parent→children map.
    all_comments_query = db.query(Comment).filter(
        Comment.asset_id == asset_id, Comment.deleted_at.is_(None),
    )
    if exclude_internal:
        all_comments_query = all_comments_query.filter(Comment.visibility != "internal")
    all_comments = all_comments_query.order_by(Comment.created_at).all()
    children_map: dict[uuid.UUID, list[Comment]] = defaultdict(list)
    for c in all_comments:
        if c.parent_id is not None:
            children_map[c.parent_id].append(c)

    # Walk the subtree we will actually render (top-level + descendants to
    # max_depth) to collect the ids whose related rows we must load.
    included: list[Comment] = []

    def _collect(comment: Comment, depth: int) -> None:
        included.append(comment)
        if depth > 0:
            for child in children_map.get(comment.id, []):
                _collect(child, depth - 1)

    for c in top_level:
        _collect(c, max_depth)
    ids = [c.id for c in included]

    # Batch-load related rows keyed by comment_id (one query each).
    annotations = {
        a.comment_id: a
        for a in db.query(Annotation).filter(Annotation.comment_id.in_(ids)).all()
    }
    attachments_map: dict[uuid.UUID, list[CommentAttachment]] = defaultdict(list)
    for a in db.query(CommentAttachment).filter(CommentAttachment.comment_id.in_(ids)).all():
        attachments_map[a.comment_id].append(a)
    reactions_map: dict[uuid.UUID, list[CommentReaction]] = defaultdict(list)
    for r in db.query(CommentReaction).filter(CommentReaction.comment_id.in_(ids)).all():
        reactions_map[r.comment_id].append(r)

    author_ids = {c.author_id for c in included if c.author_id}
    authors = (
        {u.id: u for u in db.query(User).filter(User.id.in_(author_ids)).all()}
        if author_ids else {}
    )
    guest_ids = {c.guest_author_id for c in included if c.guest_author_id}
    guests = (
        {g.id: g for g in db.query(GuestUser).filter(GuestUser.id.in_(guest_ids)).all()}
        if guest_ids else {}
    )

    def _build(comment: Comment, depth: int) -> CommentResponse:
        resp = CommentResponse.model_validate(comment)
        author = authors.get(comment.author_id) if comment.author_id else None
        resp.author = (
            AuthorInfo(
                id=author.id, name=author.name,
                avatar_url=author.avatar_url, avatar_color=author.avatar_color,
            )
            if author else None
        )
        guest = guests.get(comment.guest_author_id) if comment.guest_author_id else None
        resp.guest_author = (
            GuestAuthorInfo(
                id=guest.id, name=guest.name,
                email=guest.email if include_guest_email else None,
            )
            if guest else None
        )
        ann = annotations.get(comment.id)
        resp.annotation = AnnotationResponse.model_validate(ann) if ann else None
        resp.attachments = [
            _build_attachment_response(a) for a in attachments_map.get(comment.id, [])
        ]
        resp.reactions = _build_reaction_responses(
            reactions_map.get(comment.id, []), current_user_id
        )
        resp.replies = (
            [_build(child, depth - 1) for child in children_map.get(comment.id, [])]
            if depth > 0 else []
        )
        return resp

    return [_build(c, max_depth) for c in top_level]


def _parse_mentions(body: str) -> list[str]:
    """Extract @email mentions from comment body."""
    return re.findall(r"@([\w.+-]+@[\w.-]+\.\w+)", body)


def _notify_parent_author_about_reply(
    db: Session,
    parent: Optional[Comment],
    reply: Comment,
    asset: Asset,
    replier_id: Optional[uuid.UUID],
) -> None:
    """Notify a parent author only while they can still access the asset."""
    if not parent or not parent.author_id or parent.author_id == replier_id:
        return

    parent_author = db.query(User).filter(User.id == parent.author_id).first()
    if not parent_author or not can_access_asset(db, asset, parent_author):
        return

    db.add(Notification(
        user_id=parent.author_id,
        type=NotificationType.comment,
        asset_id=asset.id,
        comment_id=reply.id,
    ))


def _create_mentions(db: Session, comment: Comment, asset: Asset, body: str, author_name: str, mention_user_ids: list | None = None) -> None:
    """Create Mention + Notification records and send emails.
    Uses explicit mention_user_ids if provided, else falls back to parsing @email from body."""
    from ..services.auth_service import get_user_by_email
    from ..config import settings

    mentioned_users = []

    if mention_user_ids:
        # Use explicit user IDs from frontend
        for uid in set(mention_user_ids):
            user = db.query(User).filter(User.id == uid).first()
            if user and user.id != comment.author_id:
                mentioned_users.append(user)
    else:
        # Fallback: parse @email from body
        emails = _parse_mentions(body)
        for email in set(emails):
            user = get_user_by_email(db, email)
            if user and user.id != comment.author_id:
                mentioned_users.append(user)

    # A mention must only reach someone who can actually see the asset — otherwise any user
    # (or a guest via a share link) could @mention an arbitrary user id/email and have their
    # name, the asset name, and a comment preview emailed to someone with no access to either.
    mentioned_users = [u for u in mentioned_users if can_access_asset(db, asset, u)]

    for user in mentioned_users:
        mention = Mention(comment_id=comment.id, mentioned_user_id=user.id)
        db.add(mention)
        notif = Notification(
            user_id=user.id,
            type=NotificationType.mention,
            asset_id=asset.id,
            comment_id=comment.id,
        )
        db.add(notif)

        asset_link = f"{settings.frontend_url}/projects/{asset.project_id}/assets/{asset.id}"
        send_task_safe(send_mention_email,
            to_email=user.email,
            mentioner_name=author_name,
            asset_name=asset.name,
            comment_preview=body[:200],
            asset_link=asset_link,
        )


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/assets/{asset_id}/comments", response_model=list[CommentResponse])
def list_comments(
    asset_id: uuid.UUID,
    version_id: Optional[uuid.UUID] = None,
    visibility: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = _get_asset(db, asset_id)
    require_asset_access(db, asset, current_user)
    # Top-level comments only (parent_id is None)
    query = db.query(Comment).filter(
        Comment.asset_id == asset_id,
        Comment.parent_id.is_(None),
        Comment.deleted_at.is_(None),
        _on_a_live_version(asset_id),
    )
    if version_id:
        query = query.filter(Comment.version_id == version_id)
    if visibility and visibility in ("public", "internal"):
        query = query.filter(Comment.visibility == visibility)
    top_level = query.order_by(Comment.created_at).all()
    return _build_comment_responses_batched(
        asset_id, top_level, db, current_user_id=current_user.id, include_guest_email=True,
    )


@router.post("/assets/{asset_id}/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
def create_comment(
    asset_id: uuid.UUID,
    body: CommentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = _get_asset(db, asset_id)
    require_asset_access(db, asset, current_user)

    version = db.query(AssetVersion).filter(
        AssetVersion.id == body.version_id, AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
    ).first()
    if not version:
        raise HTTPException(status_code=400, detail="version_id does not belong to this asset")

    # A parent has to be a live comment on THIS asset. Without the check the
    # id was written straight through, and replies are read back by parent_id
    # alone with no asset filter, so a comment created here could be rendered
    # inside a thread on an asset the author cannot open. The weaker failure is
    # the same bug pointed at a deleted parent: a 201 for a reply no read path
    # will ever return. A parent on a version deleted on its own (#419), or in a
    # thread that begins on one, is such a parent too, and reads as unknown here
    # as it does in every comment listing.
    #
    # A reply takes its parent's version, as `reply_to_comment` and the share
    # route do, whatever `version_id` says (which still has to be a live version
    # of this asset). Taking `version_id` filed a reply on v1 under a parent on
    # v2: deleting v2 hid the thread, and the reply then still passed a check on
    # its own version, so it could be answered with mentions and notifications
    # that no listing ever shows.
    version_id = body.version_id
    if body.parent_id is not None:
        parent = db.query(Comment).filter(
            Comment.id == body.parent_id,
            Comment.asset_id == asset_id,
            Comment.deleted_at.is_(None),
            _on_a_live_version(asset_id),
        ).first()
        if not parent or not _comment_is_listed(db, parent):
            raise HTTPException(status_code=400, detail="parent_id does not belong to this asset")
        version_id = parent.version_id

    comment = Comment(
        asset_id=asset_id,
        version_id=version_id,
        parent_id=body.parent_id,
        author_id=current_user.id,
        timecode_start=body.timecode_start,
        timecode_end=body.timecode_end,
        body=body.body,
        visibility=body.visibility or "public",
    )
    db.add(comment)
    db.flush()

    if body.annotation:
        annotation = Annotation(
            comment_id=comment.id,
            drawing_data=body.annotation.drawing_data,
            frame_number=body.annotation.frame_number,
            carousel_position=body.annotation.carousel_position,
        )
        db.add(annotation)

    _create_mentions(db, comment, asset, body.body, current_user.name, body.mention_user_ids)

    # Notify asset creator about the comment (unless they're the commenter)
    if asset.created_by and asset.created_by != current_user.id:
        db.add(Notification(
            user_id=asset.created_by,
            type=NotificationType.comment,
            asset_id=asset_id,
            comment_id=comment.id,
        ))

    # Activity log
    activity = ActivityLog(user_id=current_user.id, asset_id=asset_id, action=ActivityAction.commented)
    db.add(activity)

    db.commit()
    db.refresh(comment)

    event_service.publish_sync(asset.project_id, "new_comment", {
        "asset_id": str(asset_id),
        "comment_id": str(comment.id),
        "author": current_user.name,
    })

    return _build_comment_response(
        comment, db, current_user_id=current_user.id, include_guest_email=True,
    )


@router.post("/assets/{asset_id}/comments/{comment_id}/replies", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
def reply_to_comment(
    asset_id: uuid.UUID,
    comment_id: uuid.UUID,
    body: CommentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = _get_asset(db, asset_id)
    require_asset_access(db, asset, current_user)
    # Not a comment on a version deleted on its own (#419), nor one in a thread
    # that begins on one: no listing would ever return the reply, while its
    # mentions and notifications still went out.
    parent = db.query(Comment).filter(
        Comment.id == comment_id, Comment.asset_id == asset_id, Comment.deleted_at.is_(None),
        _on_a_live_version(asset_id),
    ).first()
    if not parent or not _comment_is_listed(db, parent):
        raise HTTPException(status_code=404, detail="Parent comment not found")

    # These four were dropped on the floor before. The endpoint takes a full
    # CommentCreate, so a client sending a timecoded or annotated reply got a
    # 201 back with all of it silently missing, and the annotation is the part
    # a reviewer cannot reproduce by retyping. `version_id` is still forced to
    # the parent's, since a reply belongs to the same version as what it
    # answers.
    reply = Comment(
        asset_id=asset_id,
        version_id=parent.version_id,
        parent_id=comment_id,
        author_id=current_user.id,
        body=body.body,
        timecode_start=body.timecode_start,
        timecode_end=body.timecode_end,
        visibility=body.visibility or "public",
    )
    db.add(reply)
    db.flush()

    # Same as create_comment: an annotation is a row of its own keyed on the
    # comment, so it has to be written after the flush that gives the reply an
    # id. Dropping it here meant a drawing made on a reply was gone the moment
    # it was sent, with a 201 to say it had worked.
    if body.annotation:
        db.add(Annotation(
            comment_id=reply.id,
            drawing_data=body.annotation.drawing_data,
            frame_number=body.annotation.frame_number,
            carousel_position=body.annotation.carousel_position,
        ))

    _create_mentions(db, reply, asset, body.body, current_user.name, body.mention_user_ids)

    _notify_parent_author_about_reply(db, parent, reply, asset, current_user.id)

    db.commit()
    db.refresh(reply)

    event_service.publish_sync(asset.project_id, "new_comment", {
        "asset_id": str(asset_id),
        "comment_id": str(reply.id),
        "author": current_user.name,
    })

    return _build_comment_response(
        reply, db, current_user_id=current_user.id, include_guest_email=True,
    )


def _require_comment_moderator(db: Session, asset, current_user: User, refusal: str) -> None:
    """Someone else's comment is the project owner's to edit or delete.

    Through the central gate rather than a membership query of its own. That
    gate is where the instance-admin rule and its audit row live, and a second
    copy of the rule in this router is how one route ends up answering
    differently from the next: before this, an administrator could put a whole
    project in the trash but not touch one comment inside it.

    Nothing changes for anyone below superadmin, the refusal message included:
    `require_project_role` at the owner tier matches exactly the membership this
    route used to query for, and its own wording would leak which project a
    comment belongs to.
    """
    try:
        require_project_role(db, asset.project_id, current_user, ProjectRole.owner)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_403_FORBIDDEN:
            raise
        raise HTTPException(status_code=403, detail=refusal) from exc


@router.patch("/comments/{comment_id}", response_model=CommentResponse)
def update_comment(
    comment_id: uuid.UUID,
    body: CommentUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)
    # Allow comment owner or project owner to edit
    if comment.author_id != current_user.id:
        _require_comment_moderator(db, asset, current_user, "Can only edit your own comments")
    comment.body = body.body
    comment.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(comment)
    return _build_comment_response(
        comment, db, current_user_id=current_user.id, include_guest_email=True,
    )


@router.delete("/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_comment(
    comment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)
    # Allow comment owner or project owner to delete
    if comment.author_id != current_user.id:
        _require_comment_moderator(db, asset, current_user, "Can only delete your own comments")
    comment.deleted_at = datetime.now(timezone.utc)
    db.commit()


@router.post("/comments/{comment_id}/resolve", response_model=CommentResponse)
def resolve_comment(
    comment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)
    comment.resolved = not comment.resolved
    db.commit()
    db.refresh(comment)

    # This endpoint toggles, so send the resulting state rather than implying
    # "resolved" — a client that assumed that would get it backwards on unresolve.
    event_service.publish_sync(asset.project_id, "comment_resolved", {
        "comment_id": str(comment.id),
        "resolved": comment.resolved,
    })

    return _build_comment_response(
        comment, db, current_user_id=current_user.id, include_guest_email=True,
    )


# ── Attachments ────────────────────────────────────────────────────────────────

@router.post(
    "/comments/{comment_id}/attachments",
    response_model=AttachmentUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_attachment(
    comment_id: uuid.UUID,
    body: AttachmentUploadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)

    # Sanitize the filename so it cannot break the S3 key or the presigned
    # URL. S3 flattens path separators, so this isn't traversal — but
    # control characters, '?', '#', and whitespace break keys and presigned
    # signatures. Keep the original filename on the attachment record for
    # the Content-Disposition download name.
    import re as _re
    safe_name = _re.sub(r"[^A-Za-z0-9._-]+", "_", body.file_name or "attachment").strip("._") or "attachment"

    # Generate S3 key
    key = f"comment-attachments/{comment_id}/{uuid.uuid4()}/{safe_name}"

    # Generate presigned PUT URL via the public-endpoint helper so browser
    # uploads reach S3/MinIO. Calling get_s3_client() directly used the
    # internal S3_ENDPOINT (http://localhost:9000 in MinIO deployments),
    # unreachable from the browser and leaking the internal endpoint to
    # every API caller.
    upload_url = s3_service.generate_presigned_put_url(
        key, content_type=body.content_type, expires_in=3600
    )

    # Save attachment record
    attachment = CommentAttachment(
        comment_id=comment_id,
        file_type=body.content_type,
        s3_key=key,
        original_filename=body.file_name,
        file_size_bytes=body.file_size,
    )
    db.add(attachment)
    db.commit()
    db.refresh(attachment)

    return AttachmentUploadResponse(
        upload_url=upload_url,
        attachment_id=attachment.id,
        key=key,
    )


@router.delete(
    "/comments/{comment_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_attachment(
    comment_id: uuid.UUID,
    attachment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)

    attachment = db.query(CommentAttachment).filter(
        CommentAttachment.id == attachment_id,
        CommentAttachment.comment_id == comment_id,
    ).first()
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")

    # Must be comment author OR project owner/editor
    is_comment_author = comment.author_id == current_user.id
    if not is_comment_author:
        # The central gate, for the same reason as _require_comment_moderator:
        # editor was what this route always asked for, and an instance admin now
        # passes it here too instead of being the one thing in the project they
        # cannot clean up.
        try:
            require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_403_FORBIDDEN:
                raise
            raise HTTPException(
                status_code=403, detail="Not authorized to delete this attachment",
            ) from exc

    # Delete from S3
    try:
        s3_service.delete_object(attachment.s3_key)
    except Exception:
        pass  # Best-effort S3 deletion

    db.delete(attachment)
    db.commit()


# ── Reactions ──────────────────────────────────────────────────────────────────

@router.post("/comments/{comment_id}/react", status_code=status.HTTP_204_NO_CONTENT)
def toggle_reaction(
    comment_id: uuid.UUID,
    body: ReactionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)

    existing = db.query(CommentReaction).filter(
        CommentReaction.comment_id == comment_id,
        CommentReaction.user_id == current_user.id,
        CommentReaction.emoji == body.emoji,
    ).first()

    if existing:
        db.delete(existing)
    else:
        reaction = CommentReaction(
            comment_id=comment_id,
            user_id=current_user.id,
            emoji=body.emoji,
        )
        db.add(reaction)

    db.commit()


@router.get("/comments/{comment_id}/reactions", response_model=list[ReactionResponse])
def list_reactions(
    comment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    comment, asset = _get_reachable_comment(db, comment_id, current_user)

    reactions_raw = db.query(CommentReaction).filter(
        CommentReaction.comment_id == comment_id,
    ).all()
    return _build_reaction_responses(reactions_raw, current_user.id)


def _no_markers_reason(rows: list, include_resolved: bool) -> str:
    """Why a marker export has nothing to place on a timeline.

    Three different situations produce the same empty file and need different
    answers from whoever is looking at it -- most of all the middle one, where
    the comments are right there on screen and only the timecode is missing.
    """
    tops = [r for r in rows if r.parent_id is None]
    if not tops:
        return "This version has no comments to export."
    if not any(r.timecode_start is not None for r in tops):
        return (
            "None of this version's comments are attached to a timecode, so there is "
            "nothing to place on a timeline. A comment carries a timecode when it is "
            "written with the clock attached in the review screen; a time typed into "
            "the text is not one. Export as CSV to get the comment text instead."
        )
    if not include_resolved:
        return (
            "Every timecoded comment in this version is resolved, and this export "
            "excludes resolved comments."
        )
    return "This version has no timecoded comments to export."


@router.get("/assets/{asset_id}/comments/export")
def export_comments(
    asset_id: uuid.UUID,
    format: str = Query(...),
    version_id: Optional[uuid.UUID] = Query(default=None),
    fps: Optional[float] = Query(default=None, gt=0),
    start_tc: Optional[str] = Query(default=None),
    include_resolved: bool = Query(default=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Export a version's comments as NLE timeline markers (#84):
    Resolve marker EDL, FCPXML (Final Cut), FCP7 XML (Premiere), or CSV."""
    if format not in EXPORT_FORMATS:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported format '{format}'. Use one of: {', '.join(EXPORT_FORMATS)}",
        )

    asset = _get_asset(db, asset_id)
    require_asset_access(db, asset, current_user)

    if version_id is not None:
        version = db.query(AssetVersion).filter(
            AssetVersion.id == version_id,
            AssetVersion.asset_id == asset.id,
            AssetVersion.deleted_at.is_(None),
        ).first()
    else:
        version = db.query(AssetVersion).filter(
            AssetVersion.asset_id == asset.id,
            AssetVersion.processing_status == ProcessingStatus.ready,
            AssetVersion.deleted_at.is_(None),
        ).order_by(AssetVersion.version_number.desc()).first()
    if not version:
        raise HTTPException(status_code=404, detail="Version not found")

    spec = None
    if format == "csv":
        media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
        stored_fps = media_file.fps if media_file else None
        if fps or stored_fps:
            spec = comment_export.snap_fps(fps or stored_fps)  # None is fine for CSV
    else:
        if asset.asset_type != AssetType.video:
            raise HTTPException(
                status_code=422,
                detail="EDL/FCPXML/Premiere XML export is only available for video assets; use format=csv",
            )
        media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
        effective_fps = fps or (media_file.fps if media_file else None)
        if not effective_fps:
            raise HTTPException(status_code=422, detail={
                "code": "fps_required",
                "message": "Frame rate unknown for this version; pass ?fps= "
                           "(e.g. 23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60)",
            })
        spec = comment_export.snap_fps(effective_fps)
        if spec is None:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported frame rate {effective_fps}; supported: "
                       + ", ".join(str(round(s.fps, 3)) for s in comment_export.FPS_TABLE),
            )
        if format == "edl":
            probed_start_tc = None
            if start_tc is None:
                probe_source = None
                if media_file is not None:
                    raw_key = media_file.s3_key_raw
                    linked_path = media_file.linked_path
                    if (isinstance(raw_key, str) and raw_key) or (
                        isinstance(linked_path, str) and linked_path
                    ):
                        probe_source = SimpleNamespace(
                            id=media_file.id, s3_key_raw=raw_key, linked_path=linked_path,
                        )
                        # Release the read transaction before the network request.
                        db.commit()
                probed_start_tc = _probe_source_timecode(probe_source, spec)
                start_tc = probed_start_tc or _DEFAULT_EDL_START_TC
            if not _START_TC_RE.fullmatch(start_tc):
                raise HTTPException(
                    status_code=422, detail="start_tc must be HH:MM:SS:FF"
                )
            hh, mm, ss, ff = (int(p) for p in re.split(r"[:;]", start_tc))
            if not (hh <= 23 and mm < 60 and ss < 60 and ff < spec.timebase):
                raise HTTPException(
                    status_code=422, detail="start_tc out of range for the frame rate"
                )
            edl_spec = spec
            if probed_start_tc is not None:
                edl_spec = replace(
                    spec,
                    drop_frame=spec.drop_frame and probed_start_tc[-3] == ";",
                )

    # A version's comments are the threads that begin on it, picked as the
    # listing picks them: by the root's version, with every reply below it by
    # `parent_id`, whatever version the reply carries (rows from before replies
    # took their parent's version can differ). One recursive query down from the
    # roots, through live comments on this asset only: a deleted comment takes
    # its subtree with it, and a row filed under another asset (written before
    # guest comments validated version_id and parent_id) is not this version's.
    # UNION, so a cycle in bad data ends.
    threads = (
        select(Comment.id)
        .where(
            Comment.asset_id == asset.id,
            Comment.version_id == version.id,
            Comment.parent_id.is_(None),
            Comment.deleted_at.is_(None),
        )
        .cte("export_threads", recursive=True)
    )
    threads = threads.union(
        select(Comment.id).where(
            Comment.parent_id == threads.c.id,
            Comment.asset_id == asset.id,
            Comment.deleted_at.is_(None),
        )
    )
    comments = db.query(Comment).filter(
        Comment.id.in_(select(threads.c.id)),
    ).order_by(Comment.created_at.asc()).all()

    user_ids = {c.author_id for c in comments if c.author_id}
    guest_ids = {c.guest_author_id for c in comments if c.guest_author_id}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(user_ids)).all()} if user_ids else {}
    guests = {g.id: g for g in db.query(GuestUser).filter(GuestUser.id.in_(guest_ids)).all()} if guest_ids else {}

    rows = []
    for c in comments:
        author = users.get(c.author_id) or guests.get(c.guest_author_id)
        rows.append(comment_export.CommentRow(
            id=str(c.id),
            parent_id=str(c.parent_id) if c.parent_id else None,
            author_name=(author.name or author.email) if author else "Unknown",
            author_email=author.email if author else "",
            body=c.body,
            timecode_start=c.timecode_start,
            timecode_end=c.timecode_end,
            resolved=bool(c.resolved),
            created_at=c.created_at,
            version_number=version.version_number,
        ))

    duration_frames = 0
    if spec is not None and media_file is not None and media_file.duration_seconds:
        duration_frames = comment_export.seconds_to_frames(media_file.duration_seconds, spec)

    if format == "csv":
        if not include_resolved:
            rows = [r for r in rows if not r.resolved]
        content = "\ufeff" + comment_export.to_csv(rows, spec)  # BOM for Excel
    else:
        markers = comment_export.build_markers(rows, spec, include_resolved)
        if not markers:
            # An empty marker file is the worst answer available here. The
            # download succeeds, the file opens, and the NLE reports nothing to
            # import -- so the failure surfaces three applications away from its
            # cause, and looks like a broken export rather than an empty one.
            raise HTTPException(status_code=422, detail={
                "code": "no_timecoded_comments",
                "message": _no_markers_reason(rows, include_resolved),
            })
        if format == "edl":
            if len(markers) > comment_export.EDL_MAX_EVENTS:
                log.warning(
                    "EDL export for asset %s truncated: %d markers exceed EDL_MAX_EVENTS=%d, "
                    "%d dropped",
                    asset_id, len(markers), comment_export.EDL_MAX_EVENTS,
                    len(markers) - comment_export.EDL_MAX_EVENTS,
                )
            content = comment_export.to_edl(
                markers, edl_spec, comment_export.tc_to_frames(start_tc, edl_spec), asset.name)
        elif format == "fcpxml":
            branding = db.query(InstanceBranding).first()
            org_name = (branding.org_name if branding else None) or DEFAULT_ORG_NAME
            content = comment_export.to_fcpxml(markers, spec, asset.name, duration_frames, org_name=org_name)
        else:
            content = comment_export.to_premiere_xml(markers, spec, asset.name, duration_frames)

    media_type, ext = EXPORT_FORMATS[format]
    safe_name = re.sub(r"[^\w\-. ]", "_", asset.name, flags=re.ASCII).strip() or "asset"
    filename = f"{safe_name}_v{version.version_number}_comments.{ext}"
    utf8_name = quote(f"{asset.name}_v{version.version_number}_comments.{ext}", safe="")
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}"; filename*=UTF-8\'\'{utf8_name}'
            )
        },
    )


# ── Guest comments (via share link) ───────────────────────────────────────────

@router.get("/share/{token}/comments")
def list_share_comments(
    token: str,
    asset_id: Optional[uuid.UUID] = None,
    version_id: Optional[uuid.UUID] = None,
    latest_only: bool = False,
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — list comments for a shared asset. Enforces the share link's password
    (if any) via share_session, same as the other public share endpoints.
    For folder/project shares, pass asset_id as query param to get comments for a specific asset —
    it's validated against the link's scope, so it can't be used to read another asset's comments.
    Pass version_id to scope comments to a single version (matches the authenticated review view).
    Pass latest_only=true to scope to the latest ready version — used by the folder/grid preview,
    which has no version picker."""
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    # Determine the asset_id to list comments for
    target_asset_id = link.asset_id or asset_id
    if not target_asset_id:
        return []
    asset = _get_asset(db, target_asset_id)
    validate_asset_in_share(db, link, asset)
    asset_id = asset.id

    # The folder/grid preview has no version switcher, so it scopes to the latest ready version.
    if latest_only and not version_id:
        from ..models.asset import AssetVersion, ProcessingStatus
        latest = db.query(AssetVersion).filter(
            AssetVersion.asset_id == asset_id,
            AssetVersion.deleted_at.is_(None),
            AssetVersion.processing_status == ProcessingStatus.ready,
        ).order_by(AssetVersion.version_number.desc()).first()
        version_id = latest.id if latest else version_id

    # Get top-level comments — reuse same format as authenticated endpoint. Internal-visibility
    # comments are team-only and must never reach a public share link.
    query = db.query(Comment).filter(
        Comment.asset_id == asset_id,
        Comment.parent_id.is_(None),
        Comment.deleted_at.is_(None),
        Comment.visibility != "internal",
        _on_a_live_version(asset_id),
    )
    if version_id:
        query = query.filter(Comment.version_id == version_id)
    # A link with "Show all versions" off shows one version, the latest ready one,
    # and its media routes serve nothing older, so its comments are that version's
    # alone. Asking for another version gets nothing rather than that version's
    # thread. Left alone when the flag is on, so a link that shows every version
    # lists every version's comments as it always has.
    if not link.show_versions:
        query = query.filter(
            Comment.version_id.in_([v.id for v in shown_versions(db, link, asset)])
        )
    top_level = query.order_by(Comment.created_at).all()

    # Batched build (fixed query count) — guests have no user, so no current_user_id.
    # No guest emails: everyone holding the link reads this listing.
    return _build_comment_responses_batched(asset_id, top_level, db, exclude_internal=True)


def _refuse_stale_comment_sign_in(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_bearer_scheme),
    current_user: Optional[User] = Depends(get_optional_user),
) -> None:
    # Same rule as share verdicts: a bearer that no longer resolves is refused,
    # never quietly downgraded to the guest fields.
    _refuse_stale_sign_in(credentials, current_user)


@router.post(
    "/share/{token}/comment",
    response_model=CommentResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_refuse_stale_comment_sign_in)],
)
def guest_comment(
    token: str,
    body: GuestCommentCreate,
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    # Check share link permission allows commenting
    if link.permission == SharePermission.view:
        raise HTTPException(status_code=403, detail="This share link does not allow commenting")

    # Resolve asset_id: from the link when it's scoped to one asset; otherwise from the request
    # body (folder/project shares only), validated against the link's actual scope below — the
    # link's own asset_id always wins so a single-asset link can't be redirected to another asset.
    target_asset_id = link.asset_id or body.asset_id
    if not target_asset_id:
        raise HTTPException(status_code=400, detail="asset_id is required for folder/project shares")
    asset = _get_asset(db, target_asset_id)
    validate_asset_in_share(db, link, asset)

    # A reply must answer a comment a guest on this link can actually see: a live,
    # non-internal comment on the asset the link resolved to (`asset.id`, never
    # `body.asset_id`). `parent_id` used to be written straight through, so an
    # unknown id hit the foreign key and answered 500, and a parent on another
    # asset or behind `internal` was accepted. Mirrors `create_comment` and
    # `reply_to_comment`, including the version: a reply belongs to the same
    # version as what it answers, so a parent on a version deleted on its own
    # (#419), or in a thread that begins on one, is not one a guest can see.
    parent = None
    if body.parent_id:
        parent = db.query(Comment).filter(
            Comment.id == body.parent_id,
            Comment.asset_id == asset.id,
            Comment.deleted_at.is_(None),
            Comment.visibility != "internal",
            _on_a_live_version(asset.id),
        ).first()
        if not parent or not _comment_is_listed(db, parent):
            raise HTTPException(status_code=400, detail="Parent comment not found on this asset")

    version_id = body.version_id
    # A supplied version has to belong to the asset the link resolved, not merely
    # exist. Without the check the id was written straight through, and the export
    # starts a version's threads from the comments filed under its id, so a
    # comment filed here could surface in another asset's export.
    if version_id:
        owned = db.query(AssetVersion).filter(
            AssetVersion.id == version_id, AssetVersion.asset_id == asset.id,
            AssetVersion.deleted_at.is_(None),
        ).first()
        if not owned:
            raise HTTPException(status_code=400, detail="version_id does not belong to this asset")

    # Resolve version_id: the parent's for a reply, else provided, else the latest ready version
    if parent:
        version_id = parent.version_id
    elif not version_id:
        latest = db.query(AssetVersion).filter(
            AssetVersion.asset_id == asset.id,
            AssetVersion.deleted_at.is_(None),
            AssetVersion.processing_status == ProcessingStatus.ready,
        ).order_by(AssetVersion.version_number.desc()).first()
        if latest:
            version_id = latest.id
        else:
            raise HTTPException(status_code=400, detail="No ready version found for this asset")

    # An internal comment is team-only and the share listing never returns one,
    # so only a caller with real access to the asset may file it here. The field
    # used to be dropped, which stored a signed-in member's internal note as
    # public and showed it to every link holder. Refuse rather than downgrade.
    #
    # Audited, because this is a gate that answers an administrator who is not a
    # member: a signed-in non-member admin holding a comment link may file an
    # internal comment on a private project, which an ordinary signed-in
    # non-member is refused. The same comment through
    # `POST /assets/{id}/comments` leaves a row, so this one has to as well.
    if body.visibility == CommentVisibility.internal and not (
        current_user is not None and can_access_asset_audited(db, asset, current_user)
    ):
        raise HTTPException(status_code=403, detail="Internal comments require access to the asset")

    # Determine author: logged-in user or guest
    author_id = None
    guest_author_id = None
    guest = None
    if current_user:
        author_id = current_user.id
    else:
        guest = resolve_guest(db, body.guest_email, body.guest_name)
        if guest is None:
            raise HTTPException(status_code=400, detail="guest_email and guest_name required for anonymous comments")
        guest_author_id = guest.id

    comment = Comment(
        asset_id=asset.id,
        version_id=version_id,
        parent_id=parent.id if parent else None,
        author_id=author_id,
        guest_author_id=guest_author_id,
        timecode_start=body.timecode_start,
        timecode_end=body.timecode_end,
        body=body.body,
        visibility=body.visibility.value,
    )
    db.add(comment)
    db.flush()

    # Parse mentions (guest can mention registered users)
    emails = _parse_mentions(body.body)
    for email in set(emails):
        from ..services.auth_service import get_user_by_email
        user = get_user_by_email(db, email)
        # Same rule as _create_mentions: only someone who can see the asset is told about it.
        if user and can_access_asset(db, asset, user):
            mention = Mention(comment_id=comment.id, mentioned_user_id=user.id)
            db.add(mention)
            notif = Notification(
                user_id=user.id,
                type=NotificationType.mention,
                asset_id=asset.id,
                comment_id=comment.id,
            )
            db.add(notif)

    _notify_parent_author_about_reply(db, parent, comment, asset, author_id)

    if body.annotation:
        annotation = Annotation(
            comment_id=comment.id,
            drawing_data=body.annotation.drawing_data,
            frame_number=body.annotation.frame_number,
            carousel_position=body.annotation.carousel_position,
        )
        db.add(annotation)

    db.commit()
    db.refresh(comment)

    # Log share link activity
    actor_email = current_user.email if current_user else guest.email
    actor_name = current_user.name if current_user else body.guest_name
    activity = ShareLinkActivity(
        share_link_id=link.id,
        action=ShareActivityAction.commented,
        actor_email=actor_email,
        actor_name=actor_name,
        asset_id=asset.id,
        asset_name=asset.name,
    )
    db.add(activity)
    db.commit()

    # Guests comment through a share link, but the live update belongs to the
    # project team watching the asset, so it goes on the same project channel.
    event_service.publish_sync(asset.project_id, "new_comment", {
        "asset_id": str(asset.id),
        "comment_id": str(comment.id),
        "author": actor_name or "Guest",
    })

    # Built as the share listing builds it: what this caller reads through the link.
    return _build_comment_response(comment, db, exclude_internal=True)
