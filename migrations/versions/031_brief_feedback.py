"""Persist owner feedback and undo receipts without storing evidence contents."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "031_brief_feedback"
down_revision = "030_brief_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "brief_feedback",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("idea_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("feed_id", sa.Uuid(), nullable=False),
        sa.Column("basis", JSONB, nullable=False),
        sa.Column("check_digest", sa.String(64)),
        sa.Column("undo_id", sa.Uuid()),
        sa.Column("return_at", sa.DateTime(timezone=True)),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("sequence > 0 AND version > 0", name="brief_feedback_versions"),
        sa.CheckConstraint(
            "action IN ('known', 'not_project', 'tried', 'later', 'feed', 'undo') "
            "AND (action = 'undo') = (undo_id IS NOT NULL) "
            "AND (action = 'later' OR return_at IS NULL)", name="brief_feedback_action",
        ),
    )
    op.create_index("uq_brief_feedback_sequence", "brief_feedback", ["workspace_id", "sequence"], unique=True)
    op.create_index("uq_brief_feedback_undo", "brief_feedback", ["workspace_id", "undo_id"], unique=True)


def downgrade() -> None:
    op.drop_table("brief_feedback")
