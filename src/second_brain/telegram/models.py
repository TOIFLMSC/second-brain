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
    Text,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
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
    username: Mapped[str | None] = mapped_column(String(32))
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


class CatalogRegistrationReceipt(Base):
    __tablename__ = "telegram_catalog_registrations"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    request_digest: Mapped[str] = mapped_column(String(64))
    source_ids: Mapped[list[UUID]] = mapped_column(ARRAY(PG_UUID(as_uuid=True)))


class TelegramAlbumPart(Base):
    __tablename__ = "telegram_album_parts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        CheckConstraint("message_id > 0 AND position > 0", name="telegram_album_part_position"),
        CheckConstraint("intent IN ('publication', 'selection', 'comment')", name="telegram_album_part_intent"),
        CheckConstraint(
            "(mode = 'analyze' AND intent = 'publication' AND body IS NOT NULL) "
            "OR (mode = 'reference' AND body IS NULL)",
            name="telegram_album_part_body",
        ),
        Index("ix_telegram_album_group", "workspace_id", "source_id", "policy_ref", "grouped_id"),
        Index("ix_telegram_album_message", "workspace_id", "source_id", "message_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    grouped_id: Mapped[int] = mapped_column(BigInteger)
    topic_id: Mapped[int | None] = mapped_column(BigInteger)
    document_id: Mapped[UUID]
    position: Mapped[int] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    intent: Mapped[str] = mapped_column(String(16))
    mode: Mapped[str] = mapped_column(String(16))
    body: Mapped[str | None] = mapped_column(Text)
    photo_id: Mapped[int | None] = mapped_column(BigInteger)
    photo_edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pdf_document_id: Mapped[int | None] = mapped_column(BigInteger)
    pdf_edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pdf_size: Mapped[int | None]


class TelegramCapturePhoto(Base):
    __tablename__ = "telegram_capture_photos"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "message_id > 0 AND message_id <= 2147483647 AND photo_id > 0",
            name="telegram_capture_photo_identity",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    policy_ref: Mapped[UUID]
    photo_id: Mapped[int] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramCapturePdf(Base):
    __tablename__ = "telegram_capture_pdfs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"], ondelete="CASCADE",
        ),
        CheckConstraint(
            "message_id > 0 AND message_id <= 2147483647 AND document_id > 0 AND size > 0",
            name="telegram_capture_pdf_identity",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    policy_ref: Mapped[UUID]
    document_id: Mapped[int] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size: Mapped[int]


class TelegramPdfSnapshot(Base):
    __tablename__ = "telegram_pdf_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "message_id"],
            ["telegram_capture_pdfs.workspace_id", "telegram_capture_pdfs.source_id",
             "telegram_capture_pdfs.revision_id", "telegram_capture_pdfs.message_id"], ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    origin: Mapped[str] = mapped_column(String(2048))
    text: Mapped[str] = mapped_column(Text)
    pdf_pages: Mapped[list[dict[str, int]]] = mapped_column(JSONB)
    pdf_ocr_pages: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB(none_as_null=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramPilotMessage(Base):
    __tablename__ = "telegram_pilot_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "capture_id"],
            ["captures.workspace_id", "captures.source_id", "captures.id"], ondelete="CASCADE",
        ),
        CheckConstraint("message_id > 0 AND topic_id > 0", name="telegram_pilot_message_scope"),
        CheckConstraint("intent IN ('publication', 'selection', 'comment')", name="telegram_pilot_message_intent"),
        CheckConstraint(
            "(reply_to_message_id IS NULL AND intent <> 'comment') OR "
            "(reply_to_message_id IS NOT NULL AND reply_to_message_id BETWEEN 1 AND message_id - 1 "
            "AND intent <> 'publication')", name="telegram_pilot_message_reply",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    capture_id: Mapped[UUID] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger)
    topic_id: Mapped[int] = mapped_column(BigInteger)
    intent: Mapped[str] = mapped_column(String(16))
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    grouped_id: Mapped[int | None] = mapped_column(BigInteger)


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
    original_linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
