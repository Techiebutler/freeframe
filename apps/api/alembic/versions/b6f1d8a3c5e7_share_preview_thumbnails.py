"""share preview thumbnails: whether a link preview may show the asset

Revision ID: b6f1d8a3c5e7
Revises: 5d3304e7ce8d
Create Date: 2026-12-16

Adds `instance_settings.share_preview_thumbnails` (#463, #506). When it is on,
the preview a chat app or social site builds for an asset share link shows that
asset's thumbnail instead of the project logo. On by default: a public link
already shows the asset to anyone who has it, and the admin can turn it off,
for instance when a frame must not reach a chat provider's preview cache.

The downgrade drops the column, and previews go back to the project logo.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b6f1d8a3c5e7'
down_revision: Union[str, Sequence[str], None] = '5d3304e7ce8d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column(
            'share_preview_thumbnails', sa.Boolean(), nullable=False,
            server_default=sa.text('true'),
        ),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'share_preview_thumbnails')
