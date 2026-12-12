"""Keep local screenshot text and owner corrections under the capture revision."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "008_ocr_snapshots"
down_revision = "007_linked_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "capture_ocr_snapshots",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("image_digest", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("engine_version", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lines", JSONB(), nullable=False),
        sa.CheckConstraint(
            "version > 0 AND width > 0 AND height > 0", name="capture_ocr_positive_dimensions",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE capture_ocr_snapshots IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM capture_ocr_snapshots) THEN
                RAISE EXCEPTION 'Cannot downgrade while OCR evidence exists';
            END IF;
        END
        $$""")
    op.drop_table("capture_ocr_snapshots")
