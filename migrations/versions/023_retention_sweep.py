"""Preserve opaque replay markers after retiring source material."""

import sqlalchemy as sa
from alembic import op

revision = "023_retention_sweep"
down_revision = "022_retention_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("capture_documents", sa.Column("retention_watermark", sa.BigInteger()))
    op.create_table(
        "retention_sweep_receipts",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("removals_digest", sa.String(64), nullable=False),
        sa.CheckConstraint("epoch > 0", name="retention_sweep_epoch"),
    )
    op.add_column("capture_revisions", sa.Column("retention_start", sa.DateTime(timezone=True)))
    op.add_column("capture_revisions", sa.Column("history_pruned", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("telegram_album_parts", sa.Column("observed_at", sa.DateTime(timezone=True)))
    # Legacy album snapshots did not record individual observation times.
    op.execute("""UPDATE telegram_album_parts AS part SET observed_at = coalesce((
        SELECT min(r.observed_at) FROM capture_revisions AS r
        WHERE (r.workspace_id, r.source_id, r.document_id) = (part.workspace_id, part.source_id, part.document_id)
    ), part.occurred_at)""")
    op.alter_column("telegram_album_parts", "observed_at", nullable=False, server_default=sa.func.clock_timestamp())
    op.execute("""UPDATE capture_revisions AS r SET retention_start = earliest.first_observed
        FROM (
            SELECT d.workspace_id, d.source_id, d.id, min(history.observed_at) AS first_observed
            FROM capture_documents AS d JOIN capture_revisions AS history
              ON (history.workspace_id, history.source_id, history.document_id) = (d.workspace_id, d.source_id, d.id)
            JOIN capture_sources AS s ON (s.workspace_id, s.id) = (d.workspace_id, d.source_id)
            WHERE s.kind = 'telegram' AND d.external_key LIKE 'telegram:album:%'
            GROUP BY d.workspace_id, d.source_id, d.id
        ) AS earliest
        WHERE (r.workspace_id, r.source_id, r.document_id) = (earliest.workspace_id, earliest.source_id, earliest.id)
    """)
    op.create_table(
        "capture_retired_positions",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("document_id", sa.Uuid(), primary_key=True),
        sa.Column("source_order", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        "capture_retired_deliveries",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("delivery_digest", sa.String(64), primary_key=True),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_retired_delivery_document", "capture_retired_deliveries", ["workspace_id", "source_id", "document_id"],
    )


def downgrade() -> None:
    op.execute("LOCK TABLE capture_retired_positions, capture_retired_deliveries, retention_sweep_receipts IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM capture_retired_positions)
                OR EXISTS (SELECT 1 FROM capture_retired_deliveries)
                OR EXISTS (SELECT 1 FROM retention_sweep_receipts) THEN
                RAISE EXCEPTION 'Cannot downgrade after retiring capture material';
            END IF;
        END
        $$""")
    op.drop_table("capture_retired_deliveries")
    op.drop_table("capture_retired_positions")
    op.drop_table("retention_sweep_receipts")
    op.drop_column("telegram_album_parts", "observed_at")
    op.drop_column("capture_revisions", "retention_start")
    op.drop_column("capture_revisions", "history_pruned")
    op.drop_column("capture_documents", "retention_watermark")
