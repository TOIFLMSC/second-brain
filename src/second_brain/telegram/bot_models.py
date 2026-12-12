from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String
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
