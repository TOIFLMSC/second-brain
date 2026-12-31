"""Preserve local OCR line geometry for PDF page citations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "016_pdf_ocr"
down_revision = "015_telegram_pdfs"
branch_labels = None
depends_on = None
TABLES = ("proposal_documents", "linked_observations", "telegram_pdf_snapshots")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("pdf_ocr_pages", postgresql.JSONB(none_as_null=True)))


def downgrade() -> None:
    op.execute("LOCK TABLE proposal_documents, linked_observations, telegram_pdf_snapshots IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM proposal_documents WHERE pdf_ocr_pages IS NOT NULL)
               OR EXISTS (SELECT 1 FROM linked_observations WHERE pdf_ocr_pages IS NOT NULL)
               OR EXISTS (SELECT 1 FROM telegram_pdf_snapshots WHERE pdf_ocr_pages IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while PDF OCR evidence exists';
            END IF;
        END
        $$""")
    for table in reversed(TABLES):
        op.drop_column(table, "pdf_ocr_pages")
