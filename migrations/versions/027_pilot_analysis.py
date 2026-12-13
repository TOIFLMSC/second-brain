"""Remember exact pilot model attempts across worker restarts."""

import sqlalchemy as sa
from alembic import op

revision = "027_pilot_analysis"
down_revision = "026_pilot_source_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pilot_analysis_attempts",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), primary_key=True),
        sa.Column("document_digest", sa.String(64), primary_key=True),
        sa.Column("source_order", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("project_revision", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("approval_digest", sa.String(64), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("proposal_id", sa.Uuid()),
        sa.ForeignKeyConstraint(["workspace_id", "proposal_id"], ["proposals.workspace_id", "proposals.id"]),
        sa.CheckConstraint(
            "state IN ('unknown', 'retryable', 'published', 'empty', 'discarded') "
            "AND (state = 'published') = (proposal_id IS NOT NULL)", name="pilot_analysis_attempt_state",
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE pilot_analysis_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pilot_analysis_attempts) THEN
                RAISE EXCEPTION 'Cannot remove recorded pilot analysis attempts';
            END IF;
        END
        $$""")
    op.drop_table("pilot_analysis_attempts")
