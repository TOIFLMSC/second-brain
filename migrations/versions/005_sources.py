"""Persist Telegram source bindings, reconciled coverage and observations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "005_sources"
down_revision = "004_coverage"
branch_labels = None
depends_on = None


def _update_purge_for_telegram(enabled: bool) -> None:
    bind = op.get_bind()
    schema = (
        "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    )
    ns = bind.dialect.identifier_preparer.quote_identifier(schema)
    telegram_cleanup = (
        f"DELETE FROM {ns}.telegram_observations "
        "WHERE workspace_id = p_workspace AND original_source_id = p_source;"
        if enabled else ""
    )
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {ns}.purge_capture_source(
            p_workspace uuid, p_source uuid, p_receipt uuid, p_journal uuid,
            p_epoch bigint, p_revoked_at timestamptz
        ) RETURNS text
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $purge$
        DECLARE result text;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended('second-brain:source:' || p_workspace || ':' || p_source, 0)
            );
            INSERT INTO {ns}.revocation_receipts
                (workspace_id, source_id, receipt_id, journal_id, epoch, revoked_at, postgres)
            VALUES (
                p_workspace, p_source, p_receipt, p_journal, p_epoch, p_revoked_at,
                CASE WHEN EXISTS (
                    SELECT 1 FROM {ns}.capture_sources
                    WHERE workspace_id = p_workspace AND id = p_source
                ) THEN 'purged' ELSE 'absent' END
            )
            ON CONFLICT (workspace_id, source_id) DO NOTHING;
            SELECT postgres INTO result FROM {ns}.revocation_receipts
            WHERE workspace_id = p_workspace AND source_id = p_source
              AND receipt_id = p_receipt AND journal_id = p_journal AND epoch = p_epoch
              AND revoked_at = p_revoked_at;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Revocation receipt does not match the journal';
            END IF;
            {telegram_cleanup}
            DELETE FROM {ns}.capture_jobs WHERE workspace_id = p_workspace AND source_id = p_source;
            DELETE FROM {ns}.captures WHERE workspace_id = p_workspace AND source_id = p_source;
            DELETE FROM {ns}.capture_revisions
              WHERE workspace_id = p_workspace AND source_id = p_source;
            DELETE FROM {ns}.capture_documents
              WHERE workspace_id = p_workspace AND source_id = p_source;
            DELETE FROM {ns}.capture_cursors
              WHERE workspace_id = p_workspace AND source_id = p_source;
            RETURN result;
        END;
        $purge$
    """)


def upgrade() -> None:
    op.add_column("capture_cursors", sa.Column("highest_seen", sa.BigInteger()))
    op.add_column("capture_cursors", sa.Column("verified_later", JSONB()))
    op.add_column("capture_cursors", sa.Column("generation", sa.Integer()))
    op.create_table(
        "telegram_bindings",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("peer_id", sa.BigInteger(), nullable=False),
        sa.Column("peer_kind", sa.String(16), nullable=False),
        sa.Column("username", sa.String(32), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("topic_id", sa.BigInteger()),
        sa.Column("owner_id", sa.BigInteger()),
        sa.Column("allowed_authors", JSONB(), nullable=False),
        sa.Column("since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("blocked_reason", sa.String(32)),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        sa.CheckConstraint("peer_kind IN ('channel', 'supergroup')", name="telegram_peer_kind"),
        sa.CheckConstraint("role IN ('collection', 'editorial', 'feed')", name="telegram_source_role"),
        sa.CheckConstraint("generation > 0", name="telegram_binding_generation"),
    )
    op.create_index("ix_telegram_binding_peer", "telegram_bindings", ["workspace_id", "peer_id"])
    op.create_table(
        "telegram_observations",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("capture_id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger()),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("provenance_digest", sa.String(64), nullable=False),
        sa.Column("original_peer_id", sa.BigInteger()),
        sa.Column("original_message_id", sa.BigInteger()),
        sa.Column("original_source_id", sa.Uuid()),
        sa.Column("original_capture_id", sa.Uuid()),
        sa.Column("reply_to_message_id", sa.BigInteger()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "original_source_id", "original_capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "original_capture_id IS NULL OR original_source_id IS NOT NULL",
            name="telegram_observation_original_pair",
        ),
        sa.CheckConstraint("intent IN ('selection', 'comment')", name="telegram_observation_kind"),
    )
    op.create_index(
        "ix_telegram_observation_original", "telegram_observations",
        ["workspace_id", "original_source_id", "original_capture_id"],
    )
    _update_purge_for_telegram(enabled=True)


def downgrade() -> None:
    _update_purge_for_telegram(enabled=False)
    op.drop_table("telegram_observations")
    op.drop_table("telegram_bindings")
    op.drop_column("capture_cursors", "generation")
    op.drop_column("capture_cursors", "verified_later")
    op.drop_column("capture_cursors", "highest_seen")
