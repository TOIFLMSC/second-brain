"""Durable metadata for verified coverage and explicit evidence relationships."""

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
    Index,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class TelegramVerifiedWindow(Base):
    __tablename__ = "telegram_verified_windows"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["capture_cursors.workspace_id", "capture_cursors.source_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("generation > 0 AND confirmed_pts > 0 AND covered_from <= covered_until", name="verified_window_range"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    policy_ref: Mapped[UUID]
    covered_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    covered_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_pts: Mapped[int] = mapped_column(BigInteger)


class EventLink(Base):
    __tablename__ = "brief_event_links"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "member_source_id", "member_revision_id"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id", "capture_revisions.id"],
            ondelete="CASCADE",
        ),
        # Keep the latest action as a fence after its anchor is purged.
        CheckConstraint(
            "relation IN ('republish', 'supports', 'challenges', 'detached') "
            "AND (member_source_id, member_revision_id) <> (anchor_source_id, anchor_revision_id)",
            name="brief_event_link_type",
        ),
        Index("ix_brief_event_member", "workspace_id", "member_source_id", "member_revision_id", "recorded_at", "id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    member_source_id: Mapped[UUID]
    member_revision_id: Mapped[UUID]
    anchor_source_id: Mapped[UUID]
    anchor_revision_id: Mapped[UUID]
    relation: Mapped[str] = mapped_column(String(12))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BriefSchedule(Base):
    __tablename__ = "brief_schedules"
    __table_args__ = (
        CheckConstraint("version > 0 AND bot_id > 0", name="brief_schedule_ids"),
        CheckConstraint(
            "(state = 'active' AND next_due_at IS NOT NULL) OR (state = 'paused' AND next_due_at IS NULL)",
            name="brief_schedule_state",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
    local_time: Mapped[str] = mapped_column(String(5))
    timezone: Mapped[str] = mapped_column(String(100))
    state: Mapped[str] = mapped_column(String(8))
    bot_id: Mapped[int] = mapped_column(BigInteger)
    link_id: Mapped[UUID]
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_day: Mapped[date | None] = mapped_column(Date)


class BriefScheduleAction(Base):
    __tablename__ = "brief_schedule_actions"
    __table_args__ = (
        CheckConstraint("version > 0", name="brief_schedule_action_version"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("brief_schedules.workspace_id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    change_digest: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(BigInteger)
    saved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BriefRun(Base):
    __tablename__ = "brief_runs"
    __table_args__ = (
        CheckConstraint("schedule_version > 0", name="brief_run_schedule_version"),
        CheckConstraint(
            "state IN ('missed', 'quiet', 'gap', 'unavailable', 'unknown', 'sent')",
            name="brief_run_state",
        ),
        CheckConstraint(
            "(state = 'sent' AND message_id IS NOT NULL AND message_id > 0 AND coverage_complete IS NOT NULL) "
            "OR (state <> 'sent' AND message_id IS NULL)", name="brief_run_acknowledgement",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("brief_schedules.workspace_id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    schedule_version: Mapped[int] = mapped_column(BigInteger)
    link_id: Mapped[UUID]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(12))
    coverage_complete: Mapped[bool | None] = mapped_column(Boolean)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BriefRestoreFence(Base):
    __tablename__ = "brief_restore_fences"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    blocked_through: Mapped[date] = mapped_column(Date)


class BriefFeedback(Base):
    __tablename__ = "brief_feedback"
    __table_args__ = (
        CheckConstraint("sequence > 0 AND version > 0", name="brief_feedback_versions"),
        CheckConstraint(
            "action IN ('known', 'not_project', 'tried', 'later', 'feed', 'undo') "
            "AND (action = 'undo') = (undo_id IS NOT NULL) "
            "AND (action = 'later' OR return_at IS NULL)", name="brief_feedback_action",
        ),
        Index("uq_brief_feedback_sequence", "workspace_id", "sequence", unique=True),
        Index("uq_brief_feedback_undo", "workspace_id", "undo_id", unique=True),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(12))
    request_digest: Mapped[str] = mapped_column(String(64))
    event_id: Mapped[UUID]
    idea_id: Mapped[UUID]
    version: Mapped[int]
    project_id: Mapped[UUID]
    source_id: Mapped[UUID]
    document_id: Mapped[UUID]
    feed_id: Mapped[UUID]
    basis: Mapped[list[str]] = mapped_column(JSONB)
    check_digest: Mapped[str | None] = mapped_column(String(64))
    undo_id: Mapped[UUID | None]
    return_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BriefGroupingAction(Base):
    __tablename__ = "brief_grouping_actions"
    __table_args__ = (
        CheckConstraint("sequence > 0 AND action IN ('detach', 'undo') AND (action = 'undo') = (undo_id IS NOT NULL)",
                        name="brief_grouping_action"),
        Index("uq_grouping_sequence", "workspace_id", "sequence", unique=True),
        Index("uq_grouping_undo", "workspace_id", "undo_id", unique=True),
        Index("ix_grouping_member", "workspace_id", "member_source_id", "member_revision_id", "sequence"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(12))
    request_digest: Mapped[str] = mapped_column(String(64))
    member_source_id: Mapped[UUID]
    member_revision_id: Mapped[UUID]
    anchor_source_id: Mapped[UUID]
    anchor_revision_id: Mapped[UUID]
    explicit_link_id: Mapped[UUID | None]
    event_id: Mapped[UUID]
    separated_event_id: Mapped[UUID]
    project_id: Mapped[UUID | None]
    undo_id: Mapped[UUID | None]
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
