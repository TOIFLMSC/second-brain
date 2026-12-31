"""Persist revocation receipts and scope physical purge to one source."""

import sqlalchemy as sa
from alembic import op

revision = "003_revocation"
down_revision = "002_capture"
branch_labels = None
depends_on = None

PURGE_SIGNATURE = "uuid, uuid, uuid, uuid, bigint, timestamptz"


def _namespace() -> str:
    bind = op.get_bind()
    schema = (
        "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    )
    return bind.dialect.identifier_preparer.quote_identifier(schema)


def upgrade() -> None:
    op.create_table(
        "revocation_receipts",
        sa.Column(
            "workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True
        ),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("receipt_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("epoch", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("postgres", sa.String(10), nullable=False),
        sa.UniqueConstraint("workspace_id", "epoch"),
        sa.CheckConstraint("epoch > 0", name="revocation_epoch_positive"),
        sa.CheckConstraint("postgres IN ('purged', 'absent')", name="revocation_postgres_status"),
    )
    ns = _namespace()
    op.execute(f"""
        CREATE FUNCTION {ns}.purge_capture_source(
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
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.purge_capture_source({PURGE_SIGNATURE}) FROM PUBLIC")


def downgrade() -> None:
    ns = _namespace()
    op.execute(f"DROP FUNCTION {ns}.purge_capture_source({PURGE_SIGNATURE})")
    op.drop_table("revocation_receipts")
