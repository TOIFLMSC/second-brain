"""Keep the one-source pilot restricted to individually approved posts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "026_pilot_source_grants"
down_revision = "025_pilot_maintenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_capture_grant_mode_identity", "capture_grants", ["workspace_id", "source_id", "id", "mode"],
    )
    op.create_table(
        "pilot_source_grants",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("registry_mode", sa.String(16), server_default="deny", nullable=False),
        sa.Column("peer_kind", sa.String(16), nullable=False),
        sa.Column("peer_id", sa.BigInteger(), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("message_ids", ARRAY(sa.BigInteger()), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("project_revision", sa.Integer(), nullable=False),
        sa.Column("project_digest", sa.String(64), nullable=False),
        sa.Column("retention_version", sa.BigInteger(), nullable=False),
        sa.Column("retention_digest", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approval_digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref", "registry_mode"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id", "capture_grants.mode"],
        ),
        sa.UniqueConstraint("workspace_id", "peer_kind", "peer_id"),
        sa.CheckConstraint("registry_mode = 'deny'", name="pilot_source_grant_registry_deny"),
        sa.CheckConstraint("peer_kind IN ('channel', 'supergroup') AND peer_id > 0", name="pilot_source_grant_peer"),
        sa.CheckConstraint("generation > 0 AND cardinality(message_ids) > 0", name="pilot_source_grant_scope"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE pilot_source_grants IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pilot_source_grants) THEN
                RAISE EXCEPTION 'Cannot remove issued pilot source restrictions';
            END IF;
        END
        $$""")
    op.drop_table("pilot_source_grants")
    op.drop_constraint("uq_capture_grant_mode_identity", "capture_grants", type_="unique")
