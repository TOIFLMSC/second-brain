"""Store Dot reviewer verdicts independently of owner choices."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "051_dot_reviews"
down_revision = "050_return_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dot_reviews",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("family", sa.Uuid(), primary_key=True),
        sa.Column("revision", sa.String(64), primary_key=True),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_id", sa.Integer(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                                ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                                 "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("dot_reviews")
