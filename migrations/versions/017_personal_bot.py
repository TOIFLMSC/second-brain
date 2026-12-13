"""Track personal bot pairing and already processed updates."""

import sqlalchemy as sa
from alembic import op

revision = "017_personal_bot"
down_revision = "016_pdf_ocr"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_bot_links",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("bot_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("link_id", sa.Uuid(), nullable=False),
        sa.Column("expected_user_id", sa.BigInteger(), nullable=False),
        sa.Column("challenge_digest", sa.String(64)),
        sa.Column(
            "session_digest", sa.String(64), sa.ForeignKey("owner_sessions.token_digest", ondelete="CASCADE")
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("user_id", sa.BigInteger()),
        sa.Column("chat_id", sa.BigInteger()),
        sa.CheckConstraint("bot_id > 0 AND expected_user_id > 0", name="personal_bot_link_positive_id"),
        sa.CheckConstraint(
            "(user_id IS NULL AND chat_id IS NULL) OR "
            "(user_id IS NOT NULL AND user_id = expected_user_id AND chat_id IS NOT NULL AND chat_id > 0)",
            name="personal_bot_link_recipient",
        ),
        sa.CheckConstraint(
            "(expires_at IS NOT NULL AND session_digest IS NOT NULL AND "
            "((challenge_digest IS NOT NULL AND user_id IS NULL) OR "
            "(challenge_digest IS NULL AND user_id IS NOT NULL))) OR "
            "(expires_at IS NULL AND session_digest IS NULL AND challenge_digest IS NULL AND user_id IS NOT NULL)",
            name="personal_bot_link_state",
        ),
    )
    op.create_table(
        "personal_bot_updates",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("bot_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("update_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("bot_id > 0 AND update_id >= 0", name="personal_bot_update_ids"),
    )
    op.create_index("personal_bot_updates_expiry", "personal_bot_updates", ["bot_id", "received_at"])


def downgrade() -> None:
    op.drop_table("personal_bot_updates")
    op.drop_table("personal_bot_links")
