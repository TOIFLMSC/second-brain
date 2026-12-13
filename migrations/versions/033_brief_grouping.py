"""Preserve exact event detachment and undo receipts independently of source content."""

import sqlalchemy as sa
from alembic import op

revision = "033_brief_grouping"
down_revision = "032_rss_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "brief_grouping_actions",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("sequence", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("member_source_id", sa.Uuid(), nullable=False),
        sa.Column("member_revision_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_source_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_revision_id", sa.Uuid(), nullable=False),
        sa.Column("explicit_link_id", sa.Uuid()),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("separated_event_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid()),
        sa.Column("undo_id", sa.Uuid()),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("sequence > 0 AND action IN ('detach', 'undo') AND (action = 'undo') = (undo_id IS NOT NULL)",
                           name="brief_grouping_action"),
    )
    op.create_index("uq_grouping_sequence", "brief_grouping_actions", ["workspace_id", "sequence"], unique=True)
    op.create_index("uq_grouping_undo", "brief_grouping_actions", ["workspace_id", "undo_id"], unique=True)
    op.create_index("ix_grouping_member", "brief_grouping_actions", [
        "workspace_id", "member_source_id", "member_revision_id", "sequence",
    ])


def downgrade() -> None:
    op.drop_table("brief_grouping_actions")
