"""Persist verified source windows and explicit relationships used by the brief."""

import sqlalchemy as sa
from alembic import op

revision = "028_brief_evidence"
down_revision = "027_pilot_analysis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("capture_revisions", sa.Column("telegram_topic_id", sa.BigInteger()))
    op.add_column("telegram_observations", sa.Column("original_linked_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE telegram_observations SET original_linked_at = clock_timestamp() WHERE original_capture_id IS NOT NULL")
    op.create_table(
        "telegram_verified_windows",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("generation", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("covered_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("covered_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_pts", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["capture_cursors.workspace_id", "capture_cursors.source_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("generation > 0 AND confirmed_pts > 0 AND covered_from <= covered_until", name="verified_window_range"),
    )
    op.create_table(
        "brief_event_links",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("member_source_id", sa.Uuid(), nullable=False),
        sa.Column("member_revision_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_source_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_revision_id", sa.Uuid(), nullable=False),
        sa.Column("relation", sa.String(12), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "member_source_id", "member_revision_id"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id", "capture_revisions.id"],
            ondelete="CASCADE",
        ),
        # Anchor UUIDs contain no publication content and prevent reuse of superseded actions.
        sa.CheckConstraint(
            "relation IN ('republish', 'supports', 'challenges', 'detached') "
            "AND (member_source_id, member_revision_id) <> (anchor_source_id, anchor_revision_id)",
            name="brief_event_link_type",
        ),
    )
    op.create_index("ix_brief_event_member", "brief_event_links", [
        "workspace_id", "member_source_id", "member_revision_id", "recorded_at", "id",
    ])


def downgrade() -> None:
    op.drop_table("brief_event_links")
    op.drop_table("telegram_verified_windows")
    op.drop_column("telegram_observations", "original_linked_at")
    op.drop_column("capture_revisions", "telegram_topic_id")
