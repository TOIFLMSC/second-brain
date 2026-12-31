"""Grounded proposal provenance, evidence fragments and daily provider reservations."""

import sqlalchemy as sa
from alembic import op

revision = "006_evidence"
down_revision = "005_mtproto_albums"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column, width in (
        ("analysis_provider", 32), ("analysis_model", 120), ("analysis_schema", 40),
        ("counterargument", 2000), ("uncertainty", 2000),
    ):
        op.add_column("proposal_contents", sa.Column(column, sa.String(width)))
    op.create_table(
        "proposal_fragments",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("start", sa.Integer(), nullable=False),
        sa.Column("end", sa.Integer(), nullable=False),
        sa.Column("quote", sa.String(600), nullable=False),
        sa.CheckConstraint("ordinal > 0 AND start >= 0 AND \"end\" > start", name="proposal_fragment_range"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        "analysis_budget",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("total", sa.BigInteger(), nullable=False),
        sa.Column("background", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("background >= 0 AND total >= background", name="analysis_budget_totals"),
    )


def downgrade() -> None:
    op.drop_table("analysis_budget")
    op.drop_table("proposal_fragments")
    for column in ("uncertainty", "counterargument", "analysis_schema", "analysis_model", "analysis_provider"):
        op.drop_column("proposal_contents", column)
