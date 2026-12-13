"""Registered RSS scopes and their durable observation state."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class RssSubscription(Base):
    __tablename__ = "rss_subscriptions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        CheckConstraint("mode IN ('reference', 'analyze') AND generation > 0 AND sequence >= 0", name="rss_scope"),
        CheckConstraint(
            "state IN ('pending', 'first', 'updated', 'unchanged', 'failed', 'invalid', 'redirect', "
            "'paused', 'resumed', 'revoked') AND (state = 'revoked') = (address IS NULL) "
            "AND (address IS NULL) = (name IS NULL) AND (lease_id IS NULL) = (lease_until IS NULL)", name="rss_state",
        ),
        Index("uq_rss_active_address", "workspace_id", "address_key", unique=True,
              postgresql_where=text("address IS NOT NULL")),
        Index("ix_rss_due", "due_at", "source_id", postgresql_where=text("NOT paused AND NOT redirect_blocked")),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    address_key: Mapped[str] = mapped_column(String(64))
    address: Mapped[str | None] = mapped_column(String(2048))
    name: Mapped[str | None] = mapped_column(String(160))
    mode: Mapped[str] = mapped_column(String(12))
    generation: Mapped[int]
    paused: Mapped[bool]
    redirect_blocked: Mapped[bool] = mapped_column(server_default=false())
    state: Mapped[str] = mapped_column(String(16))
    sequence: Mapped[int] = mapped_column(BigInteger)
    first_success: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_id: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sample_keys: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    etag: Mapped[str | None] = mapped_column(String(512))
    last_modified: Mapped[str | None] = mapped_column(String(128))


class RssEdition(Base):
    __tablename__ = "rss_editions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["rss_subscriptions.workspace_id", "rss_subscriptions.source_id"],
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))


class RssCheck(Base):
    __tablename__ = "rss_checks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["rss_subscriptions.workspace_id", "rss_subscriptions.source_id"],
        ),
        CheckConstraint("covered_from IS NULL OR covered_from < checked_at", name="rss_interval"),
        CheckConstraint("outcome IN ('first', 'updated', 'unchanged', 'failed', 'invalid', 'redirect')", name="rss_outcome"),
        Index("ix_rss_check_time", "workspace_id", "source_id", "checked_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    generation: Mapped[int]
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    covered_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(String(16))
