"""Expose current project selection separately from reusable research results."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "048_research_progress"
down_revision = "047_manual_research"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telegram_topic_watches", sa.Column("research_progress", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("telegram_topic_watches", "research_progress")
