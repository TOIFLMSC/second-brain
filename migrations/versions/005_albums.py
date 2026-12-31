"""Persist admitted album members and hold coverage for unsettled groups."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "005_albums"
down_revision = "005_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("capture_cursors", sa.Column("unsettled_albums", JSONB()))
    op.create_table(
        "telegram_album_parts",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("grouped_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger()),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.BigInteger(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("body", sa.Text()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        sa.CheckConstraint("message_id > 0 AND position > 0", name="telegram_album_part_position"),
        sa.CheckConstraint("intent IN ('publication', 'selection', 'comment')", name="telegram_album_part_intent"),
        sa.CheckConstraint(
            "(mode = 'analyze' AND intent = 'publication' AND body IS NOT NULL) "
            "OR (mode = 'reference' AND body IS NULL)",
            name="telegram_album_part_body",
        ),
    )
    op.create_index(
        "ix_telegram_album_group", "telegram_album_parts", ["workspace_id", "source_id", "policy_ref", "grouped_id"],
    )
    op.create_index("ix_telegram_album_message", "telegram_album_parts", ["workspace_id", "source_id", "message_id"])


def downgrade() -> None:
    op.drop_table("telegram_album_parts")
    op.drop_column("capture_cursors", "unsettled_albums")
