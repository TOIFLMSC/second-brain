"""Associate owner-selected captures with an optional title and project."""

import sqlalchemy as sa
from alembic import op

revision = "004_inbox"
down_revision = "004_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "manual_capture_bindings",
        sa.Column(
            "workspace_id", sa.Uuid(), sa.ForeignKey("owners.workspace_id"), primary_key=True
        ),
        sa.Column("request_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("policy_ref", sa.Uuid(), nullable=False),
    )
    op.add_column("captures", sa.Column("title", sa.String(160)))
    op.add_column("captures", sa.Column("project_id", sa.Uuid()))
    op.add_column("captures", sa.Column("manual_request_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_captures_project",
        "captures",
        "projects",
        ["workspace_id", "project_id"],
        ["workspace_id", "id"],
    )
    op.create_unique_constraint(
        "uq_captures_manual_request", "captures", ["workspace_id", "manual_request_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_captures_manual_request", "captures", type_="unique")
    op.drop_constraint("fk_captures_project", "captures", type_="foreignkey")
    op.drop_column("captures", "project_id")
    op.drop_column("captures", "manual_request_id")
    op.drop_column("captures", "title")
    op.drop_table("manual_capture_bindings")
