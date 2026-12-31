"""Append-only operator choices and completion records for resumable Codex investigations."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "046_research_hub"
down_revision = "045_codex_research_turns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_steps",
        sa.Column("thread_id", sa.Uuid, sa.ForeignKey("codex_research_turns.thread_id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("slot", sa.String(64), nullable=False),
        sa.Column("body", JSONB, nullable=False),
    )
    op.create_table(
        "research_preferences",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("body", JSONB, nullable=False),
    )
    op.create_table(
        "research_decisions",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("family", sa.Uuid, primary_key=True),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Uuid, nullable=False),
        sa.Column("anchor_id", sa.Integer, nullable=False),
        sa.Column("edition", sa.Integer, nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", JSONB, nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "anchor_id"],
            ["telegram_topic_watch_findings.workspace_id", "telegram_topic_watch_findings.source_id",
             "telegram_topic_watch_findings.anchor_id"], ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("research_decisions")
    op.drop_table("research_preferences")
    op.drop_table("research_steps")
