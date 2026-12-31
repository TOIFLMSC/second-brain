"""Remember accepted retention policy receipts across PostgreSQL backups."""

import sqlalchemy as sa
from alembic import op

revision = "022_retention_approvals"
down_revision = "021_personal_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposal_contents", sa.Column("media_input", sa.Boolean()))
    op.create_table(
        "retention_approval_receipts",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("version", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("receipt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rules_digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("workspace_id", "epoch"),
        sa.CheckConstraint("version > 0 AND epoch > 0", name="retention_approval_identity"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE retention_approval_receipts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM retention_approval_receipts) THEN
                RAISE EXCEPTION 'Cannot downgrade while retention approvals exist';
            END IF;
        END
        $$""")
    op.drop_table("retention_approval_receipts")
    op.drop_column("proposal_contents", "media_input")
