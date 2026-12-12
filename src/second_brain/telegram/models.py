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
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class TelegramBinding(Base):
    __tablename__ = "telegram_bindings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        CheckConstraint("peer_kind IN ('channel', 'supergroup')", name="telegram_peer_kind"),
        CheckConstraint("role IN ('collection', 'editorial', 'feed')", name="telegram_source_role"),
        CheckConstraint("generation > 0", name="telegram_binding_generation"),
        Index("ix_telegram_binding_peer", "workspace_id", "peer_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    peer_id: Mapped[int] = mapped_column(BigInteger)
    peer_kind: Mapped[str] = mapped_column(String(16))
    username: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str | None] = mapped_column(String(160))
    forum: Mapped[bool] = mapped_column(server_default=false())
    role: Mapped[str] = mapped_column(String(16))
    topic_id: Mapped[int | None] = mapped_column(BigInteger)
    owner_id: Mapped[int | None] = mapped_column(BigInteger)
    allowed_authors: Mapped[list[int]] = mapped_column(JSONB)
    since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paused: Mapped[bool]
    blocked_reason: Mapped[str | None] = mapped_column(String(32))
    generation: Mapped[int]


Index(
    "uq_telegram_binding_scope", TelegramBinding.workspace_id, TelegramBinding.peer_id,
    func.coalesce(TelegramBinding.topic_id, 0), unique=True,
)


class TelegramObservation(Base):
    __tablename__ = "telegram_observations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "original_source_id", "original_capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "original_capture_id IS NULL OR original_source_id IS NOT NULL",
            name="telegram_observation_original_pair",
        ),
        CheckConstraint("intent IN ('selection', 'comment')", name="telegram_observation_kind"),
        Index("ix_telegram_observation_original", "workspace_id", "original_source_id", "original_capture_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    capture_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger)
    topic_id: Mapped[int | None] = mapped_column(BigInteger)
    intent: Mapped[str] = mapped_column(String(16))
    provenance_digest: Mapped[str] = mapped_column(String(64))
    original_peer_id: Mapped[int | None] = mapped_column(BigInteger)
    original_message_id: Mapped[int | None] = mapped_column(BigInteger)
    original_source_id: Mapped[UUID | None]
    original_capture_id: Mapped[UUID | None]
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
