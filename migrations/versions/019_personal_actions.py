"""Bind Telegram callback and draft state to the exact personal delivery."""

import sqlalchemy as sa
from alembic import op

revision = "019_personal_actions"
down_revision = "018_personal_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("personal_bot_deliveries", sa.Column("observed_card_message_id", sa.BigInteger()))
    op.create_table(
        "personal_bot_actions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("delivery_id", sa.Uuid(), sa.ForeignKey("personal_bot_deliveries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("draft_id", sa.Uuid()),
        sa.Column("step", sa.Integer()),
        sa.Column("choice", sa.Integer()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("personal_bot_action_expiry", "personal_bot_actions", ["delivery_id", "expires_at"])
    op.create_table(
        "personal_bot_drafts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("delivery_id", sa.Uuid(), sa.ForeignKey("personal_bot_deliveries.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("idea_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(12), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("prompt_message_id", sa.BigInteger()),
        sa.Column("reason", sa.String(2000)),
        sa.Column("constraint_index", sa.Integer()),
        sa.Column("return_condition", sa.String(2000)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
    )
    op.create_index("personal_bot_draft_expiry", "personal_bot_drafts", ["workspace_id", "expires_at"])
    op.create_table(
        "personal_bot_receipt_codes",
        sa.Column("delivery_id", sa.Uuid(), sa.ForeignKey("personal_bot_deliveries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("code", sa.String(15), nullable=False),
        sa.UniqueConstraint("code", name="one_personal_receipt_code"),
    )


def downgrade() -> None:
    op.drop_table("personal_bot_receipt_codes")
    op.drop_table("personal_bot_drafts")
    op.drop_table("personal_bot_actions")
    op.drop_column("personal_bot_deliveries", "observed_card_message_id")
