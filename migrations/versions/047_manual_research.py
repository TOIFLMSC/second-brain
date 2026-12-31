"""Separate manual research from pending topic reviews."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "047_manual_research"
down_revision = "046_research_hub"
branch_labels = None
depends_on = None

keys = ["workspace_id", "source_id", "anchor_id"]
messages = ["workspace_id", "source_id", "message_id"]


def upgrade() -> None:
    op.create_table(
        "manual_research_findings",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("source_id", sa.Uuid, primary_key=True),
        sa.Column("anchor_id", sa.Integer, primary_key=True),
        sa.Column("body", JSONB, nullable=False),
        sa.ForeignKeyConstraint(keys, [f"telegram_topic_watch_messages.{k}" for k in messages], ondelete="CASCADE"),
    )
    old, = [fk for fk in sa.inspect(op.get_bind()).get_foreign_keys("research_decisions")
            if fk["referred_table"] == "telegram_topic_watch_findings"]
    op.drop_constraint(old["name"], "research_decisions", type_="foreignkey")
    op.create_foreign_key("research_decisions_message_fk", "research_decisions", "telegram_topic_watch_messages",
                          keys, messages, ondelete="CASCADE")


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM manual_research_findings)")):
        raise RuntimeError("Manual investigations must be preserved before downgrade")
    op.drop_constraint("research_decisions_message_fk", "research_decisions", type_="foreignkey")
    op.create_foreign_key(None, "research_decisions", "telegram_topic_watch_findings", keys, keys, ondelete="CASCADE")
    op.drop_table("manual_research_findings")
