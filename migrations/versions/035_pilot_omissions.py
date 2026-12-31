"""Keep exact references for the weekly review of omitted events."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "035_pilot_omissions"
down_revision = "034_pilot_comparison"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pilot_comparisons", sa.Column("omission_refs", JSONB(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("pilot_comparisons", "omission_refs")
