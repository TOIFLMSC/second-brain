"""Give each personal receipt code an explicit target idea."""

import sqlalchemy as sa
from alembic import op

revision = "021_personal_history"
down_revision = "020_personal_input"
branch_labels = None
depends_on = None

TABLE = "personal_bot_receipt_codes"
KEY = "personal_bot_receipt_codes_pkey"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("idea_id", sa.Uuid()))
    op.execute(
        "UPDATE personal_bot_receipt_codes AS code SET idea_id = delivery.idea_id "
        "FROM personal_bot_deliveries AS delivery WHERE code.delivery_id = delivery.id"
    )
    op.alter_column(TABLE, "idea_id", nullable=False)
    op.drop_constraint(KEY, TABLE, type_="primary")
    op.create_primary_key(KEY, TABLE, ["delivery_id", "idea_id", "version"])


def downgrade() -> None:
    op.execute("LOCK TABLE personal_bot_receipt_codes IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM personal_bot_receipt_codes AS code
                JOIN personal_bot_deliveries AS delivery ON delivery.id = code.delivery_id
                WHERE code.idea_id != delivery.idea_id
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade while cross-idea personal receipt codes exist';
            END IF;
        END
        $$""")
    op.drop_constraint(KEY, TABLE, type_="primary")
    op.drop_column(TABLE, "idea_id")
    op.create_primary_key(KEY, TABLE, ["delivery_id", "version"])
