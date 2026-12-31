"""Checkpoint deferred research independently of the final decision."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "050_return_progress"
down_revision = "049_research_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("codex_research_turns", sa.Column("return_progress", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("codex_research_turns", "return_progress")
