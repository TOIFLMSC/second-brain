"""Apply independent deletion receipts to authorized Telegram documents."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "005_deletions"
down_revision = "005_albums"
branch_labels = None
depends_on = None


def namespace() -> str:
    bind = op.get_bind()
    schema = "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    return bind.dialect.identifier_preparer.quote_identifier(schema)


def upgrade() -> None:
    op.create_table(
        "publication_deletion_receipts",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("peer_kind", sa.String(16), nullable=False),
        sa.Column("peer_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("grouped_ids", ARRAY(sa.BigInteger()), nullable=False),
        sa.Column("affected_groups", ARRAY(sa.BigInteger()), nullable=False),
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("journal_id", sa.Uuid(), nullable=False),
        sa.Column("epoch", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("standalone", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("receipt_id"),
        sa.CheckConstraint("peer_kind IN ('channel', 'supergroup')", name="publication_deletion_peer_kind"),
        sa.CheckConstraint("peer_id > 0 AND message_id > 0 AND epoch > 0", name="publication_deletion_identity"),
    )
    op.create_index("ix_publication_deletion_identity", "publication_deletion_receipts", [
        "workspace_id", "peer_kind", "peer_id", "message_id",
    ])
    ns = namespace()
    op.execute(f"""
        CREATE FUNCTION {ns}.telegram_deletion_groups(
            p_workspace uuid, p_kind text, p_peer bigint, p_message bigint, p_groups bigint[]
        ) RETURNS bigint[]
        LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
        AS $groups$
            SELECT COALESCE(array_agg(DISTINCT member ORDER BY member), '{{}}'::bigint[])
            FROM (
                SELECT unnest(p_groups) AS member
                UNION ALL
                SELECT part.grouped_id
                FROM {ns}.telegram_album_parts AS part
                JOIN {ns}.telegram_bindings AS b USING (workspace_id, source_id)
                WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
                  AND part.message_id = p_message AND part.intent = 'publication'
                UNION ALL
                SELECT pending.key::bigint
                FROM {ns}.capture_cursors AS c
                JOIN {ns}.telegram_bindings AS b USING (workspace_id, source_id)
                CROSS JOIN LATERAL jsonb_each(NULLIF(c.unsettled_albums, 'null'::jsonb)) AS pending
                WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
                  AND c.generation = b.generation AND c.confirmed_through IS NOT NULL
                  AND pending.value -> p_message::text ->> 'intent' = 'publication'
                UNION ALL
                SELECT unnest(receipt.affected_groups)
                FROM {ns}.publication_deletion_receipts AS receipt
                WHERE receipt.workspace_id = p_workspace AND receipt.peer_kind = p_kind
                  AND receipt.peer_id = p_peer AND receipt.message_id = p_message
            ) AS relevant;
        $groups$
    """)
    op.execute(f"""
        CREATE FUNCTION {ns}.telegram_deletion_documents(
            p_workspace uuid, p_kind text, p_peer bigint, p_message bigint, p_groups bigint[]
        ) RETURNS TABLE(source_id uuid, document_id uuid)
        LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp
        AS $targets$
            SELECT d.source_id, d.id
            FROM {ns}.capture_documents AS d JOIN {ns}.telegram_bindings AS b USING(workspace_id, source_id)
            WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
              AND (d.external_key = ('telegram:' || p_message) OR d.external_key = ANY (
                  ARRAY(SELECT 'telegram:album:' || unnest(p_groups))
              ))
            UNION
            SELECT part.source_id, part.document_id
            FROM {ns}.telegram_album_parts AS part JOIN {ns}.telegram_bindings AS b USING(workspace_id, source_id)
            WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
              AND part.message_id = p_message;
        $targets$
    """)
    op.execute(f"""
        CREATE FUNCTION {ns}.purge_telegram_publication(
            p_workspace uuid, p_kind text, p_peer bigint, p_message bigint, p_groups bigint[],
            p_receipt uuid, p_journal uuid, p_epoch bigint, p_revoked_at timestamptz, p_standalone boolean
        ) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $purge$
        DECLARE
            groups bigint[];
            affected record;
        BEGIN
            PERFORM pg_advisory_xact_lock(hashtextextended(
                'second-brain:telegram-peer:' || p_workspace || ':' || p_kind || ':' || p_peer, 0
            ));
            FOR affected IN
                SELECT source_id FROM {ns}.telegram_bindings
                WHERE workspace_id = p_workspace AND peer_kind = p_kind AND peer_id = p_peer ORDER BY source_id
            LOOP
                PERFORM pg_advisory_xact_lock(hashtextextended(
                    'second-brain:source:' || p_workspace || ':' || affected.source_id, 0
                ));
            END LOOP;
            groups := {ns}.telegram_deletion_groups(p_workspace, p_kind, p_peer, p_message, p_groups);
            INSERT INTO {ns}.publication_deletion_receipts
                (workspace_id, peer_kind, peer_id, message_id, grouped_ids, affected_groups,
                 receipt_id, journal_id, epoch, revoked_at, standalone)
            VALUES (p_workspace, p_kind, p_peer, p_message, p_groups, groups,
                    p_receipt, p_journal, p_epoch, p_revoked_at, p_standalone)
            ON CONFLICT (workspace_id, epoch) DO NOTHING;
            IF NOT FOUND THEN
                IF NOT EXISTS (
                    SELECT 1 FROM {ns}.publication_deletion_receipts
                    WHERE workspace_id = p_workspace AND peer_kind = p_kind AND peer_id = p_peer
                      AND message_id = p_message AND grouped_ids = p_groups AND epoch = p_epoch
                      AND receipt_id = p_receipt AND journal_id = p_journal AND revoked_at = p_revoked_at
                      AND standalone = p_standalone
                ) THEN
                    RAISE EXCEPTION 'Publication receipt does not match the journal';
                END IF;
                RETURN;
            END IF;
            DELETE FROM {ns}.telegram_observations AS o
            USING {ns}.telegram_bindings AS b
            WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
              AND o.workspace_id = b.workspace_id AND o.original_source_id = b.source_id
              AND o.original_peer_id = p_peer AND (o.original_message_id = p_message OR EXISTS (
                  SELECT 1 FROM {ns}.telegram_album_parts AS part
                  WHERE part.workspace_id = b.workspace_id AND part.source_id = b.source_id
                    AND part.message_id = o.original_message_id AND part.intent = 'publication'
                    AND part.grouped_id = ANY(groups)
              ));
            FOR affected IN
                SELECT * FROM {ns}.telegram_deletion_documents(p_workspace, p_kind, p_peer, p_message, groups)
                ORDER BY source_id, document_id
            LOOP
                DELETE FROM {ns}.capture_jobs AS job USING {ns}.capture_revisions AS r
                WHERE r.workspace_id = p_workspace AND r.source_id = affected.source_id
                  AND r.document_id = affected.document_id AND job.workspace_id = r.workspace_id
                  AND job.source_id = r.source_id AND job.revision_id = r.id;
                DELETE FROM {ns}.captures WHERE workspace_id = p_workspace AND source_id = affected.source_id
                  AND document_id = affected.document_id;
                DELETE FROM {ns}.capture_revisions WHERE workspace_id = p_workspace AND source_id = affected.source_id
                  AND document_id = affected.document_id;
                DELETE FROM {ns}.capture_documents WHERE workspace_id = p_workspace AND source_id = affected.source_id
                  AND id = affected.document_id;
            END LOOP;
            UPDATE {ns}.capture_cursors AS c SET unsettled_albums = (
                SELECT jsonb_object_agg(entry.key, remaining.members)
                FROM jsonb_each(NULLIF(c.unsettled_albums, 'null'::jsonb)) AS entry
                CROSS JOIN LATERAL (
                    SELECT jsonb_object_agg(member.key, member.value) AS members
                    FROM jsonb_each(entry.value) AS member
                    WHERE member.key <> p_message::text AND (
                        NOT entry.key::bigint = ANY(groups) OR member.value ->> 'intent' <> 'publication'
                    )
                ) AS remaining
                WHERE remaining.members IS NOT NULL
            )
            FROM {ns}.telegram_bindings AS b
            WHERE b.workspace_id = p_workspace AND b.peer_kind = p_kind AND b.peer_id = p_peer
              AND c.workspace_id = b.workspace_id AND c.source_id = b.source_id AND c.unsettled_albums IS NOT NULL;
        END;
        $purge$
    """)
    for function in ("telegram_deletion_groups", "telegram_deletion_documents", "purge_telegram_publication"):
        op.execute(f"REVOKE ALL ON FUNCTION {ns}.{function} FROM PUBLIC")


def downgrade() -> None:
    ns = namespace()
    for function in ("purge_telegram_publication", "telegram_deletion_documents", "telegram_deletion_groups"):
        op.execute(f"DROP FUNCTION {ns}.{function}")
    op.drop_table("publication_deletion_receipts")
