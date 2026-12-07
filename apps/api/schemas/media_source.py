import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

# A path is checked for what it is by `services.media_source.normalize_relative_path`; this is
# only a ceiling that stops an absurd body being read into memory first.
_PATH_FIELD_MAX = 4096


class WatchedFolderCounts(BaseModel):
    pending: int = 0
    importing: int = 0
    imported: int = 0
    failed: int = 0
    # Of the imported files, those whose video is a copy in FreeFrame's storage rather than a
    # link to the file on the server.
    copied: int = 0


class WatchedFolderCreate(BaseModel):
    path: str = Field(..., max_length=_PATH_FIELD_MAX)
    include_subfolders: bool = False
    enabled: bool = True
    # `link` shows the videos where they lie and stores only their thumbnails; `copy` uploads
    # each original to FreeFrame's storage and transcodes it. Can be switched later.
    storage_mode: Literal["link", "copy"] = "link"


class WatchedFolderUpdate(BaseModel):
    enabled: Optional[bool] = None
    include_subfolders: Optional[bool] = None
    # Switching to `link` also turns the videos the folder already copied into links.
    storage_mode: Optional[Literal["link", "copy"]] = None


class WatchedFolderResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    path: str
    enabled: bool
    include_subfolders: bool
    storage_mode: Literal["link", "copy"] = "link"
    # A problem with the folder right now, in words for its owner; None when all is well.
    error: Optional[str] = None
    last_scan_at: Optional[datetime] = None
    # The newest file that could not be imported, with the reason.
    last_import_error: Optional[str] = None
    # The newest copied video that could not be turned into a link, with the reason.
    kept_copy_reason: Optional[str] = None
    counts: WatchedFolderCounts = Field(default_factory=WatchedFolderCounts)
    created_at: datetime


class WatchedFoldersResponse(BaseModel):
    root_available: bool
    scope_path: Optional[str] = None
    folders: list[WatchedFolderResponse]


class MediaFolderEntry(BaseModel):
    name: str
    path: str


class MediaBrowseResponse(BaseModel):
    path: str
    root_path: str
    parent_path: Optional[str] = None
    entries: list[MediaFolderEntry]
    truncated: bool = False


class MediaScopeUpdate(BaseModel):
    # None, or "", lifts the limit.
    path: Optional[str] = Field(None, max_length=_PATH_FIELD_MAX)


class MediaScopeResponse(BaseModel):
    scope_path: Optional[str] = None
