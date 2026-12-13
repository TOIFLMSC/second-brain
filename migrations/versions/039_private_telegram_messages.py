"""Keep grouping metadata with the exact capture of a private Telegram message."""

import sqlalchemy as sa
from alembic import op

revision = "039_private_telegram_messages"
down_revision = "038_private_pilot_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_pilot_messages",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("capture_id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("topic_id", sa.BigInteger(), nullable=False),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("reply_to_message_id", sa.BigInteger()),
        sa.Column("grouped_id", sa.BigInteger()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"], ondelete="CASCADE",
        ),
        sa.CheckConstraint("message_id > 0 AND topic_id > 0", name="telegram_pilot_message_scope"),
        sa.CheckConstraint("intent IN ('publication', 'selection', 'comment')", name="telegram_pilot_message_intent"),
        sa.CheckConstraint(
            "(reply_to_message_id IS NULL AND intent <> 'comment') OR "
            "(reply_to_message_id IS NOT NULL AND reply_to_message_id BETWEEN 1 AND message_id - 1 "
            "AND intent <> 'publication')", name="telegram_pilot_message_reply",
        ),
    )


def downgrade() -> None:
    op.drop_table("telegram_pilot_messages")
