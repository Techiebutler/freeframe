from pydantic import BaseModel, Field
import uuid
from datetime import datetime
from typing import Optional
from ..models.asset import AssetType, AssetStatus, ProcessingStatus, FileType
from ..models.activity import NotificationType
from .verdict import VerdictSummary

class MediaFileResponse(BaseModel):
    id: uuid.UUID
    version_id: uuid.UUID
    file_type: FileType
    original_filename: str
    mime_type: str
    file_size_bytes: int
    s3_key_raw: str
    s3_key_processed: Optional[str]
    s3_key_thumbnail: Optional[str]
    width: Optional[int]
    height: Optional[int]
    duration_seconds: Optional[float]
    fps: Optional[float]
    sequence_order: Optional[int]
    model_config = {"from_attributes": True}

class AssetVersionResponse(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    version_number: int
    processing_status: ProcessingStatus
    created_by: uuid.UUID
    created_at: datetime
    # When the upload last moved. Lets a client that only has history to go on
    # tell an upload still running on another device from one that stopped.
    last_activity_at: Optional[datetime] = None
    files: list[MediaFileResponse] = []
    model_config = {"from_attributes": True}

class DeletedVersionResponse(BaseModel):
    """A version deleted on its own that `POST .../restore` can still bring back."""
    id: uuid.UUID
    asset_id: uuid.UUID
    version_number: int
    processing_status: ProcessingStatus
    created_by: uuid.UUID
    created_at: datetime
    deleted_at: datetime
    # When the retention purge may take it: `deleted_at` plus
    # SOFT_DELETE_RETENTION_DAYS. None while the purge is switched off. A time
    # already past means the next purge run removes it; until then it restores.
    restorable_until: Optional[datetime] = None
    model_config = {"from_attributes": True}

class AssetVersionChangeResponse(BaseModel):
    """What deleting or restoring one version answers with.

    The latest version is the highest live number, so taking one out or putting
    one back can change which version the asset shows, share links set to show
    the latest included. `latest_version` is that version afterwards, as
    `AssetResponse.latest_version` reports it.
    """
    latest_version: Optional[AssetVersionResponse] = None

class AssetResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    name: str
    description: Optional[str]
    asset_type: AssetType
    status: AssetStatus
    rating: Optional[int]
    assignee_id: Optional[uuid.UUID]
    folder_id: Optional[uuid.UUID] = None
    due_date: Optional[datetime]
    keywords: Optional[list]
    created_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    latest_version: Optional[AssetVersionResponse] = None
    thumbnail_url: Optional[str] = None
    # Comments on latest_version, as its comment panel shows them (replies too).
    comment_count: int = 0
    # Verdicts on latest_version, team and external alike. Always set on the team's
    # listings (zeros when nobody has judged it, like comment_count); null means a
    # builder did not compute it. Share responses are their own models and never
    # carry it, so a guest cannot read the team's counts.
    verdict_summary: Optional[VerdictSummary] = None
    model_config = {"from_attributes": True}

class AssetUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=255)
    description: Optional[str] = None
    status: Optional[AssetStatus] = None
    rating: Optional[int] = None
    assignee_id: Optional[uuid.UUID] = None
    due_date: Optional[datetime] = None
    keywords: Optional[list] = None

class OriginalSource(BaseModel):
    """The uploaded file itself, offered for direct playback.

    Only the URL is a decision the server makes; whether this browser can play
    the file and whether the connection can carry it are both questions the
    client answers -- browsers differ in what they decode, and a link's speed is
    only knowable from the client's own measurements.

    `bitrate_bps` is the file's average, from its size and duration. None when
    the duration is unknown, in which case the client must not treat the
    original as something the connection has been shown to carry.

    `timeline_offset_seconds` is the measured difference between the HLS
    ladder's clock and the uploaded file's: `ladder_time = original_time +
    offset`. The player uses it to keep a comment on the same frame when it
    swaps sources. `audio_codec` is the first audio stream's codec name, or the
    empty string when the file has no audio.
    """
    url: str
    content_type: str
    size_bytes: int
    duration_seconds: Optional[float] = None
    bitrate_bps: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    timeline_offset_seconds: float = 0.0
    audio_codec: str = ""

class StreamUrlResponse(BaseModel):
    url: str
    asset_type: AssetType
    expires_in: int = 3600
    # The original upload, when this caller may have it. The player plays it
    # directly where the browser can and the measured link can carry it.
    original: Optional[OriginalSource] = None

class DownloadOption(BaseModel):
    """One file a version can be downloaded as: the original, or a transcode."""
    # "original" or "transcode". Passed back as `rendition` on the stream endpoint.
    id: str
    label: str
    format: str
    size_bytes: Optional[int] = None

class NotificationResponse(BaseModel):
    id: uuid.UUID
    type: NotificationType
    asset_id: uuid.UUID
    comment_id: Optional[uuid.UUID] = None
    read: bool
    created_at: datetime
    # Enriched fields
    asset_name: Optional[str] = None
    actor_name: Optional[str] = None
    # The actor is a share-link guest, not an account in the workspace
    actor_is_guest: bool = False
    comment_preview: Optional[str] = None
    project_id: Optional[uuid.UUID] = None
    # What the actor did, for a notification that has one (a verdict: "approved",
    # "changes_requested" or "rejected"). Null on every other type.
    detail: Optional[str] = None
