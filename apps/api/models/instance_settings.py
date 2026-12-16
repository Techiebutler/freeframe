import uuid
from datetime import datetime
from sqlalchemy import BigInteger, Boolean, DateTime, SmallInteger, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
try:
    from ..database import Base
except ImportError:
    from database import Base


class InstanceSettings(Base):
    """Single-row table holding instance-wide (deployment-level) settings.

    Singleton: exactly one row, created lazily via get_or_create in the router.
    storage_limit_bytes == 0 means unlimited (matches MAX_UPLOAD_BYTES).
    upload_part_size_bytes == 0 means parts are sized from each file (see part_size_for).
    allow_original_downloads lets people outside a project (share links, public
    projects, direct shares) download originals; members always can.
    allow_non_media_uploads lets people upload files that are not media
    (archives, documents); they are stored and downloaded, never transcoded.
    compression_level is how hard review streams are compressed, 1 (highest
    quality) to 5 (smallest files); see packages.transcoder.base.
    share_link_defaults is what the create dialog starts a new share link on
    (schemas.share.ShareLinkDefaults); NULL means the built-in defaults.
    share_preview_thumbnails lets the link preview of an asset share link show
    the asset's thumbnail rather than the project logo (routers/share.py).
    """
    __tablename__ = "instance_settings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    storage_limit_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    upload_part_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    allow_original_downloads: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    allow_non_media_uploads: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # NULL rather than a server default of 3, and the distinction is the
    # feature: NULL means "nobody has chosen", which keeps
    # TRANSCODER_CRF_OFFSET in charge of an instance configured that way. A
    # default of 3 would write "balanced" into every row on upgrade.
    compression_level: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # NULL until an admin saves defaults, and saving "reset" puts NULL back:
    # the built-in values then come from the schema, not from a copy stored
    # here, so they can never drift from what ShareLinkCreate starts on.
    share_link_defaults: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # On by default: a public link already shows the asset to whoever has it.
    share_preview_thumbnails: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
