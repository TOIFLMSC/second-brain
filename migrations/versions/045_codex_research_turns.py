"""Log the receipt of each Codex submission independently of API requests."""
import sqlalchemy as sa
from alembic import op

revision = "045_codex_research_turns"
down_revision = "044_topic_rechecks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "codex_research_turns",
        sa.Column("thread_id", sa.Uuid, primary_key=True),
        sa.Column("workspace_id", sa.Uuid, nullable=False),
        sa.Column("source_id", sa.Uuid, nullable=False),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("anchor_id", sa.Integer, nullable=False),
        sa.Column("edition", sa.Integer, nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("project_id", sa.Uuid),
        sa.Column("budget_day", sa.Date, nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "anchor_id"],
            ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
             "telegram_topic_watch_messages.message_id"], ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "source_id", "generation", "anchor_id", "edition", "attempt", "project_id"),
    )
    op.create_index("ix_codex_research_day", "codex_research_turns", ["workspace_id", "budget_day"])


def downgrade() -> None:
    op.drop_table("codex_research_turns")
