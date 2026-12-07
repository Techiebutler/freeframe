"""add watched folders

Revision ID: 4be1d2a7c093
Revises: f236700f0707
Create Date: 2026-12-01 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4be1d2a7c093'
down_revision: Union[str, Sequence[str], None] = 'f236700f0707'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "watched_folders",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("relative_path", sa.String(length=1024), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("include_subfolders", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_scan_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("project_id", "relative_path", name="uq_watched_folders_project_path"),
    )
    op.create_index("ix_watched_folders_project_id", "watched_folders", ["project_id"])

    op.create_table(
        "watched_folder_files",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("watched_folder_id", sa.UUID(), nullable=True),
        sa.Column("relative_path", sa.String(length=1024), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mtime_ns", sa.BigInteger(), nullable=False),
        sa.Column("stable_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("asset_id", sa.UUID(), nullable=True),
        sa.Column("version_id", sa.UUID(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["watched_folder_id"], ["watched_folders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["asset_id"], ["assets.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["version_id"], ["asset_versions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id", "relative_path", "fingerprint", name="uq_watched_folder_files_content"
        ),
        sa.CheckConstraint(
            "status in ('pending', 'importing', 'imported', 'failed')",
            name="ck_watched_folder_files_status",
        ),
    )
    op.create_index("ix_watched_folder_files_project_id", "watched_folder_files", ["project_id"])
    op.create_index(
        "ix_watched_folder_files_watched_folder_id", "watched_folder_files", ["watched_folder_id"]
    )
    # The two links that SET NULL when an asset or a version is purged: without an index each
    # purged row would scan the whole ledger.
    op.create_index("ix_watched_folder_files_asset_id", "watched_folder_files", ["asset_id"])
    op.create_index("ix_watched_folder_files_version_id", "watched_folder_files", ["version_id"])
    op.create_index(
        "ix_watched_folder_files_status", "watched_folder_files", ["status", "created_at"]
    )
    op.create_index(
        "uq_watched_folder_files_open",
        "watched_folder_files",
        ["project_id", "relative_path"],
        unique=True,
        postgresql_where=sa.text("status <> 'imported'"),
    )

    op.create_table(
        "project_media_scopes",
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("relative_path", sa.String(length=1024), nullable=False),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("project_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("project_media_scopes")
    op.drop_index("uq_watched_folder_files_open", table_name="watched_folder_files")
    op.drop_index("ix_watched_folder_files_status", table_name="watched_folder_files")
    op.drop_index("ix_watched_folder_files_version_id", table_name="watched_folder_files")
    op.drop_index("ix_watched_folder_files_asset_id", table_name="watched_folder_files")
    op.drop_index("ix_watched_folder_files_watched_folder_id", table_name="watched_folder_files")
    op.drop_index("ix_watched_folder_files_project_id", table_name="watched_folder_files")
    op.drop_table("watched_folder_files")
    op.drop_index("ix_watched_folders_project_id", table_name="watched_folders")
    op.drop_table("watched_folders")
