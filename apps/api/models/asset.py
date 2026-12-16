import uuid
from datetime import datetime
from enum import Enum as PyEnum
from typing import Optional
from sqlalchemy import String, Text, Enum, DateTime, ForeignKey, Integer, BigInteger, Float, func, UniqueConstraint, Index, text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column
try:
    from ..database import Base
except ImportError:
    from database import Base

class AssetType(str, PyEnum):
    image = "image"
    image_carousel = "image_carousel"
    audio = "audio"
    video = "video"
    # Anything that is not media: an archive, a document, a project file. It is
    # stored and downloaded as it was uploaded. Nothing transcodes it, so it
    # has no stream, no thumbnail and no processed output.
    file = "file"

class AssetStatus(str, PyEnum):
    draft = "draft"
    in_review = "in_review"
    approved = "approved"
    rejected = "rejected"
    archived = "archived"

class ProcessingStatus(str, PyEnum):
    uploading = "uploading"
    processing = "processing"
    ready = "ready"
    failed = "failed"

class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(2000), nullable=True)
    asset_type: Mapped[AssetType] = mapped_column(Enum(AssetType), nullable=False)
    status: Mapped[AssetStatus] = mapped_column(Enum(AssetStatus), default=AssetStatus.draft)
    rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    assignee_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True)
    folder_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), ForeignKey("folders.id"), nullable=True, index=True)
    due_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    keywords: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True, default=list)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The highest version number this asset has ever handed out. Numbering comes
    # from here rather than from the version rows, so a number stays burned once
    # the retention purge has hard-deleted its version: "v2" in a comment export
    # or a share URL names one cut for the life of the asset. Only
    # `services.versions.next_version_number` writes it.
    last_version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The version an editor set as current (PUT /assets/{id}/current-version),
    # or NULL for the default: the newest one. Everything that resolves "the
    # latest version" goes through `services.versions.current_version`, which
    # reads this. Only ever a version of this asset that was ready when set.
    # Cleared when that version is deleted, and when a newer version becomes
    # ready, so a new upload takes over (`services.versions.newer_version_ready`).
    # `use_alter`: the two tables point at each other.
    current_version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("asset_versions.id", ondelete="SET NULL", use_alter=True,
                   name="fk_assets_current_version_id"),
        nullable=True,
    )

    __table_args__ = (
        Index("ix_assets_project_folder_deleted", "project_id", "folder_id", "deleted_at"),
        # Every hard delete of a version makes Postgres look for assets naming
        # it (`ON DELETE SET NULL`), and the purge deletes them one at a time.
        # Partial: almost every asset has no version set.
        Index(
            "ix_assets_current_version_id", "current_version_id",
            postgresql_where=text("current_version_id IS NOT NULL"),
        ),
    )

class AssetVersion(Base):
    __tablename__ = "asset_versions"
    __table_args__ = (UniqueConstraint("asset_id", "version_number", name="uq_asset_versions_asset_version"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    asset_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("assets.id"), nullable=False, index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    processing_status: Mapped[ProcessingStatus] = mapped_column(Enum(ProcessingStatus), default=ProcessingStatus.uploading)
    # The S3 multipart upload backing this version while it is being uploaded.
    # NULL for rows created before this was recorded -- treat NULL as "unknown",
    # never as "no upload exists". It is never cleared, so a non-NULL value says
    # nothing about whether the upload completed.
    #
    # Text, not a bounded varchar: S3 documents no maximum length for an UploadId
    # and backends differ widely. Cloudflare R2's are 343 characters, which did
    # not fit the String(255) this started as (#637). Do not narrow it.
    upload_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Last time a part was signed for this upload. The reaper ages uploads by
    # this rather than by created_at, so a transfer slower than the window is not
    # aborted while it is still making progress.
    last_activity_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The part size this upload was started with, pinned so a resume cannot use a
    # different one. R2 requires every non-final part to be exactly the same size,
    # and a release that changed the client's constant would otherwise leave an
    # in-flight upload with part numbers that no longer map to the same byte
    # ranges. NULL means the row predates this being recorded; callers derive the
    # size from the parts already held rather than assuming today's constant.
    chunk_size_bytes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

class FileType(str, PyEnum):
    image = "image"
    audio = "audio"
    video = "video"
    # The one file of an `AssetType.file` asset. See there.
    file = "file"

class MediaFile(Base):
    """The one file a version is made of.

    One row per version, enforced by `uq_media_files_version_id`. Every write
    path has only ever created one (`routers/upload.py`, `routers/assets.py`),
    and `derived_size_bytes` below depends on it: the bytes it holds are
    measured for the *version's* output prefix, so a second row on the same
    version would make the storage overview count that prefix twice. If a
    version ever has to hold several files, that total belongs on
    `asset_versions` first; the constraint is there to make this a decision
    rather than a silently wrong figure.
    """
    __tablename__ = "media_files"
    __table_args__ = (
        UniqueConstraint("version_id", name="uq_media_files_version_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("asset_versions.id"), nullable=False, index=True)
    file_type: Mapped[FileType] = mapped_column(Enum(FileType), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(500), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    s3_key_raw: Mapped[str] = mapped_column(String(1000), nullable=False)
    s3_key_processed: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    # The single downloadable file for a video: one MP4 remuxed from the top HLS
    # rung. NULL for every version transcoded before this existed, for any
    # transcode where the remux failed, and for audio and stills (whose
    # `s3_key_processed` is already a single object). Treat NULL as "fall back to
    # the raw master", never as "this version has no download".
    s3_key_download: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    s3_key_thumbnail: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    # A thumbnail someone chose for this version (#703): a frame of the
    # original or an uploaded image. Kept beside the generated one rather than
    # over it, so "Reset to automatic" is instant and reprocessing the version,
    # which rewrites `s3_key_thumbnail`, leaves the choice alone. Read the one
    # to show through `thumbnail_key`, never this column or the generated one.
    s3_key_thumbnail_custom: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    # Bytes of everything the transcode produced for this version: the HLS
    # renditions under `s3_key_processed`, the single-file MP4/MP3/WebP, the
    # poster thumbnail and the audio waveform. Measured once, by listing the
    # version's output prefix when the job finishes, because the alternative is
    # a bucket listing on every page view of the storage overview.
    #
    # NULL means "not measured", never "nothing derived": every row written
    # before this column existed is NULL until the backfill task
    # (`backfill_media_derived_size`) has summed its prefix, and the overview
    # reports those rows as unmeasured rather than as zero.
    derived_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    width: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    height: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sequence_order: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def thumbnail_key(self) -> Optional[str]:
        """The thumbnail to show: the one someone chose, else the generated one.

        For audio, `s3_key_thumbnail` holds the waveform JSON and nothing sets a
        chosen thumbnail, so this is the waveform there, as before.
        """
        return self.s3_key_thumbnail_custom or self.s3_key_thumbnail

    @property
    def has_custom_thumbnail(self) -> bool:
        return bool(self.s3_key_thumbnail_custom)

class CarouselItem(Base):
    __tablename__ = "carousel_items"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    version_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("asset_versions.id"), nullable=False)
    media_file_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("media_files.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
