"""Keep private batch analysis separate from shared proposals."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "041_telegram_batch_analysis"
down_revision = "040_telegram_batches"
branch_labels = None
depends_on = None

ATTEMPTS = "telegram_batch_analysis_attempts"
RESULTS = "telegram_batch_analysis_results"
INPUTS = "telegram_batch_analysis_inputs"
BATCH_KEY = ("workspace_id", "source_id", "batch_id", "version")
ATTEMPT_KEY = (*BATCH_KEY, "project_id", "project_revision")


def namespace() -> str:
    bind = op.get_bind()
    schema = "public" if op.get_context().as_sql else bind.scalar(sa.text("SELECT current_schema()"))
    return bind.dialect.identifier_preparer.quote_identifier(schema)


def upgrade() -> None:
    op.create_table(
        ATTEMPTS,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), primary_key=True),
        sa.Column("version", sa.BigInteger(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), primary_key=True),
        sa.Column("project_revision", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("approval_digest", sa.String(64), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.ForeignKeyConstraint(BATCH_KEY, [f"telegram_batch_versions.{name}" for name in BATCH_KEY]),
        sa.ForeignKeyConstraint(
            ["workspace_id", "project_id", "project_revision"],
            ["project_snapshots.workspace_id", "project_snapshots.project_id", "project_snapshots.revision"],
        ),
        sa.CheckConstraint("state IN ('unknown', 'retryable', 'discarded', 'empty', 'ready')", name="telegram_analysis_state"),
    )
    op.create_table(
        RESULTS,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("project_revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("retained_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("body", JSONB, nullable=False),
        sa.ForeignKeyConstraint(ATTEMPT_KEY, [f"{ATTEMPTS}.{name}" for name in ATTEMPT_KEY]),
    )
    op.create_table(
        INPUTS,
        sa.Column("workspace_id", sa.Uuid(), primary_key=True),
        sa.Column("source_id", sa.Uuid(), primary_key=True),
        sa.Column("result_id", sa.Uuid(), primary_key=True),
        sa.Column("capture_id", sa.Uuid(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "result_id"],
            [f"{RESULTS}.workspace_id", f"{RESULTS}.source_id", f"{RESULTS}.id"], ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"], ["captures.workspace_id", "captures.source_id", "captures.id"],
        ),
    )
    op.create_index("ix_telegram_analysis_input_capture", INPUTS, ["workspace_id", "source_id", "capture_id"])
    ns = namespace()
    op.execute(f"""
        CREATE FUNCTION {ns}.discard_dependent_batch_analysis() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $discard$
        BEGIN
            DELETE FROM {ns}.{RESULTS} AS result USING {ns}.{INPUTS} AS input
            WHERE input.workspace_id = OLD.workspace_id AND input.source_id = OLD.source_id AND input.capture_id = OLD.id
              AND (result.workspace_id, result.source_id, result.id) = (input.workspace_id, input.source_id, input.result_id);
            RETURN OLD;
        END;
        $discard$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {ns}.discard_dependent_batch_analysis FROM PUBLIC")
    op.execute(f"""
        CREATE TRIGGER discard_dependent_batch_analysis BEFORE DELETE ON {ns}.captures
        FOR EACH ROW EXECUTE FUNCTION {ns}.discard_dependent_batch_analysis()
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM {ATTEMPTS}) THEN
                RAISE EXCEPTION 'Batch analysis receipts cannot be represented in the prior schema';
            END IF;
        END; $$
    """)
    ns = namespace()
    op.execute(f"DROP TRIGGER discard_dependent_batch_analysis ON {ns}.captures")
    op.execute(f"DROP FUNCTION {ns}.discard_dependent_batch_analysis()")
    op.drop_table(INPUTS)
    op.drop_table(RESULTS)
    op.drop_table(ATTEMPTS)
