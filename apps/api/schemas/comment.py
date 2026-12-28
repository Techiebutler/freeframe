from pydantic import BaseModel, Field, field_validator, model_validator
import uuid
from datetime import datetime
from typing import Annotated, Optional
from ..models.comment import CommentVisibility
from ..services.avatar_keys import sign_avatar

# About 31 years. No clip is that long, and a frame count of it is still an
# ordinary number, which one of 1e308 seconds is not.
MAX_TIMECODE_SECONDS = 1e9

# Infinity and NaN are floats to Pydantic but neither JSON nor a frame number: a
# stored one failed the share listing and every export for all other comments.
Timecode = Annotated[float, Field(ge=0, le=MAX_TIMECODE_SECONDS, allow_inf_nan=False)]


def usable_timecode(seconds: Optional[float]) -> Optional[float]:
    """`seconds` if a comment could be saved with it today, else None. For rows
    stored before `Timecode` was checked. NaN fails both comparisons."""
    if seconds is not None and 0 <= seconds <= MAX_TIMECODE_SECONDS:
        return seconds
    return None

# A Fabric.js canvas is about 5 levels deep. Pydantic stops writing JSON at about
# 250, after the comment is committed, and the comment listings then fail with it.
MAX_DRAWING_DEPTH = 64


def usable_drawing(drawing: dict) -> bool:
    """Whether `drawing` nests no deeper than MAX_DRAWING_DEPTH, itself included."""
    level = [drawing]
    for _ in range(MAX_DRAWING_DEPTH):
        level = [
            child
            for value in level
            for child in (value.values() if isinstance(value, dict) else value)
            if isinstance(child, (dict, list))
        ]
        if not level:
            return True
    return False


class AnnotationData(BaseModel):
    drawing_data: dict  # Fabric.js canvas JSON
    frame_number: Optional[int] = None
    carousel_position: Optional[int] = None

    @field_validator("drawing_data")
    @classmethod
    def refuse_a_drawing_nested_too_deep(cls, v: dict) -> dict:
        if not usable_drawing(v):
            raise ValueError("drawing_data is nested too deep")
        return v

class CommentCreate(BaseModel):
    version_id: uuid.UUID
    parent_id: Optional[uuid.UUID] = None
    timecode_start: Optional[Timecode] = None
    timecode_end: Optional[Timecode] = None
    body: str
    visibility: Optional[str] = "public"  # "public" or "internal"
    annotation: Optional[AnnotationData] = None
    mention_user_ids: list[uuid.UUID] = []  # Explicit mention IDs from frontend

class GuestCommentCreate(BaseModel):
    asset_id: Optional[uuid.UUID] = None  # Required for folder/project shares
    version_id: Optional[uuid.UUID] = None  # Auto-resolved if not provided
    parent_id: Optional[uuid.UUID] = None
    timecode_start: Optional[Timecode] = None
    timecode_end: Optional[Timecode] = None
    body: str
    # "internal" is accepted only from a signed-in caller who can open the asset.
    visibility: CommentVisibility = CommentVisibility.public
    annotation: Optional[AnnotationData] = None
    guest_email: Optional[str] = Field(default=None, max_length=255)  # Not needed if user is logged in
    guest_name: Optional[str] = Field(default=None, max_length=255)

class CommentUpdate(BaseModel):
    body: str

class AnnotationResponse(BaseModel):
    id: uuid.UUID
    comment_id: uuid.UUID
    drawing_data: dict
    frame_number: Optional[int]
    carousel_position: Optional[int]
    model_config = {"from_attributes": True}

# ── Attachments ────────────────────────────────────────────────────────────────

class AttachmentUploadRequest(BaseModel):
    # Bounded because file_name is stored verbatim as original_filename and
    # later echoed into a Content-Disposition header on the download URL.
    file_name: str = Field(min_length=1, max_length=255)
    file_size: int
    content_type: str = Field(max_length=255)

class AttachmentUploadResponse(BaseModel):
    upload_url: str
    attachment_id: uuid.UUID
    key: str

class AttachmentResponse(BaseModel):
    id: uuid.UUID
    file_name: str
    file_size: int
    content_type: str
    url: str  # presigned S3 GET URL, generated at response time

# ── Reactions ──────────────────────────────────────────────────────────────────

class ReactionCreate(BaseModel):
    emoji: str

    @field_validator("emoji")
    @classmethod
    def emoji_max_length(cls, v: str) -> str:
        if len(v) > 10:
            raise ValueError("emoji must be at most 10 characters")
        return v

class ReactionResponse(BaseModel):
    emoji: str
    count: int
    reacted: bool  # whether the current user has reacted with this emoji

# ── Author info ────────────────────────────────────────────────────────────────

class AuthorInfo(BaseModel):
    id: uuid.UUID
    name: str
    avatar_url: Optional[str] = None
    avatar_color: Optional[str] = None

    @model_validator(mode="after")
    def resolve_avatar_url(self) -> "AuthorInfo":
        # Same rule as UserResponse: sign only this author's own uploaded
        # avatar, and show anything else as no avatar.
        self.avatar_url = sign_avatar(self.id, self.avatar_url)
        return self

class GuestAuthorInfo(BaseModel):
    id: uuid.UUID
    name: str
    # Only on routes gated on asset access. A share link's own responses leave it
    # out: everyone holding the link would read every guest's address.
    email: Optional[str] = None

# ── Comments ───────────────────────────────────────────────────────────────────

class CommentResponse(BaseModel):
    id: uuid.UUID
    asset_id: uuid.UUID
    version_id: uuid.UUID
    parent_id: Optional[uuid.UUID]
    author_id: Optional[uuid.UUID]
    guest_author_id: Optional[uuid.UUID]
    timecode_start: Optional[float]
    timecode_end: Optional[float]
    body: str
    resolved: bool
    visibility: str = "public"
    created_at: datetime
    updated_at: datetime
    author: Optional[AuthorInfo] = None
    guest_author: Optional[GuestAuthorInfo] = None
    annotation: Optional[AnnotationResponse] = None
    replies: list["CommentResponse"] = []
    attachments: list[AttachmentResponse] = []
    reactions: list[ReactionResponse] = []
    model_config = {"from_attributes": True}

    @field_validator("timecode_start", "timecode_end")
    @classmethod
    def drop_unusable_timecode(cls, v: Optional[float]) -> Optional[float]:
        return usable_timecode(v)

CommentResponse.model_rebuild()
