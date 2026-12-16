"""custom video thumbnail: a thumbnail chosen per version

Revision ID: 7c2e9b14d0a3
Revises: d4a8e1c6b372
Create Date: 2026-12-10

Adds `media_files.s3_key_thumbnail_custom` (#703), the thumbnail someone chose
for a version: a frame of the original or an uploaded image. NULL means the
generated thumbnail, which is every row after the upgrade.

The downgrade drops the column. The chosen pictures stay in storage under each
version's output prefix and go with the version when it is purged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '7c2e9b14d0a3'
down_revision: Union[str, Sequence[str], None] = 'd4a8e1c6b372'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'media_files',
        sa.Column('s3_key_thumbnail_custom', sa.String(length=1000), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('media_files', 's3_key_thumbnail_custom')
