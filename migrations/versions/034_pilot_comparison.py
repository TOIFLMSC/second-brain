"""Freeze one blinded comparison and owner vote per day."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "034_pilot_comparison"
down_revision = "033_brief_grouping"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pilot_comparisons",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("timezone", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cutoff", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("coverage_complete", sa.Boolean(), nullable=False),
        sa.Column("project_first", sa.Boolean(), nullable=False),
        sa.Column("corpus_digest", sa.String(64), nullable=False),
        sa.Column("slots", JSONB, nullable=False),
        sa.CheckConstraint("state IN ('ready', 'quiet', 'incomplete')", name="pilot_comparison_state"),
    )
    op.create_table(
        "pilot_ballots",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("choice", sa.String(12), nullable=False),
        sa.Column("ratings", JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("active_seconds", sa.Integer()),
        sa.Column("longest_pause_seconds", sa.Integer()),
        sa.ForeignKeyConstraint(["workspace_id", "day"], ["pilot_comparisons.workspace_id", "pilot_comparisons.day"]),
        sa.UniqueConstraint("workspace_id", "id", name="uq_pilot_ballot_action"),
        sa.CheckConstraint("choice IN ('a', 'b', 'tie', 'unmatched', 'skipped')", name="pilot_ballot_choice"),
    )
    op.add_column("brief_runs", sa.Column("delivered_at", sa.DateTime(timezone=True)))
    op.create_table(
        "pilot_window_importance",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("due_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("schedule_version", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("important", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "pilot_observations",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("facts", JSONB, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("pilot_observations")
    op.drop_table("pilot_window_importance")
    op.drop_column("brief_runs", "delivered_at")
    op.drop_table("pilot_ballots")
    op.drop_table("pilot_comparisons")
