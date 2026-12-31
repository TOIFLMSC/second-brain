"""Persist outbound cards and the independent Bot API polling history."""

import sqlalchemy as sa
from alembic import op

revision = "018_personal_delivery"
down_revision = "017_personal_bot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_bot_deliveries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("bot_id", sa.BigInteger(), nullable=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("idea_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(15), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True)),
        sa.Column("message_id", sa.BigInteger()),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"], ["proposals.workspace_id", "proposals.idea_id", "proposals.version"]
        ),
        sa.UniqueConstraint("workspace_id", "bot_id", "link_id", "idea_id", "version", name="one_personal_delivery"),
        sa.UniqueConstraint("workspace_id", "bot_id", "code", name="one_personal_card_code"),
        sa.CheckConstraint("bot_id > 0", name="personal_delivery_bot_id"),
        sa.CheckConstraint(
            "(state IN ('queued', 'unavailable') AND attempted_at IS NULL AND message_id IS NULL) OR "
            "(state = 'unknown' AND attempted_at IS NOT NULL AND message_id IS NULL) OR "
            "(state = 'sent' AND attempted_at IS NOT NULL AND message_id IS NOT NULL AND message_id > 0)",
            name="personal_delivery_state",
        ),
    )
    op.create_index("personal_fresh_delivery", "personal_bot_deliveries", ["workspace_id", "bot_id", "state", "queued_at"])
    op.create_table(
        "personal_bot_poll_health",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("bot_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("last_success", sa.DateTime(timezone=True), nullable=False),
        sa.Column("gap_after", sa.DateTime(timezone=True)),
        sa.Column("gap_until", sa.DateTime(timezone=True)),
        sa.CheckConstraint("bot_id > 0", name="personal_poll_bot_id"),
        sa.CheckConstraint(
            "(gap_after IS NULL AND gap_until IS NULL) OR "
            "(gap_after IS NOT NULL AND gap_until IS NOT NULL AND gap_after < gap_until AND gap_until <= last_success)",
            name="personal_poll_gap",
        ),
    )


def downgrade() -> None:
    op.drop_table("personal_bot_poll_health")
    op.drop_table("personal_bot_deliveries")
