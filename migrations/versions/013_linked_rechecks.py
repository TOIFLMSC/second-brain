"""Persist the cadence of authorized linked page checks."""

import sqlalchemy as sa
from alembic import op

revision = "013_linked_rechecks"
down_revision = "012_linked_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("linked_observations", sa.Column("reviewed_generation", sa.BigInteger(),
                                                  server_default="0", nullable=False))
    op.add_column("linked_observations", sa.Column("background", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "linked_rechecks",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("requested_url", sa.String(2048), primary_key=True),
        sa.Column("next_due", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_key", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.Column("outcome", sa.String(24)),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"], ondelete="CASCADE",
        ),
        sa.CheckConstraint("(lease_key IS NULL) = (lease_until IS NULL)", name="linked_recheck_lease_pair"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE linked_rechecks, linked_observations IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM linked_rechecks)
               OR EXISTS (SELECT 1 FROM linked_observations WHERE reviewed_generation <> 0 OR background) THEN
                RAISE EXCEPTION 'Cannot downgrade while linked recheck state exists';
            END IF;
        END
        $$""")
    op.drop_table("linked_rechecks")
    op.drop_column("linked_observations", "reviewed_generation")
    op.drop_column("linked_observations", "background")
