"""add the original's timeline and audio codec to media_files

Direct playback of the uploaded file needs two facts the existing rows do not
hold. The HLS ladder is rebased to zero, while the original keeps its container
start time and audio priming, so the player needs the measured offset between
the two clocks before it can keep a comment on the same frame when it swaps
files. It also needs the audio codec: a video-only decode probe passes an AC-3
master that then plays silent in Chrome.

Both columns are nullable with no default and no data backfill. NULL means "not
measured", which is true of every row transcoded before this revision, and
`original_stream_source` withholds direct playback when either is NULL. That is
the safe direction: those versions keep the ladder they already have, and the
next transcode of a version fills them in. A backfill would have to probe the
raw master and the first HLS segment of every existing version, which is a
worker job of its own rather than something a schema migration should do.

Revision ID: b7d3f1a9c2e4
Revises: f236700f0707
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7d3f1a9c2e4'
down_revision: Union[str, Sequence[str], None] = 'f236700f0707'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'media_files',
        sa.Column('timeline_offset_seconds', sa.Float(), nullable=True),
    )
    op.add_column(
        'media_files',
        sa.Column('audio_codec', sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('media_files', 'audio_codec')
    op.drop_column('media_files', 'timeline_offset_seconds')
