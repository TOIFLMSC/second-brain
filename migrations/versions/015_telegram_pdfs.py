"""Preserve native Telegram PDF identity and text evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "015_telegram_pdfs"
down_revision = "014_pdf_pages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telegram_album_parts", sa.Column("pdf_document_id", sa.BigInteger()))
    op.add_column("telegram_album_parts", sa.Column("pdf_edited_at", sa.DateTime(timezone=True)))
    op.add_column("telegram_album_parts", sa.Column("pdf_size", sa.Integer()))
    op.add_column("proposal_documents", sa.Column("telegram_message_id", sa.BigInteger()))
    op.create_table(
        "telegram_capture_pdfs",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.BigInteger(), nullable=False),
        sa.Column("grouped_id", sa.BigInteger()),
        sa.Column("edited_at", sa.DateTime(timezone=True)),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"], ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "message_id > 0 AND message_id <= 2147483647 AND document_id > 0 AND size > 0",
            name="telegram_capture_pdf_identity",
        ),
    )
    op.create_table(
        "telegram_pdf_snapshots",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("origin", sa.String(2048), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("pdf_pages", postgresql.JSONB(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "message_id"],
            ["telegram_capture_pdfs.workspace_id", "telegram_capture_pdfs.source_id",
             "telegram_capture_pdfs.revision_id", "telegram_capture_pdfs.message_id"], ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE telegram_album_parts, telegram_capture_pdfs, proposal_documents IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM telegram_capture_pdfs)
               OR EXISTS (SELECT 1 FROM telegram_album_parts WHERE pdf_document_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM proposal_documents WHERE telegram_message_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while native PDF evidence exists';
            END IF;
        END
        $$""")
    op.drop_table("telegram_pdf_snapshots")
    op.drop_table("telegram_capture_pdfs")
    op.drop_column("proposal_documents", "telegram_message_id")
    for column in ("pdf_size", "pdf_edited_at", "pdf_document_id"):
        op.drop_column("telegram_album_parts", column)
