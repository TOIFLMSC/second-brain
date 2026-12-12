"""Remember attempted album snapshots independently of confirmed transport."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "005_mtproto_albums"
down_revision = "005_mtproto_anchor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("capture_cursors", sa.Column("album_attempts", JSONB()))


def downgrade() -> None:
    op.drop_column("capture_cursors", "album_attempts")
