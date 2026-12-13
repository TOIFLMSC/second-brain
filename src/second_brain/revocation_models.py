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
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class RevocationReceipt(Base):
    __tablename__ = "revocation_receipts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "epoch"),
        UniqueConstraint("receipt_id"),
        CheckConstraint("epoch > 0", name="revocation_epoch_positive"),
        CheckConstraint("postgres IN ('purged', 'absent')", name="revocation_postgres_status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    receipt_id: Mapped[UUID]
    journal_id: Mapped[UUID]
    epoch: Mapped[int] = mapped_column(BigInteger)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    postgres: Mapped[str] = mapped_column(String(10))


class PublicationDeletionReceipt(Base):
    __tablename__ = "publication_deletion_receipts"
    __table_args__ = (
        UniqueConstraint("receipt_id"),
        Index("ix_publication_deletion_identity", "workspace_id", "peer_kind", "peer_id", "message_id"),
        CheckConstraint("peer_kind IN ('channel', 'supergroup')", name="publication_deletion_peer_kind"),
        CheckConstraint("peer_id > 0 AND message_id > 0 AND epoch > 0", name="publication_deletion_identity"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    peer_kind: Mapped[str] = mapped_column(String(16))
    peer_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    grouped_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger))
    affected_groups: Mapped[list[int]] = mapped_column(ARRAY(BigInteger))
    receipt_id: Mapped[UUID]
    journal_id: Mapped[UUID]
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    standalone: Mapped[bool]


class RetentionApprovalReceipt(Base):
    __tablename__ = "retention_approval_receipts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "epoch"),
        CheckConstraint("version > 0 AND epoch > 0", name="retention_approval_identity"),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    receipt_id: Mapped[UUID] = mapped_column(unique=True)
    journal_id: Mapped[UUID]
    epoch: Mapped[int] = mapped_column(BigInteger)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    rules_digest: Mapped[str] = mapped_column(String(64))


class RetentionSweepReceipt(Base):
    __tablename__ = "retention_sweep_receipts"
    __table_args__ = (CheckConstraint("epoch > 0", name="retention_sweep_epoch"),)

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    journal_id: Mapped[UUID]
    epoch: Mapped[int] = mapped_column(BigInteger)
    removals_digest: Mapped[str] = mapped_column(String(64))


class RetentionMaintenancePass(Base):
    __tablename__ = "retention_maintenance_passes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "policy_version"],
            ["retention_approval_receipts.workspace_id", "retention_approval_receipts.version"],
        ),
        CheckConstraint("started_at <= completed_at", name="retention_maintenance_order"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_version: Mapped[int] = mapped_column(BigInteger)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
