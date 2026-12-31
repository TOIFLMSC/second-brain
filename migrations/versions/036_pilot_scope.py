"""Pin the source policy roster of each measured review period."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "036_pilot_scope"
down_revision = "035_pilot_omissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pilot_comparison_scopes",
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("start_day", sa.Date(), primary_key=True),
        sa.Column("end_day", sa.Date(), nullable=False),
        sa.Column("policies", JSONB(), nullable=False),
        sa.CheckConstraint("start_day <= end_day", name="pilot_scope_days"),
    )
    op.add_column("pilot_comparisons", sa.Column("scope_start_day", sa.Date()))
    op.create_foreign_key("fk_pilot_comparison_scope", "pilot_comparisons", "pilot_comparison_scopes",
                          ["workspace_id", "scope_start_day"], ["workspace_id", "start_day"])


def downgrade() -> None:
    op.drop_constraint("fk_pilot_comparison_scope", "pilot_comparisons", type_="foreignkey")
    op.drop_column("pilot_comparisons", "scope_start_day")
    op.drop_table("pilot_comparison_scopes")
