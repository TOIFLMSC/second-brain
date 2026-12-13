"""Persist owner-approved daily brief schedules and save receipts."""

import sqlalchemy as sa
from alembic import op

revision = "029_brief_schedule"
down_revision = "028_brief_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "brief_schedules",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("local_time", sa.String(5), nullable=False),
        sa.Column("timezone", sa.String(100), nullable=False),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("bot_id", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("next_due_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("version > 0 AND bot_id > 0", name="brief_schedule_ids"),
        sa.CheckConstraint(
            "(state = 'active' AND next_due_at IS NOT NULL) OR (state = 'paused' AND next_due_at IS NULL)",
            name="brief_schedule_state",
        ),
    )
    op.create_table(
        "brief_schedule_actions",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("brief_schedules.workspace_id"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("change_digest", sa.String(64), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("version > 0", name="brief_schedule_action_version"),
    )


def downgrade() -> None:
    op.drop_table("brief_schedule_actions")
    op.drop_table("brief_schedules")
