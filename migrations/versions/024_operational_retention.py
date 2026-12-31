"""Expire operational records while preserving Telegram replay protection."""

import sqlalchemy as sa
from alembic import op

revision = "024_operational_retention"
down_revision = "023_retention_sweep"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("capture_jobs", "personal_bot_actions", "personal_bot_drafts"):
        op.add_column(table, sa.Column("created_at", sa.DateTime(timezone=True)))
    op.execute("""UPDATE capture_jobs AS job SET created_at = revision.observed_at
        FROM capture_revisions AS revision
        WHERE (revision.workspace_id, revision.source_id, revision.id) = (job.workspace_id, job.source_id, job.revision_id)
    """)
    for table in ("personal_bot_actions", "personal_bot_drafts"):
        op.execute(f"""UPDATE {table} AS record SET created_at = delivery.queued_at
            FROM personal_bot_deliveries AS delivery WHERE delivery.id = record.delivery_id
        """)
    for table in ("capture_jobs", "personal_bot_actions", "personal_bot_drafts"):
        op.alter_column(table, "created_at", nullable=False, server_default=sa.func.clock_timestamp())
    op.create_table(
        "capture_retired_job_stages",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("stage", sa.String(32), primary_key=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id", "capture_revisions.id"],
            ondelete="CASCADE",
        ),
    )
    op.create_table(
        "personal_bot_update_fences",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("bot_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("update_digest", sa.String(64), primary_key=True),
        sa.Column("replay_until", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_personal_bot_update_fence_expiry",
        "personal_bot_update_fences",
        ["workspace_id", "bot_id", "replay_until"],
    )
    op.execute("""INSERT INTO personal_bot_update_fences
        SELECT workspace_id, bot_id, encode(sha256(convert_to(update_id::text, 'UTF8')), 'hex'),
               received_at + interval '48 hours'
        FROM personal_bot_updates
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE capture_retired_job_stages IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM capture_retired_job_stages) THEN
                RAISE EXCEPTION 'Cannot downgrade after capture job replay guards have been recorded';
            END IF;
        END
        $$""")
    op.drop_table("capture_retired_job_stages")
    op.execute("LOCK TABLE personal_bot_update_fences, personal_bot_updates IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM personal_bot_update_fences AS fence
                WHERE fence.replay_until > clock_timestamp() AND NOT EXISTS (
                    SELECT 1 FROM personal_bot_updates AS receipt
                    WHERE receipt.workspace_id = fence.workspace_id AND receipt.bot_id = fence.bot_id
                        AND encode(sha256(convert_to(receipt.update_id::text, 'UTF8')), 'hex') = fence.update_digest
                )
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while compact Telegram replay guards are active';
            END IF;
        END
        $$""")
    op.drop_table("personal_bot_update_fences")
    for table in ("personal_bot_drafts", "personal_bot_actions", "capture_jobs"):
        op.drop_column(table, "created_at")
