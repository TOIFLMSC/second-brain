"""Record which evidence is still needed for a proposal."""

import sqlalchemy as sa
from alembic import op

revision = "004_coverage"
down_revision = "004_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposal_contents", sa.Column("missing_evidence", sa.String(2000)))


def downgrade() -> None:
    op.drop_column("proposal_contents", "missing_evidence")
