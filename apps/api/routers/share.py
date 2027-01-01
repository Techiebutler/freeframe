import logging
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
import bcrypt

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
import sqlalchemy
from sqlalchemy import func as sa_func, case
from sqlalchemy.orm import Session

from ..database import get_db
from ..middleware.auth import get_current_user, get_optional_user
from ..middleware.rate_limit import rate_limit
from ..models.user import User
from ..models.asset import Asset
from ..models.folder import Folder
from ..models.share import AssetShare, ShareLink, ShareLinkItem, SharePermission, ShareLinkActivity, ShareActivityAction
from ..models.activity import ActivityLog, ActivityAction
from ..models.branding import ProjectBranding
from ..models.asset import AssetVersion, AssetType, MediaFile, ProcessingStatus
from ..models.comment import Comment, COMMENT_TREE_MAX_DEPTH
from ..schemas.share import (
    DirectShareCreate,
    DirectShareResponse,
    FolderShareAssetItem,
    FolderShareAssetsResponse,
    FolderShareSubfolder,
    ShareAssetVersionItem,
    ShareBranding,
    MultiShareCreate,
    ShareLinkActivityResponse,
    ShareLinkCreate,
    ShareLinkListItem,
    ShareLinkResponse,
    ShareLinkUpdate,
    ShareLinkValidateResponse,
    ShareVerifyRequest,
)
from ..services.permissions import (
    require_project_role, validate_share_link, validate_share_link_with_session,
    creator_skips_link_password,
    validate_asset_in_share, enforce_share_link_visibility, _is_descendant_of, folder_chain_is_live,
)
from ..services.auth_service import bcrypt_password_bytes
from ..services.redis_service import create_share_session, delete_share_sessions
from ..services.search import escape_like
from ..services.versions import current_version
from ..services.owned_keys import is_project_logo_key, sign_if_owned
from ..services.avatar_keys import sign_avatar
from ..services.s3_service import generate_presigned_get_url, build_download_filename
from ..schemas.asset import DownloadOption
from ..schemas.upload import NON_MEDIA_CONTENT_TYPE
from ..services.downloads import (
    describe_choices, download_choices, download_filename, may_download_original,
    original_allowed_for_download, pick_or_refuse, version_in_name,
)
from ..services.crypto_service import encrypt_password, decrypt_password
from .hls_proxy import create_hls_token
from ..models.project import Project, ProjectRole
from ..models.instance_settings import InstanceSettings
from ..tasks.email_tasks import send_share_email
from ..tasks.celery_app import send_task_safe
from ..config import settings
from ..utils.short_code import generate_short_code

router = APIRouter(tags=["sharing"])
logger = logging.getLogger(__name__)

MAX_SHORT_CODE_RETRIES = 3


def _frontend_base() -> str:
    """FRONTEND_URL without a trailing slash, so joining paths never doubles it."""
    return settings.frontend_url.rstrip("/")


def _generate_unique_short_code(db: Session) -> str:
    for _ in range(MAX_SHORT_CODE_RETRIES):
        code = generate_short_code()
        if not db.query(ShareLink).filter(ShareLink.short_code == code).first():
            return code
    raise RuntimeError(f"Failed to generate unique short code after {MAX_SHORT_CODE_RETRIES} attempts")


def _short_share_url(link: ShareLink) -> str:
    """Preferred public URL for a share link: the short code when available.

    Short codes live under the frontend's `/s/` prefix — the web app serves
    `{FRONTEND_URL}/s/{code}` and looks the code up via `/resolve/{short_code}`
    — so sub-path deployments get `https://host/freeframe/s/AbC12345` and need
    no proxy rule of their own. Falls back to the full token URL otherwise.
    """
    frontend = _frontend_base()
    if link.short_code:
        return f"{frontend}/s/{link.short_code}"
    return f"{frontend}/share/{link.token}"


def _link_by_token(db: Session, token: str) -> Optional[ShareLink]:
    return db.query(ShareLink).filter(
        ShareLink.token == token,
        ShareLink.deleted_at.is_(None),
    ).first()


def _get_asset(db: Session, asset_id: uuid.UUID) -> Asset:
    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
    return asset


def _get_folder(db: Session, folder_id: uuid.UUID) -> Folder:
    folder = db.query(Folder).filter(Folder.id == folder_id, Folder.deleted_at.is_(None)).first()
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    return folder


def _get_project_id_from_link(db: Session, link: ShareLink) -> uuid.UUID:
    if link.project_id:
        return link.project_id
    if link.asset_id:
        asset = _get_asset(db, link.asset_id)
        return asset.project_id
    elif link.folder_id:
        folder = db.query(Folder).filter(Folder.id == link.folder_id, Folder.deleted_at.is_(None)).first()
        if not folder:
            raise HTTPException(status_code=404, detail="Shared folder not found")
        return folder.project_id
    raise HTTPException(status_code=400, detail="Invalid share link")


def _log_share_activity(
    db: Session,
    share_link_id: uuid.UUID,
    action: ShareActivityAction,
    actor_email: str,
    actor_name: Optional[str] = None,
    asset_id: Optional[uuid.UUID] = None,
    asset_name: Optional[str] = None,
    rendition: Optional[str] = None,
    dedup_seconds: int = 30,
):
    """Log share activity, skipping duplicates within dedup_seconds window."""
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=dedup_seconds)
        existing = db.query(ShareLinkActivity).filter(
            ShareLinkActivity.share_link_id == share_link_id,
            ShareLinkActivity.action == action,
            ShareLinkActivity.actor_email == actor_email,
            ShareLinkActivity.asset_id == asset_id,
            # The original and then the transcode are two downloads, not one.
            ShareLinkActivity.rendition.is_(None) if rendition is None else ShareLinkActivity.rendition == rendition,
            ShareLinkActivity.created_at >= cutoff,
        ).first()
        if existing:
            return
        activity = ShareLinkActivity(
            share_link_id=share_link_id,
            action=action,
            actor_email=actor_email,
            actor_name=actor_name,
            asset_id=asset_id,
            asset_name=asset_name,
            rendition=rendition,
        )
        db.add(activity)
        db.commit()
    except Exception:
        db.rollback()


def _current_ready_version(db: Session, asset_id: uuid.UUID) -> Optional[AssetVersion]:
    """The ready version a link shows by default: the one set as current, else the newest."""
    return current_version(db, asset_id, AssetVersion.processing_status == ProcessingStatus.ready)


def _get_latest_media_file(db: Session, asset_id: uuid.UUID) -> Optional[MediaFile]:
    """Get the first media file from the current ready version of an asset."""
    version = _current_ready_version(db, asset_id)
    if not version:
        return None
    return db.query(MediaFile).filter(MediaFile.version_id == version.id).first()


def _file_extension(asset, media_file: Optional[MediaFile]) -> Optional[str]:
    """The extension a file that is not media was uploaded with, lower case
    and without the dot, for its icon. None for media, and for a file with no
    extension. A guest gets this much of the name and no more."""
    if media_file is None or asset.asset_type != AssetType.file:
        return None
    name = media_file.original_filename
    if not isinstance(name, str):
        return None
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    return ext[:16] or None


def _latest_version_comment_count(db: Session, asset_id: uuid.UUID) -> int:
    """Count public comments rendered in the asset's share-grid preview."""
    version = _current_ready_version(db, asset_id)
    if not version:
        return 0

    # Match list_share_comments: a visible parent is required to reach a reply,
    # and the response builder stops at COMMENT_TREE_MAX_DEPTH.
    comment_tree = sqlalchemy.select(
        Comment.id.label("id"),
        Comment.parent_id.label("parent_id"),
        sqlalchemy.literal(0).label("depth"),
    ).where(
        Comment.asset_id == asset_id,
        Comment.version_id == version.id,
        Comment.parent_id.is_(None),
        Comment.deleted_at.is_(None),
        Comment.visibility != "internal",
    ).cte(name="visible_share_comments", recursive=True)
    visible_replies = sqlalchemy.select(
        Comment.id.label("id"),
        Comment.parent_id.label("parent_id"),
        (comment_tree.c.depth + 1).label("depth"),
    ).join(
        comment_tree,
        Comment.parent_id == comment_tree.c.id,
    ).where(
        Comment.asset_id == asset_id,
        Comment.version_id == version.id,
        Comment.deleted_at.is_(None),
        Comment.visibility != "internal",
        comment_tree.c.depth < COMMENT_TREE_MAX_DEPTH,
    )
    comment_tree = comment_tree.union_all(visible_replies)
    return db.query(sa_func.count(comment_tree.c.id)).select_from(comment_tree).scalar() or 0

