"""Record the topic and reader of a private exact-message pilot."""

import sqlalchemy as sa
from alembic import op

revision = "038_private_pilot_scope"
down_revision = "037_telegram_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pilot_source_grants", sa.Column("private_topic_id", sa.BigInteger()))
    op.add_column("pilot_source_grants", sa.Column("private_reader_id", sa.BigInteger()))
    op.create_check_constraint(
        "pilot_source_grant_private_scope", "pilot_source_grants",
        "(private_topic_id IS NULL AND private_reader_id IS NULL) OR "
        "(peer_kind = 'supergroup' AND private_topic_id IS NOT NULL AND private_topic_id BETWEEN 1 AND 2147483647 "
        "AND private_reader_id IS NOT NULL AND private_reader_id > 0 "
        "AND cardinality(message_ids) <= 100)",
    )


def downgrade() -> None:
    # Preserve the private authorization boundary rather than dropping its identity.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pilot_source_grants WHERE private_topic_id IS NOT NULL) THEN
                RAISE EXCEPTION 'A private pilot grant cannot be represented in the prior schema';
            END IF;
        END; $$
    """)
    op.drop_constraint("pilot_source_grant_private_scope", "pilot_source_grants", type_="check")
    for column in ("private_reader_id", "private_topic_id"):
        op.drop_column("pilot_source_grants", column)
