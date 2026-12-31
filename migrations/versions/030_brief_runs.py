"""Record each daily brief window and confirmed Telegram acknowledgements."""

import sqlalchemy as sa
from alembic import op

revision = "030_brief_runs"
down_revision = "029_brief_schedule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("brief_schedules", sa.Column("last_run_day", sa.Date()))
    op.create_table(
        "brief_restore_fences",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("blocked_through", sa.Date(), nullable=False),
    )
    op.create_table(
        "brief_runs",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("brief_schedules.workspace_id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("schedule_version", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("coverage_complete", sa.Boolean()),
        sa.Column("message_id", sa.BigInteger()),
        sa.CheckConstraint("schedule_version > 0", name="brief_run_schedule_version"),
        sa.CheckConstraint(
            "state IN ('missed', 'quiet', 'gap', 'unavailable', 'unknown', 'sent')",
            name="brief_run_state",
        ),
        sa.CheckConstraint(
            "(state = 'sent' AND message_id IS NOT NULL AND message_id > 0 AND coverage_complete IS NOT NULL) "
            "OR (state <> 'sent' AND message_id IS NULL)", name="brief_run_acknowledgement",
        ),
    )


def downgrade() -> None:
    op.drop_table("brief_runs")
    op.drop_table("brief_restore_fences")
    op.drop_column("brief_schedules", "last_run_day")
