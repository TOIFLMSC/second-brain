from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class OCRSnapshot(Base):
    __tablename__ = "capture_ocr_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "version > 0 AND width > 0 AND height > 0", name="capture_ocr_positive_dimensions",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    image_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    media_type: Mapped[str] = mapped_column(String(32))
    width: Mapped[int]
    height: Mapped[int]
    engine_version: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lines: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
