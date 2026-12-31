"""Keep immutable new editions of the pending review without overwriting the original."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "044_topic_rechecks"
down_revision = "043_telegram_topic_watch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_topic_rechecks",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("anchor_id", sa.Integer, primary_key=True),
        sa.Column("edition", sa.Integer, primary_key=True),
        sa.Column("body", JSONB, nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "anchor_id"],
            ["telegram_topic_watch_findings.workspace_id", "telegram_topic_watch_findings.source_id",
             "telegram_topic_watch_findings.anchor_id"], ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("telegram_topic_rechecks")
