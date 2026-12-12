"""Ground proposal fragments in exact OCR editions and version OCR jobs."""

import sqlalchemy as sa
from alembic import op

revision = "009_ocr_grounding"
down_revision = "008_ocr_snapshots"
branch_labels = None
depends_on = None

OCR_FIELDS = ("ocr_source_id", "ocr_revision_id", "ocr_image_digest", "ocr_version", "ocr_line")


def upgrade() -> None:
    op.add_column("capture_jobs", sa.Column("generation", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column(
        "proposal_contents", sa.Column("ocr_generation", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.create_unique_constraint(
        "uq_proposal_content_revision", "proposal_contents",
        ["workspace_id", "idea_id", "version", "source_id", "revision_id"],
    )
    for column, kind in zip(OCR_FIELDS, (sa.Uuid(), sa.Uuid(), sa.String(64), sa.Integer(), sa.Integer()), strict=True):
        op.add_column("proposal_fragments", sa.Column(column, kind))
    op.create_foreign_key(
        "fk_fragment_ocr_capture", "proposal_fragments", "proposal_contents",
        ["workspace_id", "idea_id", "version", "ocr_source_id", "ocr_revision_id"],
        ["workspace_id", "idea_id", "version", "source_id", "revision_id"], ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_fragment_ocr_snapshot", "proposal_fragments", "capture_ocr_snapshots",
        ["workspace_id", "ocr_source_id", "ocr_revision_id", "ocr_image_digest", "ocr_version"],
        ["workspace_id", "source_id", "revision_id", "image_digest", "version"], ondelete="CASCADE",
    )
    op.create_check_constraint(
        "proposal_fragment_ocr_range", "proposal_fragments",
        "num_nonnulls(ocr_source_id, ocr_revision_id, ocr_image_digest, ocr_version, ocr_line) = 0 OR "
        "(num_nonnulls(ocr_source_id, ocr_revision_id, ocr_image_digest, ocr_version, ocr_line) = 5 "
        "AND ocr_version > 0 AND ocr_line > 0 AND document_ordinal IS NULL)",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE capture_jobs, proposal_contents, proposal_fragments IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM capture_jobs WHERE stage = 'ocr_analysis')
                OR EXISTS (SELECT 1 FROM proposal_contents WHERE ocr_generation > 0) THEN
                RAISE EXCEPTION 'Cannot downgrade while OCR analysis exists';
            END IF;
        END
        $$""")
    op.drop_constraint("proposal_fragment_ocr_range", "proposal_fragments", type_="check")
    op.drop_constraint("fk_fragment_ocr_snapshot", "proposal_fragments", type_="foreignkey")
    op.drop_constraint("fk_fragment_ocr_capture", "proposal_fragments", type_="foreignkey")
    for column in reversed(OCR_FIELDS):
        op.drop_column("proposal_fragments", column)
    op.drop_constraint("uq_proposal_content_revision", "proposal_contents", type_="unique")
    op.drop_column("proposal_contents", "ocr_generation")
    op.drop_column("capture_jobs", "generation")
