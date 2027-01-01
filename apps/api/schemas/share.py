from pydantic import BaseModel, Field, field_validator
import uuid
from datetime import datetime
from typing import Optional, Literal
from ..models.share import SharePermission, ShareVisibility


# A link's password is kept twice: a bcrypt hash that guests are checked against,
# and an encrypted copy so the settings panel can show it to the link's managers.
# The copy grows with the password and has to fit share_links.password_encrypted
# (String(512)), which holds about 319 bytes of password. The limit counts UTF-8
# bytes, not characters, since that is what the column fills up with.
SHARE_PASSWORD_MAX_BYTES = 128
# Verifying only reads the hash, and links made before the limit can hold longer
# passwords, so verify gets a looser bound that still refuses absurd bodies.
SHARE_VERIFY_PASSWORD_MAX_BYTES = 1024


def _bounded_password(value: Optional[str], limit: int) -> Optional[str]:
    # The message must not quote the value: it is returned in the 422 body.
    if value is not None and len(value.encode("utf-8")) > limit:
        raise ValueError(f"Password must be at most {limit} bytes")
    return value


class ShareLinkAppearance(BaseModel):
    layout: Literal["grid", "list"] = "grid"
    theme: Literal["dark", "light"] = "dark"
    accent_color: Optional[str] = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    open_in_viewer: bool = True
    sort_by: Literal["name", "created_at", "file_size"] = "created_at"
    card_size: Literal["s", "m", "l"] = "m"
    aspect_ratio: Literal["landscape", "square", "portrait"] = "landscape"
    thumbnail_scale: Literal["fit", "fill"] = "fill"
    show_card_info: bool = True


class ShareLinkDefaultsAppearance(BaseModel):
    """The part of a link's appearance an instance can preset (#704).

    Everything a link's Appearance holds except the accent colour: a colour
    stamped into every new link would override each project's own branding
    colour, and the instance branding colour already covers "the same colour
    everywhere", since a link without an accent of its own falls back to it.
    """
    layout: Literal["grid", "list"] = "grid"
    theme: Literal["dark", "light"] = "dark"
    open_in_viewer: bool = True
    sort_by: Literal["name", "created_at", "file_size"] = "created_at"
    card_size: Literal["s", "m", "l"] = "m"
    aspect_ratio: Literal["landscape", "square", "portrait"] = "landscape"
    thumbnail_scale: Literal["fit", "fill"] = "fill"
    show_card_info: bool = True


# The longest expiry a default can ask for, ten years: past that a number of
# days is almost certainly a typo, and "no expiry" is its own choice.
SHARE_DEFAULT_MAX_EXPIRY_DAYS = 3650


class ShareLinkDefaults(BaseModel):
    """What the create dialog starts a new share link on (#704).

    Every field defaults to the built-in value a link started on before
    defaults existed (see ShareLinkCreate), so an instance that never sets them
    behaves exactly as before. They are copied into a link when it is created;
    changing them later leaves existing links alone. A password is never a
    default, and neither is the watermark while the switch has no effect
    (#705).
    """
    permission: SharePermission = SharePermission.comment
    allow_download: bool = False
    # Days after the link is created; null means no expiry.
    expires_in_days: Optional[int] = Field(
        default=None, ge=1, le=SHARE_DEFAULT_MAX_EXPIRY_DAYS
    )
    appearance: ShareLinkDefaultsAppearance = ShareLinkDefaultsAppearance()


class ShareLinkCreate(BaseModel):
    # Commenting is the core loop of a review link: a viewer who cannot comment
    # needs a deliberately read-only link, which is the niche case rather than the
    # default. Downloads stay off, because commenting affects what happens inside
    # the review page while downloading pulls the original out of it, and a share
    # link is the most exposed surface there is (anyone with the URL, no auth).
    # Whoever needs downloads flips one toggle. (#266)
    permission: SharePermission = SharePermission.comment
    visibility: str = "public"
    expires_at: Optional[datetime] = None
    password: Optional[str] = None
    allow_download: bool = False
    title: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    show_versions: bool = True
    show_watermark: bool = False
    appearance: ShareLinkAppearance = ShareLinkAppearance()

    @field_validator("password")
    @classmethod
    def _password_size(cls, v: Optional[str]) -> Optional[str]:
        return _bounded_password(v, SHARE_PASSWORD_MAX_BYTES)


