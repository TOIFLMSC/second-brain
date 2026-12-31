"""Frozen comparison slots and append-only rating metadata."""

from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class PilotScope(Base):
    __tablename__ = "pilot_comparison_scopes"
    __table_args__ = (CheckConstraint("start_day <= end_day", name="pilot_scope_days"),)

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    start_day: Mapped[date] = mapped_column(Date, primary_key=True)
    end_day: Mapped[date] = mapped_column(Date)
    policies: Mapped[dict[str, str]] = mapped_column(JSONB)


class PilotComparison(Base):
    __tablename__ = "pilot_comparisons"
    __table_args__ = (
        CheckConstraint("state IN ('ready', 'quiet', 'incomplete')", name="pilot_comparison_state"),
        ForeignKeyConstraint(["workspace_id", "scope_start_day"], ["pilot_comparison_scopes.workspace_id",
                                                                  "pilot_comparison_scopes.start_day"],
                             name="fk_pilot_comparison_scope"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    id: Mapped[UUID]
    timezone: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(12))
    coverage_complete: Mapped[bool] = mapped_column(Boolean)
    project_first: Mapped[bool] = mapped_column(Boolean)
    corpus_digest: Mapped[str] = mapped_column(String(64))
    slots: Mapped[list[dict[str, str | int | None]]] = mapped_column(JSONB)
    omission_refs: Mapped[list[dict[str, str | int | None]] | None] = mapped_column(JSONB(none_as_null=True))
    scope_start_day: Mapped[date | None] = mapped_column(Date)


class PilotBallot(Base):
    __tablename__ = "pilot_ballots"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "day"], ["pilot_comparisons.workspace_id", "pilot_comparisons.day"]),
        UniqueConstraint("workspace_id", "id", name="uq_pilot_ballot_action"),
        CheckConstraint("choice IN ('a', 'b', 'tie', 'unmatched', 'skipped')", name="pilot_ballot_choice"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    id: Mapped[UUID]
    request_digest: Mapped[str] = mapped_column(String(64))
    choice: Mapped[str] = mapped_column(String(12))
    ratings: Mapped[list[dict[str, str | None]]] = mapped_column(JSONB)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    active_seconds: Mapped[int | None] = mapped_column(Integer)
    longest_pause_seconds: Mapped[int | None] = mapped_column(Integer)


class PilotImportance(Base):
    __tablename__ = "pilot_window_importance"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    schedule_version: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    important: Mapped[bool] = mapped_column(Boolean)


class PilotObservation(Base):
    __tablename__ = "pilot_observations"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    facts: Mapped[dict[str, object]] = mapped_column(JSONB)
