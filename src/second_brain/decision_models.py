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
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from second_brain.db import Base


class Idea(Base):
    __tablename__ = "ideas"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "project_id", "project_revision"],
            [
                "project_snapshots.workspace_id",
                "project_snapshots.project_id",
                "project_snapshots.revision",
            ],
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    project_id: Mapped[UUID]
    project_revision: Mapped[int]
    source_id: Mapped[UUID]
    document_id: Mapped[UUID]


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "idea_id"], ["ideas.workspace_id", "ideas.id"]),
        CheckConstraint("version > 0", name="proposal_positive_version"),
        UniqueConstraint("workspace_id", "id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    id: Mapped[UUID]
    source_order: Mapped[int] = mapped_column(BigInteger)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PilotAnalysisAttempt(Base):
    __tablename__ = "pilot_analysis_attempts"
    __table_args__ = (
        ForeignKeyConstraint(["workspace_id", "proposal_id"], ["proposals.workspace_id", "proposals.id"]),
        CheckConstraint(
            "state IN ('unknown', 'retryable', 'published', 'empty', 'discarded') "
            "AND (state = 'published') = (proposal_id IS NOT NULL)", name="pilot_analysis_attempt_state",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID] = mapped_column(primary_key=True)
    document_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_order: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    project_id: Mapped[UUID] = mapped_column(primary_key=True)
    project_revision: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    approval_digest: Mapped[str] = mapped_column(String(64))
    attempt_id: Mapped[UUID]
    state: Mapped[str] = mapped_column(String(16))
    proposal_id: Mapped[UUID | None]


class ProposalContent(Base):
    __tablename__ = "proposal_contents"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "idea_id", "version", "source_id", "revision_id",
            name="uq_proposal_content_revision",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposals.workspace_id", "proposals.idea_id", "proposals.version"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            [
                "capture_revisions.workspace_id",
                "capture_revisions.source_id",
                "capture_revisions.id",
                "capture_revisions.policy_ref",
            ],
            ondelete="CASCADE",
        ),
        Index(
            "ix_proposal_contents_evidence", "workspace_id", "source_id", "revision_id", "policy_ref"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "previous_decision_id"], ["decisions.workspace_id", "decisions.id"],
            name="fk_proposal_previous_decision",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version", "return_proof_ordinal"],
            ["proposal_fragments.workspace_id", "proposal_fragments.idea_id",
             "proposal_fragments.version", "proposal_fragments.ordinal"],
            name="fk_proposal_return_proof", deferrable=True, initially="DEFERRED", use_alter=True,
        ),
        CheckConstraint(
            "CASE WHEN revisit_state IS NULL THEN "
            "previous_decision_id IS NULL AND return_proof_ordinal IS NULL "
            "WHEN revisit_state = 'condition_observed' THEN "
            "previous_decision_id IS NOT NULL AND COALESCE(return_proof_ordinal > 0, false) "
            "WHEN revisit_state = 'constraint_active' THEN "
            "previous_decision_id IS NOT NULL AND return_proof_ordinal IS NULL "
            "ELSE revisit_state = 'awaiting_condition' AND return_proof_ordinal IS NULL END",
            name="proposal_revisit_fields",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    media_input: Mapped[bool | None]
    source_id: Mapped[UUID]
    revision_id: Mapped[UUID]
    policy_ref: Mapped[UUID]
    title: Mapped[str] = mapped_column(String(160))
    summary: Mapped[str] = mapped_column(String(2000))
    next_step: Mapped[str] = mapped_column(String(2000))
    missing_evidence: Mapped[str | None] = mapped_column(String(2000))
    analysis_provider: Mapped[str | None] = mapped_column(String(32))
    analysis_model: Mapped[str | None] = mapped_column(String(120))
    analysis_schema: Mapped[str | None] = mapped_column(String(40))
    ocr_generation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    counterargument: Mapped[str | None] = mapped_column(String(2000))
    uncertainty: Mapped[str | None] = mapped_column(String(2000))
    revisit_state: Mapped[str | None] = mapped_column(String(32))
    previous_decision_id: Mapped[UUID | None]
    return_proof_ordinal: Mapped[int | None]


class ProposalDocument(Base):
    __tablename__ = "proposal_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
        CheckConstraint("ordinal > 0", name="proposal_document_positive_ordinal"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    requested_url: Mapped[str] = mapped_column(String(2048))
    final_url: Mapped[str] = mapped_column(String(2048))
    media_type: Mapped[str] = mapped_column(String(32))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    text: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    observation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    pdf_pages: Mapped[list[dict[str, int]] | None] = mapped_column(JSONB(none_as_null=True))
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    pdf_ocr_pages: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB(none_as_null=True))


class LinkedObservation(Base):
    __tablename__ = "linked_observations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
        CheckConstraint("generation > 0", name="linked_observation_positive_generation"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    requested_url: Mapped[str] = mapped_column(String(2048), primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger)
    reviewed_generation: Mapped[int] = mapped_column(BigInteger, server_default="0")
    background: Mapped[bool] = mapped_column(server_default="false")
    final_url: Mapped[str] = mapped_column(String(2048))
    media_type: Mapped[str] = mapped_column(String(32))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    text: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    pdf_pages: Mapped[list[dict[str, int]] | None] = mapped_column(JSONB(none_as_null=True))
    pdf_ocr_pages: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB(none_as_null=True))


class LinkedRecheck(Base):
    __tablename__ = "linked_rechecks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "source_id", "revision_id", "policy_ref"],
            ["capture_revisions.workspace_id", "capture_revisions.source_id",
             "capture_revisions.id", "capture_revisions.policy_ref"],
            ondelete="CASCADE",
        ),
        CheckConstraint("(lease_key IS NULL) = (lease_until IS NULL)", name="linked_recheck_lease_pair"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    source_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision_id: Mapped[UUID] = mapped_column(primary_key=True)
    policy_ref: Mapped[UUID]
    requested_url: Mapped[str] = mapped_column(String(2048), primary_key=True)
    next_due: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_key: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str | None] = mapped_column(String(24))


