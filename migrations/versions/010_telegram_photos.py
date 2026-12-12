"""Reconcile native Telegram photos against immutable capture editions."""

import sqlalchemy as sa
from alembic import op

revision = "010_telegram_photos"
down_revision = "009_ocr_grounding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("telegram_album_parts", sa.Column("photo_id", sa.BigInteger()))
    op.add_column("telegram_album_parts", sa.Column("photo_edited_at", sa.DateTime(timezone=True)))
    op.create_table(
        "telegram_capture_photos",
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.BigInteger(), primary_key=True),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
        sa.Column("photo_id", sa.BigInteger(), nullable=False),
        sa.Column("grouped_id", sa.BigInteger()),
        sa.Column("edited_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "message_id > 0 AND message_id <= 2147483647 AND photo_id > 0",
            name="telegram_capture_photo_identity",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE capture_jobs, telegram_album_parts, telegram_capture_photos IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM telegram_capture_photos)
                OR EXISTS (SELECT 1 FROM telegram_album_parts WHERE photo_id IS NOT NULL)
                OR EXISTS (SELECT 1 FROM capture_jobs WHERE stage LIKE 'telegram_photo:%') THEN
                RAISE EXCEPTION 'Cannot downgrade while Telegram photo evidence exists';
            END IF;
        END
        $$""")
    op.drop_table("telegram_capture_photos")
    op.drop_column("telegram_album_parts", "photo_edited_at")
    op.drop_column("telegram_album_parts", "photo_id")
