"""Store model usage separately from research checkpoints."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "049_research_usage"
down_revision = "048_research_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("codex_research_turns", sa.Column("usage", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("codex_research_turns", "usage")
