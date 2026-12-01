"""Preserve event occurrence separately from batch persistence time."""

from alembic import op
import sqlalchemy as sa

revision = "f2b6d8a40c17"
down_revision = "e3b7a9d20c64"
branch_labels = None
depends_on = None


def upgrade():
    # Old events have no known occurrence time; do not invent one from created_at.
    op.add_column("agent_trace_events", sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("agent_trace_events", "occurred_at")
