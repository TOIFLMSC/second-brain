"""Preserve page spans alongside linked PDF text."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "014_pdf_pages"
down_revision = "013_linked_rechecks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("proposal_documents", "linked_observations"):
        op.add_column(table, sa.Column("pdf_pages", postgresql.JSONB(none_as_null=True)))


def downgrade() -> None:
    op.execute("LOCK TABLE proposal_documents, linked_observations IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM proposal_documents WHERE pdf_pages IS NOT NULL)
               OR EXISTS (SELECT 1 FROM linked_observations WHERE pdf_pages IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while PDF page evidence exists';
            END IF;
        END
        $$""")
    for table in ("linked_observations", "proposal_documents"):
        op.drop_column(table, "pdf_pages")
