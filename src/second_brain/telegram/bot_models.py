from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class PersonalBotLink(Base):
    __tablename__ = "personal_bot_links"
    __table_args__ = (
        CheckConstraint("bot_id > 0 AND expected_user_id > 0", name="personal_bot_link_positive_id"),
        CheckConstraint(
            "(user_id IS NULL AND chat_id IS NULL) OR "
            "(user_id IS NOT NULL AND user_id = expected_user_id AND chat_id IS NOT NULL AND chat_id > 0)",
            name="personal_bot_link_recipient",
        ),
        CheckConstraint(
            "(expires_at IS NOT NULL AND session_digest IS NOT NULL AND "
            "((challenge_digest IS NOT NULL AND user_id IS NULL) OR "
            "(challenge_digest IS NULL AND user_id IS NOT NULL))) OR "
            "(expires_at IS NULL AND session_digest IS NULL AND challenge_digest IS NULL AND user_id IS NOT NULL)",
            name="personal_bot_link_state",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    link_id: Mapped[UUID]
    expected_user_id: Mapped[int] = mapped_column(BigInteger)
    challenge_digest: Mapped[str | None] = mapped_column(String(64))
    session_digest: Mapped[str | None] = mapped_column(
        ForeignKey("owner_sessions.token_digest", ondelete="CASCADE")
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_id: Mapped[int | None] = mapped_column(BigInteger)


class PersonalBotUpdate(Base):
    __tablename__ = "personal_bot_updates"
    __table_args__ = (
        CheckConstraint("bot_id > 0 AND update_id >= 0", name="personal_bot_update_ids"),
        Index("personal_bot_updates_expiry", "bot_id", "received_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PersonalBotDelivery(Base):
    __tablename__ = "personal_bot_deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"], ["proposals.workspace_id", "proposals.idea_id", "proposals.version"]
        ),
        UniqueConstraint("workspace_id", "bot_id", "link_id", "idea_id", "version", name="one_personal_delivery"),
        UniqueConstraint("workspace_id", "bot_id", "code", name="one_personal_card_code"),
        CheckConstraint("bot_id > 0", name="personal_delivery_bot_id"),
        CheckConstraint(
            "(state IN ('queued', 'unavailable') AND attempted_at IS NULL AND message_id IS NULL) OR "
            "(state = 'unknown' AND attempted_at IS NOT NULL AND message_id IS NULL) OR "
            "(state = 'sent' AND attempted_at IS NOT NULL AND message_id IS NOT NULL AND message_id > 0)",
            name="personal_delivery_state",
        ),
        Index("personal_fresh_delivery", "workspace_id", "bot_id", "state", "queued_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    workspace_id: Mapped[UUID]
    bot_id: Mapped[int] = mapped_column(BigInteger)
    link_id: Mapped[UUID]
    idea_id: Mapped[UUID]
    version: Mapped[int]
    code: Mapped[str] = mapped_column(String(15))
    state: Mapped[str] = mapped_column(String(12))
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[int | None] = mapped_column(BigInteger)


class PersonalBotPollHealth(Base):
    __tablename__ = "personal_bot_poll_health"
    __table_args__ = (
        CheckConstraint("bot_id > 0", name="personal_poll_bot_id"),
        CheckConstraint(
            "(gap_after IS NULL AND gap_until IS NULL) OR "
            "(gap_after IS NOT NULL AND gap_until IS NOT NULL AND gap_after < gap_until AND gap_until <= last_success)",
            name="personal_poll_gap",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    last_success: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    gap_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    gap_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
