"""Record how a prior decision affects a newly grounded proposal."""

import sqlalchemy as sa
from alembic import op

revision = "011_revisit_decisions"
down_revision = "010_telegram_photos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposal_contents", sa.Column("revisit_state", sa.String(32)))
    op.add_column("proposal_contents", sa.Column("previous_decision_id", sa.Uuid()))
    op.add_column("proposal_contents", sa.Column("return_proof_ordinal", sa.Integer()))
    op.create_foreign_key(
        "fk_proposal_previous_decision", "proposal_contents", "decisions",
        ["workspace_id", "previous_decision_id"], ["workspace_id", "id"],
    )
    op.create_foreign_key(
        "fk_proposal_return_proof", "proposal_contents", "proposal_fragments",
        ["workspace_id", "idea_id", "version", "return_proof_ordinal"],
        ["workspace_id", "idea_id", "version", "ordinal"],
        deferrable=True, initially="DEFERRED",
    )
    op.create_check_constraint(
        "proposal_revisit_fields", "proposal_contents",
        "CASE WHEN revisit_state IS NULL THEN "
        "previous_decision_id IS NULL AND return_proof_ordinal IS NULL "
        "WHEN revisit_state = 'condition_observed' THEN "
        "previous_decision_id IS NOT NULL AND COALESCE(return_proof_ordinal > 0, false) "
        "WHEN revisit_state = 'constraint_active' THEN "
        "previous_decision_id IS NOT NULL AND return_proof_ordinal IS NULL "
        "ELSE revisit_state = 'awaiting_condition' AND return_proof_ordinal IS NULL END",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE proposal_contents IN SHARE MODE")
    op.execute("""DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM proposal_contents WHERE revisit_state IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while proposal revisit records exist';
            END IF;
        END
        $$""")
    op.drop_constraint("proposal_revisit_fields", "proposal_contents", type_="check")
    op.drop_constraint("fk_proposal_return_proof", "proposal_contents", type_="foreignkey")
    op.drop_constraint("fk_proposal_previous_decision", "proposal_contents", type_="foreignkey")
    for column in ("return_proof_ordinal", "previous_decision_id", "revisit_state"):
        op.drop_column("proposal_contents", column)
