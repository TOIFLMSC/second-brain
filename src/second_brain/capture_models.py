from datetime import datetime
from typing import NotRequired, TypedDict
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
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class Source(Base):
    __tablename__ = "capture_sources"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    is_public: Mapped[bool]
    enabled: Mapped[bool]


class Grant(Base):
    __tablename__ = "capture_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["capture_sources.workspace_id", "capture_sources.id"]
        ),
        CheckConstraint("mode IN ('deny', 'reference', 'analyze')", name="capture_grant_mode"),
        CheckConstraint("starts_at < expires_at", name="capture_grant_window"),
        UniqueConstraint("workspace_id", "source_id", "id", "mode", name="uq_capture_grant_mode_identity"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(String(16))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PilotSourceGrant(Base):
    __tablename__ = "pilot_source_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref", "registry_mode"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id", "capture_grants.mode"],
        ),
        UniqueConstraint("workspace_id", "peer_kind", "peer_id"),
        CheckConstraint("registry_mode = 'deny'", name="pilot_source_grant_registry_deny"),
        CheckConstraint("peer_kind IN ('channel', 'supergroup') AND peer_id > 0", name="pilot_source_grant_peer"),
        CheckConstraint("generation > 0 AND cardinality(message_ids) > 0", name="pilot_source_grant_scope"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    registry_mode: Mapped[str] = mapped_column(String(16), server_default="deny")
    peer_kind: Mapped[str] = mapped_column(String(16))
    peer_id: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    message_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger))
    project_id: Mapped[UUID]
    project_revision: Mapped[int]
    project_digest: Mapped[str] = mapped_column(String(64))
    retention_version: Mapped[int] = mapped_column(BigInteger)
    retention_digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approval_digest: Mapped[str] = mapped_column(String(64))
    private_topic_id: Mapped[int | None] = mapped_column(BigInteger)
    private_reader_id: Mapped[int | None] = mapped_column(BigInteger)


class PendingAlbumMember(TypedDict):
    first: int
    latest: int
    intent: str
    revision_order: NotRequired[int]
    edited_at: NotRequired[str | None]


class AlbumAttempt(TypedDict):
    key: str
    through: int


class Cursor(Base):
    __tablename__ = "capture_cursors"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["capture_sources.workspace_id", "capture_sources.id"]
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    confirmed_through: Mapped[str | None] = mapped_column(String(255))
    initial_after: Mapped[int | None] = mapped_column(BigInteger)
    transport_through: Mapped[int | None] = mapped_column(BigInteger)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    has_gap: Mapped[bool]
    highest_seen: Mapped[int | None] = mapped_column(BigInteger)
    verified_later: Mapped[list[list[int]] | None] = mapped_column(JSONB)
    unsettled_albums: Mapped[dict[str, dict[str, PendingAlbumMember]] | None] = mapped_column(JSONB)
    album_attempts: Mapped[dict[str, AlbumAttempt] | None] = mapped_column(JSONB)
    generation: Mapped[int | None]


class Document(Base):
    __tablename__ = "capture_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id"], ["capture_sources.workspace_id", "capture_sources.id"]
        ),
        UniqueConstraint("workspace_id", "source_id", "external_key"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    external_key: Mapped[str] = mapped_column(String(255))
    retention_watermark: Mapped[int | None] = mapped_column(BigInteger)


class Revision(Base):
    __tablename__ = "capture_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            [
                "capture_documents.workspace_id",
                "capture_documents.source_id",
                "capture_documents.id",
            ],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id", "observed_predecessor_id"],
            [
                "capture_revisions.workspace_id",
                "capture_revisions.source_id",
                "capture_revisions.document_id",
                "capture_revisions.id",
            ],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "policy_ref"],
            ["capture_grants.workspace_id", "capture_grants.source_id", "capture_grants.id"],
        ),
        UniqueConstraint("workspace_id", "source_id", "id", "policy_ref"),
        UniqueConstraint("workspace_id", "source_id", "document_id", "id"),
        UniqueConstraint("workspace_id", "source_id", "document_id", "id", "policy_ref"),
        UniqueConstraint("workspace_id", "source_id", "document_id", "source_order", "policy_ref"),
        CheckConstraint(
            "(mode = 'analyze' AND body IS NOT NULL) OR (mode = 'reference' AND body IS NULL)",
            name="capture_revision_body",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    document_id: Mapped[UUID]
    policy_ref: Mapped[UUID]
    observed_predecessor_id: Mapped[UUID | None]
    source_order: Mapped[int] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retention_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history_pruned: Mapped[bool] = mapped_column(server_default=false())
    mode: Mapped[str] = mapped_column(String(16))
    origin: Mapped[str] = mapped_column(String(2048))
    local_only: Mapped[bool] = mapped_column(server_default=false())
    telegram_topic_id: Mapped[int | None] = mapped_column(BigInteger)
    body: Mapped[str | None] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))


