"""Initial owner, sessions, projects and confirmed snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "001_owner"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "owners",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("workspace_id", sa.Uuid, nullable=False, unique=True),
        sa.Column("password_hash", sa.String(160), nullable=False),
        sa.CheckConstraint("id = 1", name="single_owner"),
    )
    op.create_table(
        "owner_sessions",
        sa.Column("token_digest", sa.String(64), primary_key=True),
        sa.Column("workspace_id", sa.Uuid, sa.ForeignKey("owners.workspace_id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_owner_sessions_workspace_id", "owner_sessions", ["workspace_id"])
    op.create_index("ix_owner_sessions_expires_at", "owner_sessions", ["expires_at"])
    op.create_table(
        "projects",
        sa.Column("workspace_id", sa.Uuid, sa.ForeignKey("owners.workspace_id"), primary_key=True),
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("question", sa.String(2000), nullable=False),
        sa.Column("constraints", postgresql.JSONB, nullable=False),
        sa.Column("confirmed_revision", sa.Integer, nullable=True),
    )
    op.create_table(
        "project_snapshots",
        sa.Column("workspace_id", sa.Uuid, primary_key=True),
        sa.Column("project_id", sa.Uuid, primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("question", sa.String(2000), nullable=False),
        sa.Column("constraints", postgresql.JSONB, nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id"], ["projects.workspace_id", "projects.id"]
        ),
    )


def downgrade() -> None:
    op.drop_table("project_snapshots")
    op.drop_table("projects")
    op.drop_table("owner_sessions")
    op.drop_table("owners")
