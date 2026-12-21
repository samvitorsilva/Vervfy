"""Persist actual listening time and support idempotent playback checkpoints."""

import sqlalchemy as sa
from alembic import op

revision = "0055_listening_duration"
down_revision = "0054_b2_track_lookup_requires_live_track"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "track_listens",
        sa.Column("listened_seconds", sa.Float(), nullable=True),
    )
    op.create_check_constraint(
        "ck_track_listens_listened_seconds",
        "track_listens",
        "listened_seconds IS NULL OR "
        "(listened_seconds >= 0 AND listened_seconds <= 86400)",
    )


def downgrade():
    raise RuntimeError(
        "0055 is forward-only: dropping measured listening history is unsafe"
    )
