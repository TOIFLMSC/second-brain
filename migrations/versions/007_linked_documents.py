"""Persist the source text behind linked document citations."""

import sqlalchemy as sa
from alembic import op

revision = "007_linked_documents"
down_revision = "006_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "proposal_documents",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("idea_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("ordinal", sa.Integer(), primary_key=True),
        sa.Column("requested_url", sa.String(2048), nullable=False),
        sa.Column("final_url", sa.String(2048), nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.CheckConstraint("ordinal > 0", name="proposal_document_positive_ordinal"),
        sa.ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
    )
    op.add_column("proposal_fragments", sa.Column("document_ordinal", sa.Integer()))
    op.create_foreign_key(
        "fk_fragment_document", "proposal_fragments", "proposal_documents",
        ["workspace_id", "idea_id", "version", "document_ordinal"],
        ["workspace_id", "idea_id", "version", "ordinal"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE proposal_documents IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM proposal_documents) THEN
                RAISE EXCEPTION 'Cannot downgrade while proposal document evidence exists';
            END IF;
        END
        $$""")
    op.drop_constraint("fk_fragment_document", "proposal_fragments", type_="foreignkey")
    op.drop_column("proposal_fragments", "document_ordinal")
    op.drop_table("proposal_documents")
