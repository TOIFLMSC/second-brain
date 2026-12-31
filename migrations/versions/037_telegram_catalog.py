"""Register a selection of Telegram scopes and remember its committed receipt."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "037_telegram_catalog"
down_revision = "036_pilot_scope"
branch_labels = None
depends_on = None


def _register_function(*, private_topics: bool) -> None:
    bind = op.get_bind()
    schema = "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    ns = bind.dialect.identifier_preparer.quote_identifier(schema)
    public = "p_username IS NOT NULL" if private_topics else "true"
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {ns}.register_telegram_source(
            p_workspace uuid, p_source uuid, p_policy uuid, p_peer bigint,
            p_kind text, p_username text, p_title text, p_forum boolean,
            p_role text, p_topic bigint, p_owner bigint, p_authors jsonb, p_since timestamptz
        ) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $source$
        BEGIN
            INSERT INTO {ns}.capture_sources (workspace_id, id, kind, is_public, enabled)
            VALUES (p_workspace, p_source, 'telegram', {public}, true);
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


def upgrade() -> None:
    op.alter_column("telegram_bindings", "username", existing_type=sa.String(32), nullable=True)
    op.create_check_constraint(
        "telegram_private_topic", "telegram_bindings",
        "username IS NOT NULL OR (peer_kind = 'supergroup' AND forum AND role = 'collection' "
        "AND topic_id IS NOT NULL AND topic_id BETWEEN 1 AND 2147483647)",
    )
    _register_function(private_topics=True)
    op.create_table(
        "telegram_catalog_registrations",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("source_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.CheckConstraint("cardinality(source_ids) BETWEEN 1 AND 12", name="telegram_catalog_selection_size"),
    )


def downgrade() -> None:
    # Refuse to discard private registrations when reverting the schema.
    op.alter_column("telegram_bindings", "username", existing_type=sa.String(32), nullable=False)
    _register_function(private_topics=False)
    op.drop_constraint("telegram_private_topic", "telegram_bindings", type_="check")
    op.drop_table("telegram_catalog_registrations")
