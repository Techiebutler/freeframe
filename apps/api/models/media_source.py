import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String,
    UniqueConstraint, false, func, text, true,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

try:
    from ..database import Base
except ImportError:
    from database import Base


class WatchedFileStatus:
    """Where one file of a watched folder stands. Plain strings in a `String` column, as the
    rest of the importer reads them straight out of SQL.

    pending    seen, not imported yet: still changing, or waiting its turn
    importing  a FreeFrame version exists and its bytes are going to storage
    imported   the version is handed to the transcoder; this row is the memory that stops a
               second import of the same file
    failed     the last attempt failed; retried later with a growing delay
    """
    pending = "pending"
    importing = "importing"
    imported = "imported"
    failed = "failed"
    ALL = (pending, importing, imported, failed)


class StorageMode:
    """What importing a file of a watched folder does with its bytes.

    link  the file stays on the server and is played from there. Only a small thumbnail goes
          to storage, so nothing is stored twice. Needs a video the browser plays as it is.
    copy  the file is uploaded to storage and transcoded, as a browser upload is. Takes any
          video FreeFrame accepts and a copy of every file.
    """
    link = "link"
    copy = "copy"
    ALL = (link, copy)


class WatchedFolder(Base):
    """A folder of the server's media root whose new videos are imported into one project.

    `relative_path` is relative to `MEDIA_SOURCE_ROOT` and is the only form that is ever stored
    or returned: "" is the root itself. A project can hold several, and the same folder can be
    watched by several projects, each of which then gets its own import of the files.

    `storage_mode` decides how the folder's new files are imported. It can be switched: a folder
    switched to `link` also turns the copies it already made into links, file by file, when the
    file on the server is still the one that was copied and a browser plays it as it is; the
    copy in storage is then deleted (`media_import._relink_copies`). A folder switched to `copy`
    copies its new files and leaves the linked ones as they are.

    Removing one deletes the row. The files it already imported stay in the project and in
    `watched_folder_files`, which is what keeps them from being imported a second time.
    """
    __tablename__ = "watched_folders"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    relative_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    include_subfolders: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    storage_mode: Mapped[str] = mapped_column(
        String(8), nullable=False, default=StorageMode.link, server_default=StorageMode.link
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    last_scan_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Why the last scan could not read the folder; cleared by the next one that can.
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    __table_args__ = (
        UniqueConstraint("project_id", "relative_path", name="uq_watched_folders_project_path"),
        CheckConstraint("storage_mode in ('link', 'copy')", name="ck_watched_folders_storage_mode"),
    )


class WatchedFolderFile(Base):
    """One video the importer has seen in a project's watched folders: the import ledger.

    A restart, a retry or a folder that is removed and added back must never import a file
    twice, so the memory of what was imported lives here, per project and path, not on the
    folder. `watched_folder_id` only says which folder last saw the file and goes NULL when it is
    removed. `asset_id` and `version_id` are written in the same transaction that creates the
    version, which is what makes starting an import idempotent: a crash can leave a version
    behind, never one that this row does not point at.

    `size_bytes` and `mtime_ns` are what the file looked like at the last scan, and
    `stable_since` is when the importer first saw it look that way. `fingerprint` is taken once
    the file has been stable and again at the end of the copy to storage; a file that changed in
    between is started over.
    """
    __tablename__ = "watched_folder_files"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    watched_folder_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("watched_folders.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    relative_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mtime_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stable_since: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=WatchedFileStatus.pending,
        server_default=WatchedFileStatus.pending,
    )
    # Both survive the removal of what they point at: an asset the project's members delete
    # later must not make the file import again.
    asset_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    version_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("asset_versions.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    imported_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        # The same content at the same path is one import, whatever its timestamps do.
        UniqueConstraint(
            "project_id", "relative_path", "fingerprint", name="uq_watched_folder_files_content"
        ),
        # One file that is not finished per path: a second scan finds the row it already has.
        Index(
            "uq_watched_folder_files_open", "project_id", "relative_path", unique=True,
            postgresql_where=text("status <> 'imported'"),
        ),
        Index("ix_watched_folder_files_status", "status", "created_at"),
        CheckConstraint(
            "status in ('pending', 'importing', 'imported', 'failed')",
            name="ck_watched_folder_files_status",
        ),
    )


class ProjectMediaScope(Base):
    """The part of the media root one project may use, set by an instance administrator.

    No row means the whole root. With one, a project's owners can browse and watch only this
    folder and what is under it, which is how teams sharing a mount are kept apart.
    """
    __tablename__ = "project_media_scopes"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    relative_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