def _ready_version_count(db: Session, asset_id: uuid.UUID) -> int:
    """Number of ready versions available for an asset (shown on the share preview card)."""
    return db.query(sa_func.count(AssetVersion.id)).filter(
        AssetVersion.asset_id == asset_id,
        AssetVersion.deleted_at.is_(None),
        AssetVersion.processing_status == ProcessingStatus.ready,
    ).scalar() or 0


# ── Share links ───────────────────────────────────────────────────────────────

@router.post("/assets/{asset_id}/share", response_model=ShareLinkResponse, status_code=status.HTTP_201_CREATED)
def create_share_link(
    asset_id: uuid.UUID,
    body: ShareLinkCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = _get_asset(db, asset_id)
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    token = secrets.token_urlsafe(32)
    if body.password:
        pwd_bytes = bcrypt_password_bytes(body.password)
        salt = bcrypt.gensalt()
        password_hash = bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')
        password_encrypted = encrypt_password(body.password)
    else:
        password_hash = None
        password_encrypted = None

    link = ShareLink(
        asset_id=asset_id,
        token=token,
        created_by=current_user.id,
        title=body.title if body.title else asset.name,
        description=body.description,
        expires_at=body.expires_at,
        password_hash=password_hash,
        password_encrypted=password_encrypted,
        permission=body.permission,
        visibility=body.visibility,
        allow_download=body.allow_download,
        show_versions=body.show_versions,
        show_watermark=body.show_watermark,
        appearance=body.appearance.model_dump(),
        short_code=_generate_unique_short_code(db),
    )
    db.add(link)
    db.add(ActivityLog(user_id=current_user.id, asset_id=asset_id, action=ActivityAction.shared))
    db.commit()
    db.refresh(link)
    return _share_link_response(link)


@router.get("/assets/{asset_id}/shares", response_model=list[ShareLinkResponse])
def list_share_links(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    asset = _get_asset(db, asset_id)
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)
    links = db.query(ShareLink).filter(
        ShareLink.asset_id == asset_id,
        ShareLink.deleted_at.is_(None),
    ).all()
    return [_share_link_response(link) for link in links]


def _share_branding(db: Session, project_id: uuid.UUID) -> Optional[ShareBranding]:
    """The project branding a share page shows, the same for every link type.

    The logo is a link the browser can load, never a storage key: the project's
    cover when the owner chose it and there is one, otherwise the project's own
    uploaded logo, otherwise null so the page falls back to the instance logo.
    """
    project = db.query(Project).filter(Project.id == project_id, Project.deleted_at.is_(None)).first()
    if project is None:
        return None
    branding = db.query(ProjectBranding).filter(ProjectBranding.project_id == project_id).first()
    if branding is None:
        return ShareBranding()

    logo_url = None
    if branding.use_cover_as_logo and project.poster_s3_key:
        try:
            logo_url = generate_presigned_get_url(project.poster_s3_key)
        except Exception:
            logo_url = None
    if logo_url is None:
        # Only this project's own uploaded logo, the rule GET /projects/{id}/branding applies.
        logo_url = sign_if_owned(is_project_logo_key(project_id, branding.logo_s3_key), branding.logo_s3_key)
    return ShareBranding(
        logo_url=logo_url,
        primary_color=branding.primary_color,
        custom_footer=branding.custom_footer,
    )


def _build_share_validate_response(
    db: Session,
    link: ShareLink,
    current_user: Optional[User],
    session_id: Optional[str] = None,
    log_open: bool = False,
) -> ShareLinkValidateResponse:
    """Build the full ShareLinkValidateResponse for a validated link.

    Called by both GET /share/{token} (no password verification) and
    POST /share/{token}/verify (password verification).
    """
    # Resolve folder / project names
    folder_name = None
    project_name = None
    branding_project_id = link.project_id
    if link.folder_id:
        folder = db.query(Folder).filter(Folder.id == link.folder_id, Folder.deleted_at.is_(None)).first()
        if folder:
            folder_name = folder.name
            branding_project_id = folder.project_id
    if link.project_id:
        project = db.query(Project).filter(Project.id == link.project_id, Project.deleted_at.is_(None)).first()
        if project:
            project_name = project.name

    if log_open:
        actor_email = current_user.email if current_user else "anonymous"
        actor_name = current_user.name if current_user else None
        _log_share_activity(db, link.id, ShareActivityAction.opened, actor_email=actor_email, actor_name=actor_name)

    # Build asset details for asset shares
    asset_data = None
    if link.asset_id:
        asset = _get_asset(db, link.asset_id)
        # Get thumbnail URL
        media_file = _get_latest_media_file(db, asset.id)
        thumbnail_url = None
        if media_file and media_file.thumbnail_key:
            thumbnail_url = generate_presigned_get_url(media_file.thumbnail_key)
        # Get stream URL
        stream_url = None
        # A file that is not media has no stream: it is downloaded, never
        # opened from storage in the page (see routers/assets.py).
        if media_file and asset.asset_type != AssetType.file:
            if media_file.s3_key_processed:
                if asset.asset_type == AssetType.video:
                    # Route through /stream/hls so S3 can stay private (#51)
                    hls_token = create_hls_token(media_file.s3_key_processed)
                    stream_url = f"/stream/hls/master.m3u8?token={hls_token}"
                else:
                    stream_url = generate_presigned_get_url(media_file.s3_key_processed)
            elif media_file.s3_key_raw:
                stream_url = generate_presigned_get_url(media_file.s3_key_raw)

        asset_data = {
            "id": str(asset.id),
            "name": asset.name,
            "asset_type": asset.asset_type.value if hasattr(asset.asset_type, 'value') else str(asset.asset_type),
            "description": asset.description,
            "thumbnail_url": thumbnail_url,
            "stream_url": stream_url,
        }
        branding_project_id = asset.project_id

    branding_data = _share_branding(db, branding_project_id) if branding_project_id else None

    # What GET /share/{token}/preview-image answers with, for the share page's
    # link-preview tags. Decided by the same helpers as that route.
    preview_image = None
    if _preview_thumbnail_key(db, link):
        preview_image = "thumbnail"
    elif _link_previews_anything(link) and branding_data is not None and branding_data.logo_url:
        preview_image = "logo"

    # Resolve creator name
    creator = db.query(User).filter(User.id == link.created_by).first()
    created_by_name = creator.name if creator else None

    return ShareLinkValidateResponse(
        asset_id=link.asset_id,
        folder_id=link.folder_id,
        project_id=link.project_id,
        folder_name=folder_name,
        project_name=project_name,
        title=link.title,
        description=link.description,
        permission=link.permission,
        visibility=link.visibility,
        allow_download=link.allow_download,
        show_versions=link.show_versions,
        show_watermark=link.show_watermark,
        appearance=link.appearance,
        requires_password=False,
        created_by_name=created_by_name,
        viewer_name=current_user.name if current_user else None,
        viewer_email=current_user.email if current_user else None,
        # Signed only if it is this user's own uploaded avatar, like every
        # other user response.
        viewer_avatar_url=sign_avatar(current_user.id, current_user.avatar_url) if current_user else None,
        viewer_avatar_color=current_user.avatar_color if current_user else None,
        asset=asset_data,
        branding=branding_data,
        preview_image=preview_image,
        share_session=session_id,
    )


# Opening a link asks twice, once by the web server for the link preview's tags
# and once by the page, so this allows 30 opens a minute from one address.
@router.get("/share/{token}", response_model=ShareLinkValidateResponse, dependencies=[Depends(rate_limit("share_validate", 60, 60))])
def validate_share_link_endpoint(
    token: str,
    log_open: bool = False,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. For secure links, requires authenticated user.

    Does NOT verify the share-link password. Password-protected links return
    `requires_password=True`; the caller must POST /share/{token}/verify with
    the password in the body to obtain a `share_session`. The password used to
    be a query parameter on this GET, which leaked it into nginx access logs,
    browser history, Referer headers, and Cloudflare Tunnel logs.
    """
    link = validate_share_link(db, token)

    # Check secure visibility — requires authenticated user. This is the one
    # place that answers with requires_auth instead of raising, so the client
    # can render a sign-in prompt; every other endpoint enforces the same rule
    # via permissions.enforce_share_link_visibility.
    if link.visibility == "secure":
        if not current_user:
            return ShareLinkValidateResponse(
                requires_auth=True,
                requires_password=False,
                title=link.title,
                permission=link.permission,
                visibility=link.visibility,
            )

    # Password-protected links: short-circuit and request POST /verify.
    # The link's creator bypasses the password (dashboard preview) while they
    # still manage links in its project.
    if link.password_hash:
        if creator_skips_link_password(db, link, current_user):
            return _build_share_validate_response(db, link, current_user, log_open=log_open)
        return ShareLinkValidateResponse(
            requires_password=True,
            title=link.title,
            permission=link.permission,
        )

    return _build_share_validate_response(db, link, current_user, log_open=log_open)


# The asset types whose thumbnail is a picture. An audio version's
# `thumbnail_key` is its waveform JSON, and a file that is not media has none.
_PREVIEW_THUMBNAIL_TYPES = (AssetType.video, AssetType.image)


def _link_previews_anything(link: ShareLink) -> bool:
    """Whether a link preview may show anything about the link's content.

    A crawler never has the password or a sign-in, so a password-protected or
    secure link previews as the instance alone, whoever asks.
    """
    return not link.password_hash and link.visibility != "secure"


def _preview_thumbnail_key(db: Session, link: ShareLink) -> Optional[str]:
    """The thumbnail a link preview shows: an asset link's own, else None.

    The one the share page shows for that asset (its current ready version's,
    a chosen thumbnail included), and only while the instance allows it. A
    folder or project link has no single asset to show, so it keeps the
    project logo.
    """
    if link.asset_id is None or not _link_previews_anything(link):
        return None
    settings_row = db.query(InstanceSettings).first()
    if settings_row is not None and not settings_row.share_preview_thumbnails:
        return None
    asset = db.query(Asset).filter(Asset.id == link.asset_id, Asset.deleted_at.is_(None)).first()
    if asset is None or asset.asset_type not in _PREVIEW_THUMBNAIL_TYPES:
        return None
    media_file = _get_latest_media_file(db, asset.id)
    return media_file.thumbnail_key if media_file else None


@router.get(
    "/share/{token}/preview-image",
    response_class=RedirectResponse,
    status_code=status.HTTP_302_FOUND,
    dependencies=[Depends(rate_limit("share_preview_image", 30, 60))],
)
def get_share_preview_image(token: str, db: Session = Depends(get_db)):
    link = validate_share_link(db, token)
    if not _link_previews_anything(link):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preview image not found")

    thumbnail_key = _preview_thumbnail_key(db, link)
    if thumbnail_key:
        return RedirectResponse(
            generate_presigned_get_url(thumbnail_key),
            status_code=status.HTTP_302_FOUND,
            headers={"Cache-Control": "public, max-age=300"},
        )

    project_id = link.project_id
    if link.asset_id is not None:
        project_id = db.query(Asset.project_id).filter(
            Asset.id == link.asset_id, Asset.deleted_at.is_(None),
        ).scalar()
    elif link.folder_id is not None:
        project_id = db.query(Folder.project_id).filter(
            Folder.id == link.folder_id, Folder.deleted_at.is_(None),
        ).scalar()

    branding = _share_branding(db, project_id) if project_id else None
    if branding is None or not branding.logo_url:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preview image not found")
    return RedirectResponse(
        branding.logo_url,
        status_code=status.HTTP_302_FOUND,
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.post(
    "/share/{token}/verify",
    response_model=ShareLinkValidateResponse,
    dependencies=[Depends(rate_limit("share_verify", 30, 60))],
)
def verify_share_link_password(
    token: str,
    body: ShareVerifyRequest,
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Verify a share-link password and return the full validate response
    with a `share_session` for subsequent requests.

    The password is sent in the request body (not as a query string param)
    so it isn't logged by nginx, browser history, Referer headers, or proxy
    logs. See SECURITY_AUDIT H3.
    """
    link = validate_share_link(db, token)

    # Check secure visibility — requires authenticated user (same gate as
    # the GET endpoint). Without this, an anonymous caller who knows the
    # password of a secure+password link could POST /verify and get the
    # full response including asset_id and presigned stream URLs, bypassing
    # the login requirement.
    enforce_share_link_visibility(link, current_user)

    # The link's creator bypasses the password (dashboard preview) while they
    # still manage links in its project.
    if not creator_skips_link_password(db, link, current_user):
        if not link.password_hash:
            # No password set — nothing to verify. Return the validate response.
            return _build_share_validate_response(db, link, current_user)
        try:
            plain_bytes = bcrypt_password_bytes(body.password)
            hashed_bytes = link.password_hash.encode('utf-8')
            if not bcrypt.checkpw(plain_bytes, hashed_bytes):
                raise HTTPException(status_code=403, detail="Incorrect password")
        except ValueError:
            raise HTTPException(status_code=403, detail="Incorrect password")

    # Password verified (or creator bypass) — create a session so
    # subsequent /share/{token}/assets, /comments, etc. skip re-verification.
    session_id = secrets.token_urlsafe(32)
    create_share_session(token, session_id)

    return _build_share_validate_response(
        db, link, current_user, session_id=session_id, log_open=body.log_open
    )


def _share_link_response(link: ShareLink, *, reveal_password: bool = False) -> ShareLinkResponse:
    """Build ShareLinkResponse from the ORM row, with has_password computed.

    The password itself (`password_value`) is decrypted only when the caller
    passes `reveal_password=True`, which is for people who manage the link
    (editor or owner). Everyone else who can read the link, a viewer or a
    reviewer among them, gets None and reads has_password instead.
    """
    response = ShareLinkResponse.model_validate(link)
    response.has_password = link.password_hash is not None and link.password_hash != ''
    response.password_value = None
    if reveal_password and link.password_encrypted:
        try:
            response.password_value = decrypt_password(link.password_encrypted)
        except Exception:
            response.password_value = None
    return response


def _manages_links(member) -> bool:
    """Whether a project member may change share links, and so see their passwords."""
    return member.role in (ProjectRole.owner, ProjectRole.editor)


# ── Short share code resolution ───────────────────────────────────────────────

@router.get(
    "/resolve/{short_code}",
    dependencies=[Depends(rate_limit("share_resolve", 30, 60))],
)
def resolve_short_code(
    short_code: str,
    db: Session = Depends(get_db),
):
    """Resolve a short code to its share page.

    Called server-side by the web app's `/s/[code]` route (a reverse-proxy rule
    can call it too). A code that does not exist, belongs to a deleted link, or
    points into trashed content answers 404 so the route can show the share
    page's "Link not found" state; a known code 302s to the share page. The rate
    limit keeps the code space from being enumerated.

    A code must resolve by the same live-content rule as the share page it
    redirects to, so this runs `validate_share_link` after the lookup. Its 404
    (trashed project, asset, folder or folder above) is re-raised; its 403
    (disabled) and 410 (expired) are left to the share page, which explains
    them, so those codes still redirect.

    The Location is a path, not a FRONTEND_URL-prefixed URL: the visitor stays
    on the origin they used (LAN and multi-host installs included), and the web
    app's redirect adds any basePath itself.
    """
    link = db.query(ShareLink).filter(
        ShareLink.short_code == short_code,
        ShareLink.deleted_at.is_(None),
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")

    try:
        validate_share_link(db, link.token)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise
    return RedirectResponse(url=f"/share/{link.token}", status_code=302)


# ── Authenticated share link details (for settings panel) ────────────────────

@router.get("/share/{token}/details", response_model=ShareLinkResponse)
def get_share_link_details(
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Authenticated endpoint returning full share link details for the settings panel."""
    link = db.query(ShareLink).filter(
        ShareLink.token == token,
        ShareLink.deleted_at.is_(None),
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")
    project_id = _get_project_id_from_link(db, link)
    member = require_project_role(db, project_id, current_user, ProjectRole.viewer)
    return _share_link_response(link, reveal_password=_manages_links(member))


# ── PATCH share link ─────────────────────────────────────────────────────────

@router.patch("/share/{token}", response_model=ShareLinkResponse)
def update_share_link(
    token: str,
    body: ShareLinkUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    link = db.query(ShareLink).filter(ShareLink.token == token, ShareLink.deleted_at.is_(None)).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")
    project_id = _get_project_id_from_link(db, link)
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    updates = body.model_dump(exclude_unset=True)
    # A session is granted under the password and the link being on. When either
    # changes, the sessions from before end with it (see delete_share_sessions).
    ends_sessions = "password" in updates or updates.get("is_enabled") is False

    # Handle password separately — hash + encrypt for reversible admin display
    if "password" in updates:
        raw_password = updates.pop("password")
        if raw_password:
            pwd_bytes = bcrypt_password_bytes(raw_password)
            salt = bcrypt.gensalt()
            link.password_hash = bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')
            link.password_encrypted = encrypt_password(raw_password)
        else:
            link.password_hash = None
            link.password_encrypted = None

    # Convert appearance Pydantic model to dict
    if "appearance" in updates and updates["appearance"] is not None:
        updates["appearance"] = body.appearance.model_dump()

    for key, value in updates.items():
        setattr(link, key, value)

    db.commit()
    db.refresh(link)
    if ends_sessions:
        delete_share_sessions(link.token)
    # Editor-gated above, so the caller manages the link.
    return _share_link_response(link, reveal_password=True)


@router.delete("/share/{token}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_share_link(
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    link = db.query(ShareLink).filter(ShareLink.token == token, ShareLink.deleted_at.is_(None)).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")
    project_id = _get_project_id_from_link(db, link)
    require_project_role(db, project_id, current_user, ProjectRole.editor)
    link.deleted_at = datetime.now(timezone.utc)
    db.commit()
    delete_share_sessions(token)


# ── Folder share links ───────────────────────────────────────────────────────

@router.post("/folders/{folder_id}/share", response_model=ShareLinkResponse, status_code=status.HTTP_201_CREATED)
def create_folder_share_link(
    folder_id: uuid.UUID,
    body: ShareLinkCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)

    token = secrets.token_urlsafe(32)
    if body.password:
        pwd_bytes = bcrypt_password_bytes(body.password)
        salt = bcrypt.gensalt()
        password_hash = bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')
        password_encrypted = encrypt_password(body.password)
    else:
        password_hash = None
        password_encrypted = None

    link = ShareLink(
        folder_id=folder_id,
        token=token,
        created_by=current_user.id,
        title=body.title if body.title else folder.name,
        description=body.description,
        expires_at=body.expires_at,
        password_hash=password_hash,
        password_encrypted=password_encrypted,
        permission=body.permission,
        visibility=body.visibility,
        allow_download=body.allow_download,
        show_versions=body.show_versions,
        show_watermark=body.show_watermark,
        appearance=body.appearance.model_dump(),
        short_code=_generate_unique_short_code(db),
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    return _share_link_response(link)


@router.post("/projects/{project_id}/share", response_model=ShareLinkResponse, status_code=status.HTTP_201_CREATED)
def create_project_share_link(
    project_id: uuid.UUID,
    body: ShareLinkCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a share link for the project root (all root-level folders and assets)."""
    project = db.query(Project).filter(Project.id == project_id, Project.deleted_at.is_(None)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    token = secrets.token_urlsafe(32)
    if body.password:
        pwd_bytes = bcrypt_password_bytes(body.password)
        salt = bcrypt.gensalt()
        password_hash = bcrypt.hashpw(pwd_bytes, salt).decode('utf-8')
        password_encrypted = encrypt_password(body.password)
    else:
        password_hash = None
        password_encrypted = None

    link = ShareLink(
        project_id=project_id,
        token=token,
        created_by=current_user.id,
        title=body.title if body.title else project.name,
        description=body.description,
        expires_at=body.expires_at,
        password_hash=password_hash,
        password_encrypted=password_encrypted,
        permission=body.permission,
        visibility=body.visibility,
        allow_download=body.allow_download,
        show_versions=body.show_versions,
        show_watermark=body.show_watermark,
        appearance=body.appearance.model_dump(),
        short_code=_generate_unique_short_code(db),
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    return _share_link_response(link)


@router.post("/projects/{project_id}/share/user", response_model=DirectShareResponse, status_code=status.HTTP_201_CREATED)
def share_project_with_user(
    project_id: uuid.UUID,
    body: DirectShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Share entire project with a user by email or user_id. Sends notification email."""
    user_id = body.user_id
    if not user_id and body.email:
        from ..services.auth_service import get_user_by_email
        user = get_user_by_email(db, body.email)
        if user:
            user_id = user.id
        else:
            raise HTTPException(status_code=404, detail="User not found with that email")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id or email required")

    project = db.query(Project).filter(Project.id == project_id, Project.deleted_at.is_(None)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    # For project shares, we store as an AssetShare with project_id context
    # Use the first root folder or create a project-level share
    # Send notification email
    shared_user = db.query(User).filter(User.id == user_id).first()
    if shared_user:
        if body.share_token:
            link = _link_by_token(db, body.share_token)
            project_link = _short_share_url(link) if link else f"{_frontend_base()}/share/{body.share_token}"
        else:
            project_link = f"{_frontend_base()}/projects/{project_id}"
        send_task_safe(send_share_email,
            to_email=shared_user.email,
            sharer_name=current_user.name or current_user.email,
            asset_name=project.name,
            asset_link=project_link,
            permission=body.permission.value if body.permission else None,
        )

    return DirectShareResponse(
        id=uuid.uuid4(),
        asset_id=None,
        folder_id=None,
        shared_with_user_id=user_id,
        shared_with_team_id=None,
        permission=body.permission or "view",
        shared_by=current_user.id,
        created_at=datetime.now(timezone.utc),
    )


@router.get("/folders/{folder_id}/shares", response_model=list[ShareLinkResponse])
def list_folder_share_links(
    folder_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.viewer)
    links = db.query(ShareLink).filter(
        ShareLink.folder_id == folder_id,
        ShareLink.deleted_at.is_(None),
    ).all()
    return [_share_link_response(link) for link in links]


# ── Folder direct user/team sharing ──────────────────────────────────────────

@router.post("/folders/{folder_id}/share/user", response_model=DirectShareResponse, status_code=status.HTTP_201_CREATED)
def share_folder_with_user(
    folder_id: uuid.UUID,
    body: DirectShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Resolve user_id from email if not provided
    user_id = body.user_id
    if not user_id and body.email:
        from ..services.auth_service import get_user_by_email
        user = get_user_by_email(db, body.email)
        if user:
            user_id = user.id
        else:
            raise HTTPException(status_code=404, detail="User not found with that email")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id or email required")

    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)

    # Upsert: reactivate if soft-deleted
    existing = db.query(AssetShare).filter(
        AssetShare.folder_id == folder_id,
        AssetShare.shared_with_user_id == user_id,
    ).first()
    if existing:
        if existing.deleted_at is None:
            existing.permission = body.permission
        else:
            existing.deleted_at = None
            existing.permission = body.permission
        db.commit()
        db.refresh(existing)
        return existing

    share = AssetShare(
        folder_id=folder_id,
        shared_with_user_id=user_id,
        permission=body.permission,
        shared_by=current_user.id,
    )
    db.add(share)
    db.commit()
    db.refresh(share)

    # Send share email
    shared_user = db.query(User).filter(User.id == user_id).first()
    if shared_user:
        if body.share_token:
            link = _link_by_token(db, body.share_token)
            folder_link = _short_share_url(link) if link else f"{_frontend_base()}/share/{body.share_token}"
        else:
            folder_link = f"{_frontend_base()}/projects/{folder.project_id}?folder={folder_id}"
        send_task_safe(send_share_email,
            to_email=shared_user.email,
            sharer_name=current_user.name or current_user.email,
            asset_name=folder.name,
            asset_link=folder_link,
            permission=body.permission.value if body.permission else None,
        )

    return share


@router.post("/folders/{folder_id}/share/team", response_model=DirectShareResponse, status_code=status.HTTP_201_CREATED)
def share_folder_with_team(
    folder_id: uuid.UUID,
    body: DirectShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not body.team_id:
        raise HTTPException(status_code=400, detail="team_id required")
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)

    existing = db.query(AssetShare).filter(
        AssetShare.folder_id == folder_id,
        AssetShare.shared_with_team_id == body.team_id,
    ).first()
    if existing:
        if existing.deleted_at is None:
            existing.permission = body.permission
        else:
            existing.deleted_at = None
            existing.permission = body.permission
        db.commit()
        db.refresh(existing)
        return existing

    share = AssetShare(
        folder_id=folder_id,
        shared_with_team_id=body.team_id,
        permission=body.permission,
        shared_by=current_user.id,
    )
    db.add(share)
    db.commit()
    db.refresh(share)
    return share


# ── Delete folder share ──────────────────────────────────────────────────────

@router.get("/folders/{folder_id}/direct-shares")
def list_folder_direct_shares(
    folder_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List direct user shares for a folder."""
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.viewer)
    shares = db.query(AssetShare).filter(
        AssetShare.folder_id == folder_id,
        AssetShare.deleted_at.is_(None),
        AssetShare.shared_with_user_id.isnot(None),
    ).all()
    return [{"id": str(s.id), "shared_with_user_id": str(s.shared_with_user_id), "permission": s.permission.value} for s in shares]


@router.get("/assets/{asset_id}/direct-shares")
def list_asset_direct_shares(
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List direct user shares for an asset."""
    asset = _get_asset(db, asset_id)
    require_project_role(db, asset.project_id, current_user, ProjectRole.viewer)
    shares = db.query(AssetShare).filter(
        AssetShare.asset_id == asset_id,
        AssetShare.deleted_at.is_(None),
        AssetShare.shared_with_user_id.isnot(None),
    ).all()
    return [{"id": str(s.id), "shared_with_user_id": str(s.shared_with_user_id), "permission": s.permission.value} for s in shares]


@router.delete("/folders/{folder_id}/shares/{share_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_folder_share(
    folder_id: uuid.UUID,
    share_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    folder = _get_folder(db, folder_id)
    require_project_role(db, folder.project_id, current_user, ProjectRole.editor)

    share = db.query(AssetShare).filter(
        AssetShare.id == share_id,
        AssetShare.folder_id == folder_id,
        AssetShare.deleted_at.is_(None),
    ).first()
    if not share:
        raise HTTPException(status_code=404, detail="Share not found")

    share.deleted_at = datetime.now(timezone.utc)
    db.commit()


# ── Direct user/team sharing (assets) ────────────────────────────────────────

@router.post("/assets/{asset_id}/share/user", response_model=DirectShareResponse, status_code=status.HTTP_201_CREATED)
def share_with_user(
    asset_id: uuid.UUID,
    body: DirectShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Resolve user_id from email if not provided
    user_id = body.user_id
    if not user_id and body.email:
        from ..services.auth_service import get_user_by_email
        user = get_user_by_email(db, body.email)
        if user:
            user_id = user.id
        else:
            raise HTTPException(status_code=404, detail="User not found with that email")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id or email required")

    asset = _get_asset(db, asset_id)
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    # Upsert: reactivate if soft-deleted
    existing = db.query(AssetShare).filter(
        AssetShare.asset_id == asset_id,
        AssetShare.shared_with_user_id == user_id,
    ).first()
    if existing:
        if existing.deleted_at is None:
            existing.permission = body.permission
        else:
            existing.deleted_at = None
            existing.permission = body.permission
        db.commit()
        db.refresh(existing)
        return existing

    share = AssetShare(
        asset_id=asset_id,
        shared_with_user_id=user_id,
        permission=body.permission,
        shared_by=current_user.id,
    )
    db.add(share)
    db.add(ActivityLog(user_id=current_user.id, asset_id=asset_id, action=ActivityAction.shared))
    db.commit()
    db.refresh(share)

    # Send share email
    shared_user = db.query(User).filter(User.id == user_id).first()
    if shared_user:
        # Use share link URL if token provided, otherwise internal URL
        if body.share_token:
            link = _link_by_token(db, body.share_token)
            asset_link = _short_share_url(link) if link else f"{_frontend_base()}/share/{body.share_token}"
        else:
            asset_link = f"{_frontend_base()}/projects/{asset.project_id}/assets/{asset_id}"
        send_task_safe(send_share_email,
            to_email=shared_user.email,
            sharer_name=current_user.name or current_user.email,
            asset_name=asset.name,
            asset_link=asset_link,
            permission=body.permission.value if body.permission else None,
        )

    return share


@router.post("/assets/{asset_id}/share/team", response_model=DirectShareResponse, status_code=status.HTTP_201_CREATED)
def share_with_team(
    asset_id: uuid.UUID,
    body: DirectShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not body.team_id:
        raise HTTPException(status_code=400, detail="team_id required")
    asset = _get_asset(db, asset_id)
    require_project_role(db, asset.project_id, current_user, ProjectRole.editor)

    existing = db.query(AssetShare).filter(
        AssetShare.asset_id == asset_id,
        AssetShare.shared_with_team_id == body.team_id,
    ).first()
    if existing:
        if existing.deleted_at is None:
            existing.permission = body.permission
        else:
            existing.deleted_at = None
            existing.permission = body.permission
        db.commit()
        db.refresh(existing)
        return existing

    share = AssetShare(
        asset_id=asset_id,
        shared_with_team_id=body.team_id,
        permission=body.permission,
        shared_by=current_user.id,
    )
    db.add(share)
    db.add(ActivityLog(user_id=current_user.id, asset_id=asset_id, action=ActivityAction.shared))
    db.commit()
    db.refresh(share)
    return share


# ── Project-level share link listing ──────────────────────────────────────────

@router.get("/projects/{project_id}/share-links", response_model=list[ShareLinkListItem])
def list_project_share_links(
    project_id: uuid.UUID,
    search: Optional[str] = Query(default=None),
    asset_id: Optional[uuid.UUID] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_project_role(db, project_id, current_user, ProjectRole.viewer)

    asset = None
    if asset_id:
        asset = db.query(Asset).filter(
            Asset.id == asset_id, Asset.project_id == project_id, Asset.deleted_at.is_(None),
        ).first()
        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

    # Subquery for view_count and last_viewed_at
    activity_stats = db.query(
        ShareLinkActivity.share_link_id,
        sa_func.count(case((ShareLinkActivity.action == ShareActivityAction.opened, 1))).label("view_count"),
        sa_func.max(ShareLinkActivity.created_at).label("last_viewed_at"),
    ).group_by(ShareLinkActivity.share_link_id).subquery()

    # Asset share links
    asset_query = (
        db.query(
            ShareLink.id,
            ShareLink.token,
            ShareLink.short_code,
            ShareLink.title,
            ShareLink.description,
            ShareLink.is_enabled,
            ShareLink.permission,
            sqlalchemy.literal("asset").label("share_type"),
            Asset.name.label("target_name"),
            sa_func.coalesce(activity_stats.c.view_count, 0).label("view_count"),
            activity_stats.c.last_viewed_at,
            ShareLink.created_at,
            ShareLink.expires_at,
        )
        .join(Asset, ShareLink.asset_id == Asset.id)
        .outerjoin(activity_stats, ShareLink.id == activity_stats.c.share_link_id)
        .filter(
            Asset.project_id == project_id,
            ShareLink.deleted_at.is_(None),
            Asset.deleted_at.is_(None),
        )
    )

    # Folder share links
    folder_query = (
        db.query(
            ShareLink.id,
            ShareLink.token,
            ShareLink.short_code,
            ShareLink.title,
            ShareLink.description,
            ShareLink.is_enabled,
            ShareLink.permission,
            sqlalchemy.literal("folder").label("share_type"),
            Folder.name.label("target_name"),
            sa_func.coalesce(activity_stats.c.view_count, 0).label("view_count"),
            activity_stats.c.last_viewed_at,
            ShareLink.created_at,
            ShareLink.expires_at,
        )
        .join(Folder, ShareLink.folder_id == Folder.id)
        .outerjoin(activity_stats, ShareLink.id == activity_stats.c.share_link_id)
        .filter(
            Folder.project_id == project_id,
            ShareLink.deleted_at.is_(None),
            Folder.deleted_at.is_(None),
        )
    )

    # Project root share links
    project_query = (
        db.query(
            ShareLink.id,
            ShareLink.token,
            ShareLink.short_code,
            ShareLink.title,
            ShareLink.description,
            ShareLink.is_enabled,
            ShareLink.permission,
            sqlalchemy.literal("folder").label("share_type"),
            # A project-root link has no target row, so its own title stands in.
            # It must be a distinct expression, not ShareLink.title relabelled:
            # with the bare column already selected above, the nested
            # Query.union_all() adapts both result columns to `target_name`
            # and every asset and folder link came back titled with its
            # target's name. coalesce() is a no-op here (title is NOT NULL).
            sa_func.coalesce(ShareLink.title, "").label("target_name"),
            sa_func.coalesce(activity_stats.c.view_count, 0).label("view_count"),
            activity_stats.c.last_viewed_at,
            ShareLink.created_at,
            ShareLink.expires_at,
        )
        .outerjoin(activity_stats, ShareLink.id == activity_stats.c.share_link_id)
        .filter(
            ShareLink.project_id == project_id,
            ShareLink.deleted_at.is_(None),
        )
    )

    if search:
        escaped = escape_like(search)
        asset_query = asset_query.filter(ShareLink.title.ilike(f"%{escaped}%"))
        folder_query = folder_query.filter(ShareLink.title.ilike(f"%{escaped}%"))
        project_query = project_query.filter(ShareLink.title.ilike(f"%{escaped}%"))

    results = asset_query.union_all(folder_query).union_all(project_query).all()
    # Newest first, ties broken by id so the order is fully deterministic. The
    # union has no order of its own, and sorting here avoids ORDER BY column
    # adaptation on a legacy Query union.
    results = sorted(results, key=lambda row: (row.created_at, str(row.id)), reverse=True)

    # Same rule validate_share_link applies, so "expired" here means the share page refuses it.
    now = datetime.now(timezone.utc)

    contains: dict[uuid.UUID, Optional[str]] = {}
    if asset is not None and results:
        links = db.query(ShareLink).filter(ShareLink.id.in_([row.id for row in results])).all()
        contains = {link.id: _link_shows_asset(db, link, asset) for link in links}

    return [
        ShareLinkListItem(
            id=row.id,
            token=row.token,
            short_code=row.short_code,
            title=row.title,
            description=row.description,
            is_enabled=row.is_enabled,
            permission=row.permission,
            share_type=row.share_type,
            target_name=row.target_name,
            view_count=row.view_count,
            last_viewed_at=row.last_viewed_at,
            created_at=row.created_at,
            expires_at=row.expires_at,
            is_expired=bool(row.expires_at and row.expires_at < now),
            contains_asset=contains.get(row.id),
        )
        for row in results
    ]


# ── Share link activity ───────────────────────────────────────────────────────

@router.get("/share/{token}/activity", response_model=list[ShareLinkActivityResponse])
def get_share_link_activity(
    token: str,
    page: int = 1,
    per_page: int = 50,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    link = db.query(ShareLink).filter(ShareLink.token == token, ShareLink.deleted_at.is_(None)).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")
    project_id = _get_project_id_from_link(db, link)
    require_project_role(db, project_id, current_user, ProjectRole.viewer)

    offset = (page - 1) * per_page
    activities = db.query(ShareLinkActivity).filter(
        ShareLinkActivity.share_link_id == link.id,
    ).order_by(ShareLinkActivity.created_at.desc()).offset(offset).limit(per_page).all()
    return activities


# ── Add asset to existing share link ──────────────────────────────────────────

def _link_shows_asset(db: Session, link: ShareLink, asset: Asset) -> Optional[str]:
    """How a share link shows an asset: "direct" when the link is that asset or lists it as
    an item, "indirect" when it reaches it through a folder or the whole project, None when
    it does not show it.

    "indirect" is whatever validate_asset_in_share accepts beyond that, so the answer agrees
    with what the share page actually serves.
    """
    if link.asset_id == asset.id:
        return "direct"
    listed = db.query(ShareLinkItem.id).filter(
        ShareLinkItem.share_link_id == link.id,
        ShareLinkItem.asset_id == asset.id,
    ).first()
    if listed:
        return "direct"
    try:
        validate_asset_in_share(db, link, asset)
    except HTTPException:
        return None
    return "indirect"


@router.post("/share/{token}/add-asset/{asset_id}", status_code=status.HTTP_200_OK)
def add_asset_to_share_link(
    token: str,
    asset_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add an asset to an existing share link. Converts single-asset links to project-level."""
    link = db.query(ShareLink).filter(
        ShareLink.token == token,
        ShareLink.deleted_at.is_(None),
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Share link not found")

    asset = db.query(Asset).filter(Asset.id == asset_id, Asset.deleted_at.is_(None)).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")

    # Determine the share link's project
    link_project_id = _get_project_id_from_link(db, link)

    # Ensure caller has editor role
    if link_project_id:
        require_project_role(db, link_project_id, current_user, ProjectRole.editor)

    # Ensure the asset belongs to the same project
    if link_project_id and asset.project_id != link_project_id:
        raise HTTPException(status_code=403, detail="Asset does not belong to this share link's project")

    # A link that already shows the asset is left alone. Through a folder or the whole
    # project counts too: adding an item there would convert a folder link, or shrink a
    # whole-project link to the items it lists.
    if _link_shows_asset(db, link, asset) is not None:
        return {"detail": "Asset already included in this share link", "added": False}

    # If this is a single-asset share link, migrate to multi-item mode
    if link.asset_id and not link.project_id:
        old_asset_id = link.asset_id
        link.project_id = link_project_id
        link.asset_id = None
        db.flush()
        # Add the original asset as a ShareLinkItem
        db.add(ShareLinkItem(share_link_id=link.id, asset_id=old_asset_id))

    # If this is a folder-only share, migrate to multi-item mode
    if link.folder_id and not link.project_id:
        old_folder_id = link.folder_id
        link.project_id = link_project_id
        link.folder_id = None
        db.flush()
        # Add the original folder as a ShareLinkItem
        db.add(ShareLinkItem(share_link_id=link.id, folder_id=old_folder_id))

    # Set project_id if not yet set
    if not link.project_id:
        link.project_id = link_project_id or asset.project_id
        db.flush()

    # Add the new asset
    db.add(ShareLinkItem(share_link_id=link.id, asset_id=asset_id))
    db.commit()
    return {"detail": "Asset added to share link", "added": True}


@router.post("/projects/{project_id}/share/multi", response_model=ShareLinkResponse, status_code=status.HTTP_201_CREATED)
def create_multi_share_link(
    project_id: uuid.UUID,
    body: MultiShareCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a single share link containing multiple selected assets and/or folders."""
    project = db.query(Project).filter(Project.id == project_id, Project.deleted_at.is_(None)).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    require_project_role(db, project_id, current_user, ProjectRole.editor)

    if not body.asset_ids and not body.folder_ids:
        raise HTTPException(status_code=400, detail="At least one asset or folder is required")

    # Validate all assets belong to this project
    for aid in body.asset_ids:
        asset = db.query(Asset).filter(Asset.id == aid, Asset.deleted_at.is_(None)).first()
        if not asset or asset.project_id != project_id:
            raise HTTPException(status_code=400, detail=f"Asset {aid} not found in this project")

    # Validate all folders belong to this project
    for fid in body.folder_ids:
        folder = db.query(Folder).filter(Folder.id == fid, Folder.deleted_at.is_(None)).first()
        if not folder or folder.project_id != project_id:
            raise HTTPException(status_code=400, detail=f"Folder {fid} not found in this project")

    # Determine title
    title = body.title
    if not title:
        count = len(body.asset_ids) + len(body.folder_ids)
        title = f"{count} items"

    token = secrets.token_urlsafe(32)
    password_hash = None
    password_encrypted = None
    if body.password:
        plain_bytes = bcrypt_password_bytes(body.password)
        password_hash = bcrypt.hashpw(plain_bytes, bcrypt.gensalt()).decode("utf-8")
        try:
            password_encrypted = encrypt_password(body.password)
        except Exception as exc:
            # The hash above is what guests are checked against, so the link is
            # still protected; only the settings panel cannot show the password.
            logger.warning(
                "Could not encrypt a share link password for display: %s", type(exc).__name__,
            )

    link = ShareLink(
        project_id=project_id,
        token=token,
        title=title,
        description=None,
        is_enabled=True,
        permission=body.permission,
        visibility=body.visibility,
        allow_download=body.allow_download,
        show_versions=body.show_versions,
        show_watermark=body.show_watermark,
        password_hash=password_hash,
        password_encrypted=password_encrypted,
        expires_at=body.expires_at,
        appearance=body.appearance.model_dump(),
        created_by=current_user.id,
        short_code=_generate_unique_short_code(db),
    )
    db.add(link)
    db.flush()

    # Insert share_link_items
    for aid in body.asset_ids:
        db.add(ShareLinkItem(share_link_id=link.id, asset_id=aid))
    for fid in body.folder_ids:
        db.add(ShareLinkItem(share_link_id=link.id, folder_id=fid))

    db.commit()
    db.refresh(link)
    return _share_link_response(link)


# ── Folder share public endpoints ─────────────────────────────────────────────

@router.get("/share/{token}/assets", response_model=FolderShareAssetsResponse)
def get_folder_share_assets(
    token: str,
    folder_id: Optional[uuid.UUID] = None,
    page: int = 1,
    per_page: int = 50,
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. Returns assets and subfolders for a folder or project share link.

    The authenticated link creator bypasses the passphrase (e.g. the dashboard settings preview),
    matching `/share/{token}/stream/{asset_id}`.
    """
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    is_project_share = link.project_id is not None
    if not link.folder_id and not is_project_share:
        raise HTTPException(status_code=400, detail="This share link is not a folder or project share")

    # Check if this is a multi-share (project_id set with items in share_link_items)
    multi_share_items = db.query(ShareLinkItem).filter(ShareLinkItem.share_link_id == link.id).all() if is_project_share else []
    is_multi_share = len(multi_share_items) > 0

    # For multi-share links at the root level, return only the selected items
    if is_multi_share and not folder_id:
        multi_asset_ids = [item.asset_id for item in multi_share_items if item.asset_id]
        multi_folder_ids = [item.folder_id for item in multi_share_items if item.folder_id]

        # Get shared folders
        subfolder_items = []
        if multi_folder_ids:
            shared_folders = db.query(Folder).filter(
                Folder.id.in_(multi_folder_ids),
                Folder.deleted_at.is_(None),
            ).order_by(Folder.name).all()
            for sf in shared_folders:
                asset_count = db.query(sa_func.count(Asset.id)).filter(
                    Asset.folder_id == sf.id, Asset.deleted_at.is_(None),
                ).scalar() or 0
                child_folder_count = db.query(sa_func.count(Folder.id)).filter(
                    Folder.parent_id == sf.id, Folder.deleted_at.is_(None),
                ).scalar() or 0
                thumb_urls: list[str] = []
                preview_assets = db.query(Asset).filter(
                    Asset.folder_id == sf.id, Asset.deleted_at.is_(None),
                ).order_by(Asset.created_at.desc()).limit(4).all()
                for pa in preview_assets:
                    mf = _get_latest_media_file(db, pa.id)
                    if mf and mf.thumbnail_key:
                        thumb_urls.append(generate_presigned_get_url(mf.thumbnail_key))
                subfolder_items.append(FolderShareSubfolder(
                    id=sf.id, name=sf.name, item_count=asset_count + child_folder_count, thumbnail_urls=thumb_urls,
                ))

        # Get shared assets
        asset_items = []
        if multi_asset_ids:
            total = len(multi_asset_ids)
            offset = (page - 1) * per_page
            shared_assets = db.query(Asset).filter(
                Asset.id.in_(multi_asset_ids), Asset.deleted_at.is_(None),
            ).order_by(Asset.created_at.desc()).offset(offset).limit(per_page).all()
            for a in shared_assets:
                mf = _get_latest_media_file(db, a.id)
                thumbnail_url = generate_presigned_get_url(mf.thumbnail_key) if mf and mf.thumbnail_key else None
                comment_count = _latest_version_comment_count(db, a.id)
                asset_items.append(FolderShareAssetItem(
                    id=a.id, name=a.name, asset_type=a.asset_type.value if hasattr(a.asset_type, 'value') else str(a.asset_type),
                    thumbnail_url=thumbnail_url, created_at=a.created_at.isoformat() if a.created_at else "",
                    file_size=mf.file_size_bytes if mf else None,
                    duration_seconds=mf.duration_seconds if mf else None,
                    file_extension=_file_extension(a, mf),
                    comment_count=comment_count,
                    version_count=(_ready_version_count(db, a.id) if link.show_versions else 1),
                ))
        else:
            total = 0

        return FolderShareAssetsResponse(
            subfolders=subfolder_items, assets=asset_items, total=total, page=page, per_page=per_page,
        )

    # Determine which folder to list contents from
    # For project shares, target_folder_id=None means project root
    target_folder_id = link.folder_id  # None for project root shares
    if folder_id:
        if is_project_share:
            # Project share: validate folder belongs to this project
            f = db.query(Folder).filter(Folder.id == folder_id, Folder.deleted_at.is_(None)).first()
            if not f or f.project_id != link.project_id or not folder_chain_is_live(db, folder_id):
                raise HTTPException(status_code=403, detail="Folder is not within the shared project")
            # Multi-share: only the shared folders and their descendants, the same rule
            # validate_asset_in_share applies to assets
            if is_multi_share:
                multi_folder_ids = [item.folder_id for item in multi_share_items if item.folder_id]
                if not any(folder_id == fid or _is_descendant_of(db, folder_id, fid) for fid in multi_folder_ids):
                    raise HTTPException(status_code=403, detail="Folder is not in the shared items")
        elif folder_id != link.folder_id and not _is_descendant_of(db, folder_id, link.folder_id):
            raise HTTPException(status_code=403, detail="Folder is not within the shared folder")
        target_folder_id = folder_id

    # Get subfolders
    if target_folder_id:
        subfolder_filter = Folder.parent_id == target_folder_id
    else:
        # Project root: folders with no parent in this project
        subfolder_filter = sqlalchemy.and_(
            Folder.parent_id.is_(None),
            Folder.project_id == link.project_id,
        )
    subfolders_query = db.query(Folder).filter(
        subfolder_filter,
        Folder.deleted_at.is_(None),
    ).order_by(Folder.name).all()

    subfolder_items = []
    for sf in subfolders_query:
        # Count assets + direct child folders in this subfolder
        asset_count = db.query(sa_func.count(Asset.id)).filter(
            Asset.folder_id == sf.id,
            Asset.deleted_at.is_(None),
        ).scalar() or 0
        child_folder_count = db.query(sa_func.count(Folder.id)).filter(
            Folder.parent_id == sf.id,
            Folder.deleted_at.is_(None),
        ).scalar() or 0

        # Fetch up to 4 thumbnail previews from assets inside this subfolder
        thumb_urls: list[str] = []
        preview_assets = db.query(Asset).filter(
            Asset.folder_id == sf.id,
            Asset.deleted_at.is_(None),
        ).order_by(Asset.created_at.desc()).limit(4).all()
        for pa in preview_assets:
            mf = _get_latest_media_file(db, pa.id)
            if mf and mf.thumbnail_key:
                thumb_urls.append(generate_presigned_get_url(mf.thumbnail_key))
            if len(thumb_urls) >= 4:
                break

        subfolder_items.append(FolderShareSubfolder(
            id=sf.id,
            name=sf.name,
            item_count=asset_count + child_folder_count,
            thumbnail_urls=thumb_urls,
        ))

    # Get assets in this folder (or project root if target_folder_id is None)
    if target_folder_id:
        asset_filter = Asset.folder_id == target_folder_id
    else:
        # Project root: assets with no folder in this project
        asset_filter = sqlalchemy.and_(
            Asset.folder_id.is_(None),
            Asset.project_id == link.project_id,
        )
    total = db.query(sa_func.count(Asset.id)).filter(
        asset_filter,
        Asset.deleted_at.is_(None),
    ).scalar() or 0

    offset = (page - 1) * per_page
    assets = db.query(Asset).filter(
        asset_filter,
        Asset.deleted_at.is_(None),
    ).order_by(Asset.created_at.desc()).offset(offset).limit(per_page).all()

    asset_items = []
    for asset in assets:
        thumbnail_url = None
        file_size = None
        duration_seconds = None
        media_file = _get_latest_media_file(db, asset.id)
        if media_file:
            if media_file.thumbnail_key:
                thumbnail_url = generate_presigned_get_url(media_file.thumbnail_key)
            file_size = media_file.file_size_bytes
            duration_seconds = media_file.duration_seconds

        comment_count = _latest_version_comment_count(db, asset.id)

        # Get creator name
        creator = db.query(User).filter(User.id == asset.created_by).first() if asset.created_by else None

        asset_items.append(FolderShareAssetItem(
            id=asset.id,
            name=asset.name,
            asset_type=asset.asset_type.value,
            thumbnail_url=thumbnail_url,
            file_size=file_size,
            duration_seconds=duration_seconds,
            file_extension=_file_extension(asset, media_file),
            comment_count=comment_count,
            version_count=(_ready_version_count(db, asset.id) if link.show_versions else 1),
            created_by_name=creator.name if creator else None,
            created_at=asset.created_at,
        ))

    return FolderShareAssetsResponse(
        assets=asset_items,
        subfolders=subfolder_items,
        total=total,
        page=page,
        per_page=per_page,
    )


def _share_media_file(db: Session, link, asset, version_id: Optional[uuid.UUID]) -> MediaFile:
    """The media file a share link serves for an asset.

    When the share link enables "Show all versions", `version_id` selects a specific ready
    version; otherwise (or when omitted/invalid) the latest ready version is served.
    """
    media_file = None
    if version_id and link.show_versions:
        version = db.query(AssetVersion).filter(
            AssetVersion.id == version_id,
            AssetVersion.asset_id == asset.id,
            AssetVersion.deleted_at.is_(None),
            AssetVersion.processing_status == ProcessingStatus.ready,
        ).first()
        if version:
            media_file = db.query(MediaFile).filter(MediaFile.version_id == version.id).first()
    if not media_file:
        # No (or non-visible) version requested — fall back to the latest ready version.
        media_file = _get_latest_media_file(db, asset.id)
    if not media_file:
        raise HTTPException(status_code=404, detail="No ready media file found")
    return media_file


@router.get(
    "/share/{token}/downloads/{asset_id}",
    response_model=list[DownloadOption],
    # Each call reads the master playlist and HEADs storage, and needs no sign-in.
    dependencies=[Depends(rate_limit("share_downloads", 30, 60))],
)
def list_share_download_options(
    token: str,
    asset_id: uuid.UUID,
    version_id: Optional[uuid.UUID] = Query(default=None),
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. The files an asset in a share link can be
    downloaded as: the original, then each transcode."""
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)
    if not link.allow_download:
        raise HTTPException(status_code=403, detail="Downloads are not allowed for this share link")
    asset = _get_asset(db, asset_id)
    validate_asset_in_share(db, link, asset)
    media_file = _share_media_file(db, link, asset, version_id)
    choices = download_choices(
        asset.asset_type, media_file,
        allow_original=may_download_original(db, asset, current_user),
    )
    describe_choices(asset.asset_type, media_file, choices)
    return [
        DownloadOption(id=c.id, label=c.label, format=c.format, size_bytes=c.size_bytes)
        for c in choices
    ]


@router.get("/share/{token}/stream/{asset_id}")
def get_share_stream_url(
    token: str,
    asset_id: uuid.UUID,
    version_id: Optional[uuid.UUID] = Query(default=None),
    share_session: Optional[str] = Query(None, alias="share_session"),
    download: bool = Query(default=False),
    # Which file a download serves: an id from GET /share/{token}/downloads/{asset_id}.
    rendition: Optional[str] = Query(default=None, max_length=32),
    # Bulk downloads: the original when the instance allows originals outside a
    # project, else the default. Members included; see original_allowed_for_download.
    prefer_original: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. Returns presigned stream URL for an asset in a share link.

    When the share link enables "Show all versions", `version_id` selects a specific ready
    version; otherwise (or when omitted/invalid) the latest ready version is served.
    """
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    # Enforce allow_download when explicit download is requested
    if download and not link.allow_download:
        raise HTTPException(status_code=403, detail="Downloads are not allowed for this share link")

    asset = _get_asset(db, asset_id)

    # Validate asset belongs to this share
    validate_asset_in_share(db, link, asset)

    media_file = _share_media_file(db, link, asset, version_id)

    choice = None
    if download:
        # The MP4 remuxed from the top rung unless another file was chosen,
        # falling back to the camera master for versions that predate it (see
        # routers/assets.py). The original by name only where the instance
        # lets people outside the project have it.
        choice = pick_or_refuse(
            asset, media_file, rendition,
            allow_original=original_allowed_for_download(
                db, asset, current_user, rendition, prefer_original,
            ),
            prefer_original=prefer_original,
        )
        url = generate_presigned_get_url(
            choice.s3_key,
            download_filename=download_filename(
                asset, media_file, choice,
                # Only the versions the link shows, so a link that hides the
                # history does not give it away in a file name.
                version_in_name(shown_versions(db, link, asset), media_file.version_id),
            ),
            # Not left to the stored type: see NON_MEDIA_CONTENT_TYPE.
            response_content_type=(
                NON_MEDIA_CONTENT_TYPE if asset.asset_type == AssetType.file else None
            ),
        )
    elif asset.asset_type == AssetType.video and media_file.s3_key_processed:
        # Route through /stream/hls so S3 can stay private (#51)
        hls_token = create_hls_token(media_file.s3_key_processed)
        url = f"/stream/hls/master.m3u8?token={hls_token}"
    elif asset.asset_type == AssetType.file:
        # Nothing to play, and the object is never handed out to be opened in
        # a page (see routers/assets.py). The review screen shows the file's
        # name and icon, and a download is the only way to its bytes.
        url = None
    else:
        url = generate_presigned_get_url(media_file.s3_key_processed or media_file.s3_key_raw)

    # Log activity
    activity_action = ShareActivityAction.downloaded if download else ShareActivityAction.viewed_asset
    _log_share_activity(
        db, link.id, activity_action,
        actor_email=current_user.email if current_user else "anonymous",
        actor_name=current_user.name if current_user else None,
        asset_id=asset.id,
        asset_name=asset.name,
        rendition=choice.id if choice else None,
    )

    # Get thumbnail URL
    thumb_url = None
    if media_file.thumbnail_key:
        thumb_url = generate_presigned_get_url(media_file.thumbnail_key)

    return {
        "url": url,
        "asset_type": asset.asset_type.value,
        "name": asset.name,
        "version_id": str(media_file.version_id) if media_file.version_id else None,
        "thumbnail_url": thumb_url,
        "duration_seconds": media_file.duration_seconds,
        # Only for a file that is not media, for its icon and its size line.
        "file_extension": _file_extension(asset, media_file),
        "file_size": media_file.file_size_bytes if asset.asset_type == AssetType.file else None,
    }


@router.get("/share/{token}/thumbnail/{asset_id}")
def get_share_thumbnail_url(
    token: str,
    asset_id: uuid.UUID,
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. Returns presigned thumbnail URL for an asset in a share link.

    The authenticated link creator bypasses the passphrase, matching the other share endpoints.
    """
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    asset = _get_asset(db, asset_id)

    # Validate asset belongs to this share
    validate_asset_in_share(db, link, asset)

    media_file = _get_latest_media_file(db, asset.id)
    if not media_file or not media_file.thumbnail_key:
        raise HTTPException(status_code=404, detail="Thumbnail not found")

    url = generate_presigned_get_url(media_file.thumbnail_key)
    return {"url": url}


@router.get("/share/{token}/assets/{asset_id}/versions", response_model=list[ShareAssetVersionItem])
def get_share_asset_versions(
    token: str,
    asset_id: uuid.UUID,
    share_session: Optional[str] = Query(None, alias="share_session"),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user),
):
    """Public endpoint — optional auth. Lists a shared asset's ready versions for the viewer.

    Only returns multiple versions when the share link enables "Show all versions"; otherwise
    only the latest ready version is exposed to the guest. `is_current` marks the one the
    link opens with: the one set as current, else the newest ready one.
    """
    link = validate_share_link_with_session(db, token, share_session=share_session, current_user=current_user)

    asset = _get_asset(db, asset_id)
    validate_asset_in_share(db, link, asset)

    versions = shown_versions(db, link, asset)
    current = next((v for v in versions if v.id == asset.current_version_id), versions[0] if versions else None)
    fps_by_version: dict[uuid.UUID, Optional[float]] = {}
    if versions:
        for media_file in db.query(MediaFile).filter(
            MediaFile.version_id.in_([v.id for v in versions])
        ).all():
            version_id = getattr(media_file, "version_id", None)
            if version_id is None or version_id in fps_by_version:
                continue
            fps_by_version[version_id] = getattr(media_file, "fps", None)
    return [
        ShareAssetVersionItem.model_validate(v).model_copy(
            update={"is_current": v is current, "fps": fps_by_version.get(v.id)}
        )
        for v in versions
    ]


def shown_versions(db: Session, link: ShareLink, asset: Asset) -> list[AssetVersion]:
    """The versions of `asset` a holder of `link` may see, newest first: every ready
    version when the link has "Show all versions" on, otherwise only the latest
    ready one. The share versions listing and the share verdict routes both go by
    this, so a guest can only judge a version they can open."""
    versions = db.query(AssetVersion).filter(
        AssetVersion.asset_id == asset.id,
        AssetVersion.deleted_at.is_(None),
        AssetVersion.processing_status == ProcessingStatus.ready,
    ).order_by(AssetVersion.version_number.desc()).all()

    if not link.show_versions:
        # Version history hidden — expose only the current ready version: the
        # one set as current, else the newest. `versions` holds exactly the
        # candidates `current_version` would choose from, newest first.
        pinned = [v for v in versions if v.id == asset.current_version_id]
        versions = pinned or versions[:1]

    return versions
