from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from second_brain.db import Base


class TopicWatch(Base):
    __tablename__ = "telegram_topic_watches"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id"], ["capture_cursors.workspace_id", "capture_cursors.source_id"],
                             ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    generation: Mapped[int]
    reader_id: Mapped[int] = mapped_column(BigInteger)
    through_id: Mapped[int]
    pending_upper: Mapped[int | None]
    page_before: Mapped[int | None]
    history_ready: Mapped[bool]
    analyzed_through: Mapped[int]
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    research_progress: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    analysis_state: Mapped[str] = mapped_column(String(24))
    budget_day: Mapped[date | None]
    requests_today: Mapped[int]
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TopicMessage(Base):
    __tablename__ = "telegram_topic_watch_messages"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id"],
                             ["telegram_topic_watches.workspace_id", "telegram_topic_watches.source_id"],
                             ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[dict] = mapped_column(JSONB)


class ResearchTurn(Base):
    __tablename__ = "codex_research_turns"
    __table_args__ = (
        UniqueConstraint("workspace_id", "source_id", "generation", "anchor_id", "edition", "attempt", "project_id"),
        Index("ix_codex_research_day", "workspace_id", "budget_day"),
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                              "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )

    thread_id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    source_id: Mapped[UUID]
    generation: Mapped[int]
    anchor_id: Mapped[int]
    edition: Mapped[int]
    project_id: Mapped[UUID | None]
    attempt: Mapped[int]
    budget_day: Mapped[date]
    usage: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    return_progress: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class ResearchStep(Base):
    __tablename__ = "research_steps"

    thread_id: Mapped[UUID] = mapped_column(ForeignKey("codex_research_turns.thread_id", ondelete="CASCADE"),
                                          primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    slot: Mapped[str] = mapped_column(String(64))
    body: Mapped[dict] = mapped_column(JSONB)


class ResearchPreference(Base):
    __tablename__ = "research_preferences"

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[dict] = mapped_column(JSONB)


class ManualFinding(Base):
    """An explicitly selected entry outside the sequential topic review queue."""

    __tablename__ = "manual_research_findings"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                              "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    anchor_id: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[dict] = mapped_column(JSONB)


class ResearchDecision(Base):
    __tablename__ = "research_decisions"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                              "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    family: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[UUID]
    anchor_id: Mapped[int]
    edition: Mapped[int]
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[dict] = mapped_column(JSONB)


class DotReview(Base):
    __tablename__ = "dot_reviews"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                              "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    family: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[UUID]
    anchor_id: Mapped[int]
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[dict] = mapped_column(JSONB)


class TopicFinding(Base):
    __tablename__ = "telegram_topic_watch_findings"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_messages.workspace_id", "telegram_topic_watch_messages.source_id",
                              "telegram_topic_watch_messages.message_id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    anchor_id: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[dict] = mapped_column(JSONB)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    feedback: Mapped[str | None] = mapped_column(String(2000))


class TopicRecheck(Base):
    __tablename__ = "telegram_topic_rechecks"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "source_id", "anchor_id"],
                             ["telegram_topic_watch_findings.workspace_id", "telegram_topic_watch_findings.source_id",
                              "telegram_topic_watch_findings.anchor_id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    anchor_id: Mapped[int] = mapped_column(primary_key=True)
    edition: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[dict] = mapped_column(JSONB)


def latest_edition(db: Session, result: TopicFinding) -> tuple[int, dict]:
    check = db.scalar(select(TopicRecheck).where(
        TopicRecheck.workspace_id == result.workspace_id, TopicRecheck.source_id == result.source_id,
        TopicRecheck.anchor_id == result.anchor_id,
    ).order_by(TopicRecheck.edition.desc()).limit(1))
    return (check.edition, check.body) if check else (0, result.body)