class ProposalFragment(Base):
    __tablename__ = "proposal_fragments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version", "document_ordinal"],
            ["proposal_documents.workspace_id", "proposal_documents.idea_id",
             "proposal_documents.version", "proposal_documents.ordinal"],
            name="fk_fragment_document", ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version", "ocr_source_id", "ocr_revision_id"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version",
             "proposal_contents.source_id", "proposal_contents.revision_id"],
            name="fk_fragment_ocr_capture", ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "ocr_source_id", "ocr_revision_id", "ocr_image_digest", "ocr_version"],
            ["capture_ocr_snapshots.workspace_id", "capture_ocr_snapshots.source_id",
             "capture_ocr_snapshots.revision_id", "capture_ocr_snapshots.image_digest",
             "capture_ocr_snapshots.version"],
            name="fk_fragment_ocr_snapshot", ondelete="CASCADE",
        ),
        CheckConstraint(
            "num_nonnulls(ocr_source_id, ocr_revision_id, ocr_image_digest, ocr_version, ocr_line) = 0 OR "
            "(num_nonnulls(ocr_source_id, ocr_revision_id, ocr_image_digest, ocr_version, ocr_line) = 5 "
            "AND ocr_version > 0 AND ocr_line > 0 AND document_ordinal IS NULL)",
            name="proposal_fragment_ocr_range",
        ),
        CheckConstraint("ordinal > 0 AND start >= 0 AND \"end\" > start", name="proposal_fragment_range"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    document_ordinal: Mapped[int | None]
    ocr_source_id: Mapped[UUID | None]
    ocr_revision_id: Mapped[UUID | None]
    ocr_image_digest: Mapped[str | None] = mapped_column(String(64))
    ocr_version: Mapped[int | None]
    ocr_line: Mapped[int | None]
    start: Mapped[int]
    end: Mapped[int]
    quote: Mapped[str] = mapped_column(String(600))


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposals.workspace_id", "proposals.idea_id", "proposals.version"],
        ),
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "action_key"),
        CheckConstraint(
            "project_constraint_index BETWEEN 0 AND 29", name="decision_project_constraint_index"
        ),
        Index("ix_decisions_workspace_date", "workspace_id", "decided_at", "id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    id: Mapped[UUID]
    action_key: Mapped[UUID]
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    project_constraint_index: Mapped[int | None]


class DecisionDetail(Base):
    __tablename__ = "decision_details"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["decisions.workspace_id", "decisions.idea_id", "decisions.version"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "idea_id", "version"],
            ["proposal_contents.workspace_id", "proposal_contents.idea_id", "proposal_contents.version"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(primary_key=True)
    idea_id: Mapped[UUID] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    reason: Mapped[str | None] = mapped_column(String(2000))
    return_condition: Mapped[str] = mapped_column(String(2000))
