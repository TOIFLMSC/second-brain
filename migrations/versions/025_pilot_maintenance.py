"""Record complete startup sweeps for the approved pilot retention policy."""

import sqlalchemy as sa
from alembic import op

revision = "025_pilot_maintenance"
down_revision = "024_operational_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "retention_maintenance_passes",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_version", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "policy_version"],
            ["retention_approval_receipts.workspace_id", "retention_approval_receipts.version"],
        ),
        sa.CheckConstraint("started_at <= completed_at", name="retention_maintenance_order"),
    )


def downgrade() -> None:
    op.drop_table("retention_maintenance_passes")
