"""Remember which Codex projects have an existing Second Brain passport."""

import sqlalchemy as sa
from alembic import op

revision = "042_codex_project_links"
down_revision = "041_telegram_batch_analysis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "codex_project_links",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("codex_id", sa.String(128), primary_key=True),
        sa.Column("project_id", sa.Uuid, nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"], ["projects.workspace_id", "projects.id"]
        ),
    )


def downgrade() -> None:
    op.drop_table("codex_project_links")
