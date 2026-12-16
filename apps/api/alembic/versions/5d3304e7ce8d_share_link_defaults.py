"""share link defaults: what the create dialog starts a new link on

Revision ID: 5d3304e7ce8d
Revises: 7c2e9b14d0a3
Create Date: 2026-12-10

Adds `instance_settings.share_link_defaults`, a nullable JSONB column (#704).
NULL means the built-in defaults, which is what every instance has after the
upgrade, so nothing changes until an admin saves defaults.

The downgrade drops the column. Links already created keep the values they
were created with: defaults are copied into a link, never referenced.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '5d3304e7ce8d'
down_revision: Union[str, Sequence[str], None] = '7c2e9b14d0a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'instance_settings',
        sa.Column('share_link_defaults', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('instance_settings', 'share_link_defaults')
