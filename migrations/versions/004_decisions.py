"""Store proposal editions and decision receipts with revocable text."""

import sqlalchemy as sa
from alembic import op

revision = "004_decisions"
down_revision = "003_revocation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("goal", sa.String(2000)))
    op.add_column("project_snapshots", sa.Column("goal", sa.String(2000)))
    op.add_column(
        "projects", sa.Column("draft_dirty", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("projects", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.create_table(
        "ideas",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("project_revision", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id", "project_revision"],
            [
                "project_snapshots.workspace_id",
                "project_snapshots.project_id",
                "project_snapshots.revision",
            ],
        ),
    )
    op.create_table(
        "proposals",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_order", sa.BigInteger(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "idea_id"], ["ideas.workspace_id", "ideas.id"]),
        sa.CheckConstraint("version > 0", name="proposal_positive_version"),
        sa.UniqueConstraint("workspace_id", "id"),
    )
    op.create_table(
        "proposal_contents",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.String(2000), nullable=False),
        sa.Column("next_step", sa.String(2000), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposals.workspace_id", "proposals.idea_id", "proposals.version"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            [
                "capture_revisions.workspace_id",
                "capture_revisions.source_id",
                "capture_revisions.id",
                "capture_revisions.policy_ref",
            ],
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_proposal_contents_evidence",
        "proposal_contents",
        ["workspace_id", "source_id", "revision_id", "policy_ref"],
    )
    op.create_table(
        "decisions",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("action_key", sa.Uuid(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("project_constraint_index", sa.Integer()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposals.workspace_id", "proposals.idea_id", "proposals.version"],
        ),
        sa.UniqueConstraint("workspace_id", "id"),
        sa.UniqueConstraint("workspace_id", "action_key"),
        sa.CheckConstraint(
            "project_constraint_index BETWEEN 0 AND 29", name="decision_project_constraint_index"
        ),
    )
    op.create_index("ix_decisions_workspace_date", "decisions", ["workspace_id", "decided_at", "id"])
    op.create_table(
        "decision_details",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("reason", sa.String(2000)),
        sa.Column("return_condition", sa.String(2000), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["decisions.workspace_id", "decisions.idea_id", "decisions.version"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            [
                "proposal_contents.workspace_id",
                "proposal_contents.idea_id",
                "proposal_contents.version",
            ],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.drop_table("decision_details")
    op.drop_table("decisions")
    op.drop_table("proposal_contents")
    op.drop_table("proposals")
    op.drop_table("ideas")
    op.drop_column("projects", "archived_at")
    op.drop_column("projects", "draft_dirty")
    op.drop_column("project_snapshots", "goal")
    op.drop_column("projects", "goal")