class MultiShareCreate(BaseModel):
    asset_ids: list[uuid.UUID] = []
    folder_ids: list[uuid.UUID] = []
    title: Optional[str] = Field(default=None, max_length=255)
    # Same default as ShareLinkCreate; see the note there. (#266)
    permission: SharePermission = SharePermission.comment
    visibility: str = "public"
    expires_at: Optional[datetime] = None
    password: Optional[str] = None
    allow_download: bool = False
    show_versions: bool = True
    show_watermark: bool = False
    appearance: ShareLinkAppearance = ShareLinkAppearance()

    @field_validator("password")
    @classmethod
    def _password_size(cls, v: Optional[str]) -> Optional[str]:
        return _bounded_password(v, SHARE_PASSWORD_MAX_BYTES)


class ShareLinkResponse(BaseModel):
    id: uuid.UUID
    asset_id: Optional[uuid.UUID] = None
    folder_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    token: str
    short_code: Optional[str] = None
    title: str
    description: Optional[str] = None
    is_enabled: bool
    permission: SharePermission
    visibility: str = "public"
    allow_download: bool
    show_versions: bool
    show_watermark: bool
    appearance: dict
    expires_at: Optional[datetime] = None
    created_at: datetime
    has_password: bool = False
    # The link's password, set only for callers who manage the link (editor or
    # owner); everyone else gets None and reads has_password.
    password_value: Optional[str] = None
    model_config = {"from_attributes": True}


class ShareBranding(BaseModel):
    """The project's branding, as a share page shows it. A null field means
    the page falls back to the instance's own (logo, accent) or shows none."""
    logo_url: Optional[str] = None  # loadable link: the cover or the uploaded logo
    primary_color: Optional[str] = None
    custom_footer: Optional[str] = None


class ShareLinkValidateResponse(BaseModel):
    asset_id: Optional[uuid.UUID] = None
    folder_id: Optional[uuid.UUID] = None
    project_id: Optional[uuid.UUID] = None
    folder_name: Optional[str] = None
    project_name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    permission: SharePermission = SharePermission.view
    allow_download: bool = False
    show_versions: bool = True
    show_watermark: bool = False
    appearance: Optional[dict] = None
    visibility: str = "public"
    requires_password: bool
    requires_auth: bool = False  # True when visibility=secure and user not authenticated
    created_by_name: Optional[str] = None
    viewer_name: Optional[str] = None  # Logged-in user's name (if authenticated)
    viewer_email: Optional[str] = None  # Logged-in user's email (if authenticated)
    viewer_avatar_url: Optional[str] = None  # Logged-in user's picture, already signed
    viewer_avatar_color: Optional[str] = None  # Logged-in user's circle colour
    asset: Optional[dict] = None  # Full asset details for asset shares
    branding: Optional[ShareBranding] = None  # Set on every full response, for every link type
    share_session: Optional[str] = None  # Session token for password-protected links
    # What GET /share/{token}/preview-image redirects to: the asset's
    # thumbnail, the project logo, or nothing (404). Read by the share page's
    # link-preview tags.
    preview_image: Optional[Literal["thumbnail", "logo"]] = None


class ShareVerifyRequest(BaseModel):
    """Body for POST /share/{token}/verify.

    Carries the share-link password in the request body instead of as a
    query string parameter so it isn't logged in nginx access logs,
    browser history, Referer headers, or proxy/tunnel logs.
    """
    password: str
    log_open: bool = False

    @field_validator("password")
    @classmethod
    def _password_size(cls, v: str) -> str:
        return _bounded_password(v, SHARE_VERIFY_PASSWORD_MAX_BYTES)


class ShareLinkUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    permission: Optional[SharePermission] = None
    visibility: Optional[str] = None
    is_enabled: Optional[bool] = None
    show_versions: Optional[bool] = None
    show_watermark: Optional[bool] = None
    appearance: Optional[ShareLinkAppearance] = None
    password: Optional[str] = None
    expires_at: Optional[datetime] = None
    allow_download: Optional[bool] = None

    @field_validator("password")
    @classmethod
    def _password_size(cls, v: Optional[str]) -> Optional[str]:
        return _bounded_password(v, SHARE_PASSWORD_MAX_BYTES)


class ShareLinkListItem(BaseModel):
    id: uuid.UUID
    token: str
    short_code: Optional[str] = None
    title: str
    description: Optional[str] = None
    is_enabled: bool
    permission: SharePermission
    share_type: str
    target_name: str
    view_count: int = 0
    last_viewed_at: Optional[datetime] = None
    created_at: datetime
    expires_at: Optional[datetime] = None
    # True once expires_at has passed: the share page no longer opens the link.
    is_expired: bool = False
    # Set only when the list is asked about one asset (`?asset_id=`): "direct" when the
    # link is that asset or lists it, "indirect" when it shows it through a folder or the
    # whole project, None when it does not show it.
    contains_asset: Optional[Literal["direct", "indirect"]] = None
    model_config = {"from_attributes": True}


class ShareLinkActivityResponse(BaseModel):
    id: uuid.UUID
    share_link_id: uuid.UUID
    action: str
    actor_email: str
    actor_name: Optional[str] = None
    asset_id: Optional[uuid.UUID] = None
    asset_name: Optional[str] = None
    # For a download: "original" or "transcode". None for older rows.
    rendition: Optional[str] = None
    created_at: datetime
    model_config = {"from_attributes": True}


class FolderShareAssetItem(BaseModel):
    id: uuid.UUID
    name: str
    asset_type: str
    thumbnail_url: Optional[str] = None
    file_size: Optional[int] = None
    duration_seconds: Optional[float] = None
    # Only for a file that is not media: its extension without the dot, lower
    # case ("zip"), for the icon. The rest of the file's name is not sent.
    file_extension: Optional[str] = None
    comment_count: int = 0
    version_count: int = 1
    created_by_name: Optional[str] = None
    created_at: datetime


class FolderShareSubfolder(BaseModel):
    id: uuid.UUID
    name: str
    item_count: int = 0
    thumbnail_urls: list[str] = []


class FolderShareAssetsResponse(BaseModel):
    assets: list[FolderShareAssetItem]
    subfolders: list[FolderShareSubfolder]
    total: int
    page: int
    per_page: int


class ShareAssetVersionItem(BaseModel):
    """A ready version of a shared asset, exposed to guests on the public share player."""
    id: uuid.UUID
    version_number: int
    processing_status: str
    created_at: datetime
    # The version the link opens with: the one set as current, else the newest.
    is_current: bool = False
    # Frame rate recorded for this version, so a guest's timecode can count at
    # the same rate as the review page. None when the version has no file or
    # the file has no recorded frame rate.
    fps: Optional[float] = None
    model_config = {"from_attributes": True}


class DirectShareCreate(BaseModel):
    permission: SharePermission = SharePermission.view
    user_id: Optional[uuid.UUID] = None
    team_id: Optional[uuid.UUID] = None
    email: Optional[str] = None  # Alternative to user_id — invite by email
    share_token: Optional[str] = None  # If sharing from a share link context, include token for email link


class DirectShareResponse(BaseModel):
    id: uuid.UUID
    asset_id: Optional[uuid.UUID] = None
    folder_id: Optional[uuid.UUID] = None
    shared_with_user_id: Optional[uuid.UUID]
    shared_with_team_id: Optional[uuid.UUID]
    permission: SharePermission
    created_at: datetime
    model_config = {"from_attributes": True}
