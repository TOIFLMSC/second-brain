"""Add explicit RSS subscriptions and the observations used in the daily brief."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "032_rss_sources"
down_revision = "031_brief_feedback"
branch_labels = None
depends_on = None


def namespace() -> str:
    bind = op.get_bind()
    schema = "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    return bind.dialect.identifier_preparer.quote_identifier(schema)


def upgrade() -> None:
    op.create_table(
        "rss_subscriptions",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("address_key", sa.String(64), nullable=False),
        sa.Column("address", sa.String(2048)),
        sa.Column("name", sa.String(160)),
        sa.Column("mode", sa.String(12), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("redirect_blocked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("first_success", sa.DateTime(timezone=True)),
        sa.Column("last_success", sa.DateTime(timezone=True)),
        sa.Column("last_attempt", sa.DateTime(timezone=True)),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_id", sa.Uuid()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("sample_keys", JSONB),
        sa.Column("etag", sa.String(512)),
        sa.Column("last_modified", sa.String(128)),
        sa.ForeignKeyConstraint(["workspace_id", "source_id", "policy_ref"],
                                ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"]),
        sa.CheckConstraint("mode IN ('reference', 'analyze') AND generation > 0 AND sequence >= 0", name="rss_scope"),
        sa.CheckConstraint(
            "state IN ('pending', 'first', 'updated', 'unchanged', 'failed', 'invalid', 'redirect', "
            "'paused', 'resumed', 'revoked') AND (state = 'revoked') = (address IS NULL) "
            "AND (address IS NULL) = (name IS NULL) AND (lease_id IS NULL) = (lease_until IS NULL)", name="rss_state",
        ),
    )
    op.create_index("uq_rss_active_address", "rss_subscriptions", ["workspace_id", "address_key"], unique=True,
                    postgresql_where=sa.text("address IS NOT NULL"))
    op.create_index("ix_rss_due", "rss_subscriptions", ["due_at", "source_id"],
                    postgresql_where=sa.text("NOT paused AND NOT redirect_blocked"))
    op.create_table(
        "rss_editions",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("entry_key", sa.String(64), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id"], ["rss_subscriptions.workspace_id", "rss_subscriptions.source_id"]),
    )
    op.create_table(
        "rss_checks",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), primary_key=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("covered_from", sa.DateTime(timezone=True)),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id", "source_id"], ["rss_subscriptions.workspace_id", "rss_subscriptions.source_id"]),
        sa.CheckConstraint("covered_from IS NULL OR covered_from < checked_at", name="rss_interval"),
        sa.CheckConstraint("outcome IN ('first', 'updated', 'unchanged', 'failed', 'invalid', 'redirect')", name="rss_outcome"),
    )
    op.create_index("ix_rss_check_time", "rss_checks", ["workspace_id", "source_id", "checked_at"])

    ns = namespace()
    op.execute(f"""
        CREATE FUNCTION {ns}.register_rss_source(
            p_workspace uuid, p_source uuid, p_policy uuid, p_address_key text,
            p_address text, p_name text, p_mode text, p_now timestamptz
        ) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $source$
        BEGIN
            IF p_mode NOT IN ('reference', 'analyze') OR p_address IS NULL
                OR p_address NOT LIKE 'https://%' OR length(p_name) < 1
                OR p_address_key !~ '^[0-9a-f]{{64}}$' THEN
                RAISE EXCEPTION 'Invalid RSS registration';
            END IF;
            INSERT INTO {ns}.capture_sources (workspace_id, id, kind, is_public, enabled)
            VALUES (p_workspace, p_source, 'rss', true, true);
            INSERT INTO {ns}.capture_grants (workspace_id, source_id, id, mode, starts_at, expires_at)
            VALUES (p_workspace, p_source, p_policy, p_mode, p_now, TIMESTAMPTZ '9999-12-30 00:00:00+00');
            INSERT INTO {ns}.rss_subscriptions (
                workspace_id, source_id, policy_ref, address_key, address, name, mode, generation,
                paused, state, sequence, due_at
            ) VALUES (p_workspace, p_source, p_policy, p_address_key, p_address, p_name, p_mode,
                      1, false, 'pending', 0, p_now);
        END;
        $source$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.register_rss_source FROM PUBLIC")
    op.execute(f"""
        CREATE FUNCTION {ns}.clear_revoked_rss() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $clear$
        BEGIN
            DELETE FROM {ns}.rss_checks WHERE workspace_id = NEW.workspace_id AND source_id = NEW.source_id;
            DELETE FROM {ns}.rss_editions WHERE workspace_id = NEW.workspace_id AND source_id = NEW.source_id;
            UPDATE {ns}.rss_subscriptions SET address = NULL, name = NULL, paused = true,
                state = 'revoked', generation = generation + 1, first_success = NULL, last_success = NULL,
                last_attempt = NULL, lease_id = NULL, lease_until = NULL, sample_keys = NULL,
                etag = NULL, last_modified = NULL
            WHERE workspace_id = NEW.workspace_id AND source_id = NEW.source_id AND address IS NOT NULL;
            RETURN NEW;
        END;
        $clear$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.clear_revoked_rss FROM PUBLIC")
    op.execute(f"""
        CREATE TRIGGER clear_revoked_rss AFTER INSERT ON {ns}.revocation_receipts
        FOR EACH ROW EXECUTE FUNCTION {ns}.clear_revoked_rss()
    """)


def downgrade() -> None:
    ns = namespace()
    op.execute(f"DROP TRIGGER clear_revoked_rss ON {ns}.revocation_receipts")
    op.execute(f"DROP FUNCTION {ns}.clear_revoked_rss")
    op.execute(f"DROP FUNCTION {ns}.register_rss_source")
    op.drop_table("rss_checks")
    op.drop_table("rss_editions")
    op.drop_table("rss_subscriptions")
