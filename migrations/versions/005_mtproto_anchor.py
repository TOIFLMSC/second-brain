"""Keep the Telegram registration position separate from confirmed coverage."""

import sqlalchemy as sa
from alembic import op

revision = "005_mtproto_anchor"
down_revision = "005_deletions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("capture_cursors", sa.Column("initial_after", sa.BigInteger()))
    op.add_column("capture_cursors", sa.Column("transport_through", sa.BigInteger()))


def downgrade() -> None:
    op.drop_column("capture_cursors", "transport_through")
    op.drop_column("capture_cursors", "initial_after")