class RetiredPosition(Base):
    __tablename__ = "capture_retired_positions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    document_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_order: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RetiredDelivery(Base):
    __tablename__ = "capture_retired_deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            ["capture_documents.workspace_id", "capture_documents.source_id", "capture_documents.id"],
            ondelete="CASCADE",
        ),
        Index("ix_retired_delivery_document", "workspace_id", "source_id", "document_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    delivery_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[UUID]


class Capture(Base):
    __tablename__ = "captures"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "project_id"], ["projects.workspace_id", "projects.id"],
            name="fk_captures_project",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id"],
            [
                "capture_documents.workspace_id",
                "capture_documents.source_id",
                "capture_documents.id",
            ],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "document_id", "revision_id", "policy_ref"],
            [
                "capture_revisions.workspace_id",
                "capture_revisions.source_id",
                "capture_revisions.document_id",
                "capture_revisions.id",
                "capture_revisions.policy_ref",
            ],
        ),
        UniqueConstraint("workspace_id", "source_id", "delivery_key"),
        Index(
            "ix_captures_document_order", "workspace_id", "source_id", "document_id", "source_order"
        ),
        UniqueConstraint("workspace_id", "manual_request_id", name="uq_captures_manual_request"),
        CheckConstraint("status IN ('accepted', 'unchanged')", name="capture_receipt_status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    document_id: Mapped[UUID]
    revision_id: Mapped[UUID]
    policy_ref: Mapped[UUID]
    delivery_key: Mapped[str] = mapped_column(String(255))
    receipt_digest: Mapped[str] = mapped_column(String(64))
    source_order: Mapped[int] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    owner_selected: Mapped[bool]
    project_id: Mapped[UUID | None]
    title: Mapped[str | None] = mapped_column(String(160))
    manual_request_id: Mapped[UUID | None]
    status: Mapped[str] = mapped_column(String(16))
    late: Mapped[bool]


class Job(Base):
    __tablename__ = "capture_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            [
                "capture_revisions.workspace_id",
                "capture_revisions.source_id",
                "capture_revisions.id",
                "capture_revisions.policy_ref",
            ],
        ),
        UniqueConstraint("workspace_id", "source_id", "revision_id", "stage"),
        CheckConstraint(
            "state IN ('ready', 'running', 'done', 'failed')", name="capture_job_state"
        ),
        Index("ix_capture_jobs_claim", "state", "available_at", "lease_until"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID]
    revision_id: Mapped[UUID]
    policy_ref: Mapped[UUID]
    stage: Mapped[str] = mapped_column(String(32))
    generation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    state: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int]
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_key: Mapped[UUID | None]
    last_error: Mapped[str | None] = mapped_column(String(32))


class RetiredJobStage(Base):
    __tablename__ = "capture_retired_job_stages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id", "capture_revisions.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    stage: Mapped[str] = mapped_column(String(32), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger)


class ManualCaptureBinding(Base):
    __tablename__ = "manual_capture_bindings"

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID]
    policy_ref: Mapped[UUID]
