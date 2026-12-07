"""link watched files without copying them

Revision ID: 5d2e8b6f1a47
Revises: 4be1d2a7c093
Create Date: 2026-12-02 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5d2e8b6f1a47'
down_revision: Union[str, Sequence[str], None] = '4be1d2a7c093'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Folders that already exist imported by copy; the ones added from now on link by default.
    op.add_column(
        "watched_folders",
        sa.Column("storage_mode", sa.String(length=8), server_default="copy", nullable=False),
    )
    op.alter_column("watched_folders", "storage_mode", server_default="link")
    op.create_check_constraint(
        "ck_watched_folders_storage_mode", "watched_folders", "storage_mode in ('link', 'copy')"
    )

    # A linked file is played from the media root and has no object of its own in storage, so
    # `s3_key_raw` can be empty as long as `linked_path` says where the file is.
    op.add_column("media_files", sa.Column("linked_path", sa.String(length=1024), nullable=True))
    op.alter_column("media_files", "s3_key_raw", existing_type=sa.String(length=1000), nullable=True)
    op.create_check_constraint(
        "ck_media_files_has_a_source", "media_files", "s3_key_raw IS NOT NULL OR linked_path IS NOT NULL"
    )


def downgrade() -> None:
    """Downgrade schema."""
    linked = op.get_bind().execute(
        sa.text("SELECT count(*) FROM media_files WHERE s3_key_raw IS NULL")
    ).scalar()
    if linked:
        raise RuntimeError(
            f"{linked} media file(s) are linked to the media root and have no stored original. "
            "Delete them, or import them again by copy, before downgrading."
        )
    op.drop_constraint("ck_media_files_has_a_source", "media_files", type_="check")
    op.alter_column("media_files", "s3_key_raw", existing_type=sa.String(length=1000), nullable=False)
    op.drop_column("media_files", "linked_path")
    op.drop_constraint("ck_watched_folders_storage_mode", "watched_folders", type_="check")
    op.drop_column("watched_folders", "storage_mode")
