from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint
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
