"""Private analysis receipts and retained results for exact batch versions."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKeyConstraint, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base

BATCH_KEY = ("workspace_id", "source_id", "batch_id", "version")
ATTEMPT_KEY = (*BATCH_KEY, "project_id", "project_revision")
RESULT_KEY = ("workspace_id", "source_id", "id")


class BatchAnalysisAttempt(Base):
    __tablename__ = "telegram_batch_analysis_attempts"
    __table_args__ = (
        ForeignKeyConstraint(BATCH_KEY, [f"telegram_batch_versions.{name}" for name in BATCH_KEY]),
        ForeignKeyConstraint(
            ["workspace_id", "project_id", "project_revision"],
            ["project_snapshots.workspace_id", "project_snapshots.project_id", "project_snapshots.revision"],
        ),
        CheckConstraint("state IN ('unknown', 'retryable', 'discarded', 'empty', 'ready')", name="telegram_analysis_state"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_revision: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[UUID]
    approval_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(12))


class BatchAnalysisResult(Base):
    __tablename__ = "telegram_batch_analysis_results"
    __table_args__ = (
        ForeignKeyConstraint(ATTEMPT_KEY, [f"telegram_batch_analysis_attempts.{name}" for name in ATTEMPT_KEY]),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[UUID]
    version: Mapped[int] = mapped_column(BigInteger)
    project_id: Mapped[UUID]
    project_revision: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retained_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    model: Mapped[str] = mapped_column(String(120))
    body: Mapped[dict[str, object]] = mapped_column(JSONB)


class BatchAnalysisInput(Base):
    __tablename__ = "telegram_batch_analysis_inputs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "result_id"],
            [f"telegram_batch_analysis_results.{name}" for name in RESULT_KEY], ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"], ["captures.workspace_id", "captures.source_id", "captures.id"],
        ),
        Index("ix_telegram_analysis_input_capture", "workspace_id", "source_id", "capture_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    result_id: Mapped[UUID] = mapped_column(primary_key=True)
    capture_id: Mapped[UUID] = mapped_column(primary_key=True)
