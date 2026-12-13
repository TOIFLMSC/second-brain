"""Bind personal input to the acknowledged bot prompt."""

import sqlalchemy as sa
from alembic import op

revision = "020_personal_input"
down_revision = "019_personal_actions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("personal_bot_actions", sa.Column("prompt_message_id", sa.BigInteger()))
    op.add_column("capture_revisions", sa.Column("local_only", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.execute("LOCK TABLE capture_revisions IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM capture_revisions WHERE local_only) THEN
                RAISE EXCEPTION 'Cannot downgrade while local-only captures exist';
            END IF;
        END
        $$""")
    op.drop_column("capture_revisions", "local_only")
    op.drop_column("personal_bot_actions", "prompt_message_id")
