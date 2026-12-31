"""Local, immutable grouping of captures from a private Telegram pilot."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class BatchVersion(Base):
    __tablename__ = "telegram_batch_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        CheckConstraint("version > 0", name="telegram_batch_positive_version"),
        CheckConstraint(
            "(merged_into IS NULL AND member_count BETWEEN 0 AND 100) OR "
            "(merged_into IS NOT NULL AND merged_into <> batch_id AND member_count = 0)",
            name="telegram_batch_version_shape",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    policy_ref: Mapped[UUID]
    member_count: Mapped[int]
    manual: Mapped[bool]
    merged_into: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BatchMember(Base):
    __tablename__ = "telegram_batch_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "batch_id", "version"],
            ["telegram_batch_versions.workspace_id", "telegram_batch_versions.source_id",
             "telegram_batch_versions.batch_id", "telegram_batch_versions.version"], ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("workspace_id", "source_id", "batch_id", "version", "capture_id"),
        Index("ix_telegram_batch_member_document", "workspace_id", "source_id", "document_id"),
        CheckConstraint("ordinal BETWEEN 0 AND 99 AND series_id > 0", name="telegram_batch_member_position"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    capture_id: Mapped[UUID]
    document_id: Mapped[UUID]
    series_id: Mapped[int] = mapped_column(BigInteger)


class BatchOperation(Base):
    __tablename__ = "telegram_batch_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "batch_id", "version"],
            ["telegram_batch_versions.workspace_id", "telegram_batch_versions.source_id",
             "telegram_batch_versions.batch_id", "telegram_batch_versions.version"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "second_id", "second_version"],
            ["telegram_batch_versions.workspace_id", "telegram_batch_versions.source_id",
             "telegram_batch_versions.batch_id", "telegram_batch_versions.version"],
        ),
        CheckConstraint("action IN ('split', 'merge')", name="telegram_batch_operation_action"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(8))
    request_digest: Mapped[str] = mapped_column(String(64))
    batch_id: Mapped[UUID]
    version: Mapped[int] = mapped_column(BigInteger)
    second_id: Mapped[UUID]
    second_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
