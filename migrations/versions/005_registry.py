"""Register Telegram source scopes with no automatic processing grant."""

import sqlalchemy as sa
from alembic import op

revision = "005_registry"
down_revision = "005_sources"
branch_labels = None
depends_on = None


def _namespace() -> str:
    bind = op.get_bind()
    schema = "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    return bind.dialect.identifier_preparer.quote_identifier(schema)


def upgrade() -> None:
    op.add_column("telegram_bindings", sa.Column("display_name", sa.String(160)))
    op.add_column("telegram_bindings", sa.Column("forum", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.execute("UPDATE telegram_bindings SET forum = true WHERE topic_id IS NOT NULL")
    op.execute("UPDATE telegram_bindings SET blocked_reason = 'message_copy_restricted' "
               "WHERE blocked_reason = 'copy_restricted'")
    op.create_index(
        "uq_telegram_binding_scope", "telegram_bindings",
        ["workspace_id", "peer_id", sa.text("coalesce(topic_id, 0)")], unique=True,
    )
    ns = _namespace()
    op.execute(f"""
        CREATE FUNCTION {ns}.register_telegram_source(
            p_workspace uuid, p_source uuid, p_policy uuid, p_peer bigint,
            p_kind text, p_username text, p_title text, p_forum boolean,
            p_role text, p_topic bigint, p_owner bigint, p_authors jsonb, p_since timestamptz
        ) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $source$
        BEGIN
            INSERT INTO {ns}.capture_sources (workspace_id, id, kind, is_public, enabled)
            VALUES (p_workspace, p_source, 'telegram', true, true);
            INSERT INTO {ns}.capture_grants
                (workspace_id, source_id, id, mode, starts_at, expires_at)
            VALUES (p_workspace, p_source, p_policy, 'deny', p_since, p_since + interval '1 day');
            INSERT INTO {ns}.telegram_bindings
                (workspace_id, source_id, policy_ref, peer_id, peer_kind, username, display_name,
                 forum, role, topic_id, owner_id, allowed_authors, since, paused, generation)
            VALUES (p_workspace, p_source, p_policy, p_peer, p_kind, p_username, p_title,
                    p_forum, p_role, p_topic, p_owner, p_authors, p_since, false, 1);
            INSERT INTO {ns}.capture_cursors (workspace_id, source_id, has_gap, generation)
            VALUES (p_workspace, p_source, false, 1);
        END;
        $source$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.register_telegram_source FROM PUBLIC")
    op.execute(f"""
        CREATE FUNCTION {ns}.replace_telegram_scope(
            p_workspace uuid, p_source uuid, p_generation integer, p_policy uuid,
            p_topic bigint, p_authors jsonb, p_since timestamptz
        ) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $source$
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended('second-brain:source:' || p_workspace || ':' || p_source, 0)
            );
            IF NOT EXISTS (
                SELECT 1 FROM {ns}.telegram_bindings
                WHERE workspace_id = p_workspace AND source_id = p_source AND generation = p_generation
                  AND (blocked_reason IS NULL OR blocked_reason IN ('scope_unavailable', 'topic_unavailable'))
            ) OR NOT EXISTS (
                SELECT 1 FROM {ns}.capture_cursors
                WHERE workspace_id = p_workspace AND source_id = p_source AND generation = p_generation
            ) THEN
                RETURN false;
            END IF;
            INSERT INTO {ns}.capture_grants
                (workspace_id, source_id, id, mode, starts_at, expires_at)
            VALUES (p_workspace, p_source, p_policy, 'deny', p_since, p_since + interval '1 day');
            UPDATE {ns}.telegram_bindings SET
                policy_ref = p_policy, topic_id = p_topic, allowed_authors = p_authors, since = p_since,
                generation = p_generation + 1, blocked_reason = NULL
            WHERE workspace_id = p_workspace AND source_id = p_source;
            UPDATE {ns}.capture_cursors SET
                generation = p_generation + 1, confirmed_through = NULL, highest_seen = NULL,
                verified_later = NULL, checked_at = NULL, has_gap = false
            WHERE workspace_id = p_workspace AND source_id = p_source;
            RETURN true;
        END;
        $source$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.replace_telegram_scope FROM PUBLIC")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {_namespace()}.replace_telegram_scope")
    op.execute(f"DROP FUNCTION {_namespace()}.register_telegram_source")
    op.drop_index("uq_telegram_binding_scope", table_name="telegram_bindings")
    op.execute("UPDATE telegram_bindings SET blocked_reason = 'copy_restricted' "
               "WHERE blocked_reason = 'message_copy_restricted'")
    op.drop_column("telegram_bindings", "forum")
    op.drop_column("telegram_bindings", "display_name")
