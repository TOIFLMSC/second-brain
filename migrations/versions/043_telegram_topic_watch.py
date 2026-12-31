"""Store one opted-in topic's message cursor, local inbox and grounded findings."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "043_telegram_topic_watch"
down_revision = "042_codex_project_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_topic_watches",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("reader_id", sa.BigInteger, nullable=False),
        sa.Column("through_id", sa.Integer, nullable=False),
        sa.Column("pending_upper", sa.Integer),
        sa.Column("page_before", sa.Integer),
        sa.Column("history_ready", sa.Boolean, nullable=False),
        sa.Column("analyzed_through", sa.Integer, nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("analysis_state", sa.String(24), nullable=False),
        sa.Column("budget_day", sa.Date),
        sa.Column("requests_today", sa.Integer, nullable=False),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["workspace_id", "source_id"],
                                ["capture_cursors.workspace_id", "capture_cursors.source_id"], ondelete="CASCADE"),
    )
    op.create_table(
        "telegram_topic_watch_messages",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("message_id", sa.Integer, primary_key=True),
        sa.Column("body", JSONB, nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id"],
                                ["telegram_topic_watches.workspace_id", "telegram_topic_watches.source_id"],
                                ondelete="CASCADE"),
    )
    op.create_table(
        "telegram_topic_watch_findings",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("anchor_id", sa.Integer, primary_key=True),
        sa.Column("body", JSONB, nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("feedback", sa.String(2000)),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                                ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                                 "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )


def downgrade() -> None:
    op.drop_table("telegram_topic_watch_findings")
    op.drop_table("telegram_topic_watch_messages")
    op.drop_table("telegram_topic_watches")
