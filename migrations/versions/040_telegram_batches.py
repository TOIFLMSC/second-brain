"""Store local Telegram batch revisions and exact operation receipts."""

import sqlalchemy as sa
from alembic import op

revision = "040_telegram_batches"
down_revision = "039_private_telegram_messages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    versions = "telegram_batch_versions"
    address = [f"{versions}.{name}" for name in ("workspace_id", "source_id", "batch_id", "version")]
    op.create_table(
        versions,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.BigInteger(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("member_count", sa.Integer(), nullable=False),
        sa.Column("manual", sa.Boolean(), nullable=False),
        sa.Column("merged_into", sa.Uuid()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        sa.CheckConstraint("version > 0", name="telegram_batch_positive_version"),
        sa.CheckConstraint(
            "(merged_into IS NULL AND member_count BETWEEN 0 AND 100) OR "
            "(merged_into IS NOT NULL AND merged_into <> batch_id AND member_count = 0)",
            name="telegram_batch_version_shape",
        ),
    )
    op.create_table(
        "telegram_batch_members",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.BigInteger(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("capture_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("series_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "batch_id", "version"], address, ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "source_id", "batch_id", "version", "capture_id"),
        sa.CheckConstraint("ordinal BETWEEN 0 AND 99 AND series_id > 0", name="telegram_batch_member_position"),
    )
    op.create_index("ix_telegram_batch_member_document", "telegram_batch_members", ["workspace_id", "source_id", "document_id"])
    op.create_table(
        "telegram_batch_operations",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("second_id", sa.Uuid(), nullable=False),
        sa.Column("second_version", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "batch_id", "version"], address),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "second_id", "second_version"], address),
        sa.CheckConstraint("action IN ('split', 'merge')", name="telegram_batch_operation_action"),
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM telegram_batch_operations) THEN
                RAISE EXCEPTION 'Telegram batch edits cannot be represented in the prior schema';
            END IF;
        END; $$
    """)
    op.drop_table("telegram_batch_operations")
    op.drop_table("telegram_batch_members")
    op.drop_table("telegram_batch_versions")
