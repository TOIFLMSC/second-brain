"""Keep a verified linked update separate from the historical citation."""

import sqlalchemy as sa
from alembic import op

revision = "012_linked_observations"
down_revision = "011_revisit_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposal_documents", sa.Column("observation", sa.BigInteger(), server_default="0", nullable=False))
    op.create_table(
        "linked_observations",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("requested_url", sa.String(2048), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("final_url", sa.String(2048), nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"], ondelete="CASCADE",
        ),
        sa.CheckConstraint("generation > 0", name="linked_observation_positive_generation"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE linked_observations IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM linked_observations) THEN
                RAISE EXCEPTION 'Cannot downgrade while linked observations exist';
            END IF;
        END
        $$""")
    op.drop_table("linked_observations")
    op.drop_column("proposal_documents", "observation")
