"""Recheck the owner's prior decision against new evidence inside the local store."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from second_brain.analysis.extract import AnalysisInput, EvidenceFragment, GroundedProposal
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.capture_models import PilotSourceGrant, RetiredPosition, Revision, Source
from second_brain.db import ProjectSnapshot
from second_brain.decision_models import (
    Decision,
    DecisionDetail,
    Idea,
    ProposalContent,
    ProposalDocument,
)
from second_brain.policy import AccessMode
from second_brain.retention_access import proposal_uses_media, retention_observed, retention_visible
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal, proposal_available
from second_brain.telegram.models import TelegramPdfSnapshot

RevisitState = Literal["condition_observed", "awaiting_condition", "constraint_active"]


@dataclass(frozen=True)
class Revisit:
    state: RevisitState
    decision_id: UUID | None = None
    proof_ordinal: int | None = None


def canonical(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def statement(text: str) -> str:
    normalized = canonical(text)
    if normalized.endswith(("?", "...", "!!")):
        return ""
    return normalized.rstrip(".!").rstrip()


def covered_statement(source: str, start: int, end: int, target: str) -> bool:
    # Additional sentences can negate or quote the nominal match. An isolated
    # source assertion can be checked locally without guessing its wider meaning.
    first = len(source) - len(source.lstrip())
    last = len(source.rstrip().rstrip(".!"))
    return start <= first and last <= end and statement(source) == target


def lines_of(snapshot: OCRSnapshot) -> list[str]:
    return [str(line["text"]) for line in snapshot.lines]


def source_span(
    db: Session, revision: Revision, request: AnalysisInput, evidence: EvidenceFragment,
    since: datetime,
) -> tuple[str, int, int] | None:
    if evidence.ocr is not None:
        snapshot = db.get(OCRSnapshot, (
            revision.workspace_id, revision.source_id, revision.id,
            evidence.ocr.image_digest, evidence.ocr.version,
        ))
        if snapshot is None or snapshot.policy_ref != revision.policy_ref or snapshot.created_at <= since:
            return None
        lines = lines_of(snapshot)
        if not 0 < evidence.ocr.line <= len(lines):
            return None
        ref_start = sum(len(line) + 1 for line in lines[:evidence.ocr.line - 1])
        return "\n".join(lines), ref_start + evidence.start, ref_start + evidence.end
    if evidence.document is not None:
        document = request.documents[evidence.document - 1].snapshot
        if document.fetched_at <= since:
            return None
        source = document.text
    else:
        if revision.observed_at <= since:
            return None
        if revision.local_only and db.get(PilotSourceGrant, (revision.workspace_id, revision.source_id)) is not None:
            # Point reads use 1 for the original and the Telegram edit timestamp for later editions.
            reported = revision.occurred_at.timestamp() if revision.source_order == 1 else revision.source_order
            if reported <= since.timestamp():
                return None
        source = revision.body or ""
    return source, evidence.start, evidence.end


def novelty_unproven(
    db: Session, revision: Revision, since: datetime, target: str, snapshot: JournalSnapshot, now: datetime,
) -> bool:
    # Look for the full old assertion even when an abbreviation or a heading
    # precedes it. A question or a negation in the same sentence is different.
    reported = re.compile(r"(?:\A|(?<=[.!?])\s+)" + re.escape(target) + r"(?=$|[.!](?:\s|$))")

    def contains(text: str) -> bool:
        return reported.search(canonical(text)) is not None or any(
            reported.search(canonical(line)) is not None for line in text.splitlines()
        )

    # The caller already checked the old grant. This query stays within that
    # policy and document, including editions that were known before the refusal.
    history = select(Revision.id).join(Source, and_(
        Revision.workspace_id == Source.workspace_id, Revision.source_id == Source.id,
    )).where(
        Revision.workspace_id == revision.workspace_id, Revision.source_id == revision.source_id,
        Revision.document_id == revision.document_id, Revision.policy_ref == revision.policy_ref,
        Revision.mode == AccessMode.ANALYZE,
    )
    earlier = history.where(Revision.observed_at <= since)
    if snapshot.retention:
        # If part of the old record is unreadable, absence cannot prove novelty.
        if db.scalar(select(RetiredPosition.source_order).where(
            RetiredPosition.workspace_id == revision.workspace_id, RetiredPosition.source_id == revision.source_id,
            RetiredPosition.document_id == revision.document_id, RetiredPosition.first_observed_at <= since,
        ).limit(1)) is not None:
            return True
        observed = retention_observed(snapshot, Revision)
        material = retention_visible(snapshot, observed, Source.kind, now=now, use="material")
        derived = retention_visible(snapshot, observed, Source.kind, now=now, use="derived")
        media = retention_visible(snapshot, observed, Source.kind, now=now, use="media_derived")
        if db.scalar(earlier.where(or_(~material, Revision.history_pruned)).limit(1)) is not None:
            return True
        expired_derived = history.where(~derived)
        expired_media = history.where(~media)
        if db.scalar(select(ProposalDocument.ordinal).join(ProposalContent, and_(
            ProposalContent.workspace_id == ProposalDocument.workspace_id,
            ProposalContent.idea_id == ProposalDocument.idea_id,
            ProposalContent.version == ProposalDocument.version,
        )).where(
            ProposalContent.workspace_id == revision.workspace_id, ProposalContent.source_id == revision.source_id,
            ProposalContent.policy_ref == revision.policy_ref, ProposalDocument.fetched_at <= since,
            or_(ProposalContent.revision_id.in_(expired_derived), and_(
                ProposalContent.revision_id.in_(expired_media), proposal_uses_media(),
            )),
        ).limit(1)) is not None:
            return True
        if db.scalar(select(OCRSnapshot.version).where(
            OCRSnapshot.workspace_id == revision.workspace_id, OCRSnapshot.source_id == revision.source_id,
            OCRSnapshot.revision_id.in_(expired_media), OCRSnapshot.created_at <= since,
        ).limit(1)) is not None:
            return True
        if db.scalar(select(TelegramPdfSnapshot.message_id).where(
            TelegramPdfSnapshot.workspace_id == revision.workspace_id, TelegramPdfSnapshot.source_id == revision.source_id,
            TelegramPdfSnapshot.revision_id.in_(expired_media), TelegramPdfSnapshot.fetched_at <= since,
        ).limit(1)) is not None:
            return True
    bodies = db.scalars(earlier.with_only_columns(Revision.body))
    if any(text is not None and contains(text) for text in bodies):
        return True
    documents = db.scalars(select(ProposalDocument.text).join(ProposalContent, and_(
        ProposalContent.workspace_id == ProposalDocument.workspace_id,
        ProposalContent.idea_id == ProposalDocument.idea_id,
        ProposalContent.version == ProposalDocument.version,
    )).where(
        ProposalContent.workspace_id == revision.workspace_id, ProposalContent.source_id == revision.source_id,
        ProposalContent.policy_ref == revision.policy_ref, ProposalContent.revision_id.in_(history),
        ProposalDocument.fetched_at <= since,
    ))
    if any(contains(text) for text in documents):
        return True
    native_pdfs = db.scalars(select(TelegramPdfSnapshot.text).where(
        TelegramPdfSnapshot.workspace_id == revision.workspace_id, TelegramPdfSnapshot.source_id == revision.source_id,
        TelegramPdfSnapshot.revision_id.in_(history), TelegramPdfSnapshot.fetched_at <= since,
    ))
    if any(contains(text) for text in native_pdfs):
        return True
    snapshots = db.scalars(select(OCRSnapshot).where(
        OCRSnapshot.workspace_id == revision.workspace_id, OCRSnapshot.source_id == revision.source_id,
        OCRSnapshot.policy_ref == revision.policy_ref, OCRSnapshot.revision_id.in_(history),
        OCRSnapshot.created_at <= since,
    ))
    return any(contains("\n".join(lines_of(image))) for image in snapshots)


def revisit_decision(
    db: Session, config: JournalConfig, revision: Revision, request: AnalysisInput,
    candidate: GroundedProposal,
) -> Revisit | None:
    project_id = candidate.proposal.project_id
    previous = db.execute(select(Decision, Idea).join(Idea, and_(
        Idea.workspace_id == Decision.workspace_id, Idea.id == Decision.idea_id,
    )).where(
        Idea.workspace_id == revision.workspace_id, Idea.source_id == revision.source_id,
        Idea.document_id == revision.document_id, Idea.project_id == project_id,
    ).order_by(Decision.decided_at.desc(), Decision.id.desc()).limit(1)).one_or_none()
    if previous is None:
        return None
    receipt, old_idea = previous
    key = (receipt.workspace_id, receipt.idea_id, receipt.version)
    _, snapshot = checked_journal(db, config, revision.workspace_id)
    now = datetime.now(UTC)
    content = db.get(ProposalContent, key)
    if (
        content is None or content.source_id != revision.source_id or content.policy_ref != revision.policy_ref
        or not proposal_available(db, snapshot, content, now=now)
    ):
        return Revisit("awaiting_condition")
    pending = Revisit("awaiting_condition", receipt.id)

    if receipt.project_constraint_index is not None:
        original = db.get(ProjectSnapshot, (old_idea.workspace_id, project_id, old_idea.project_revision))
        if original is None or receipt.project_constraint_index >= len(original.constraints):
            return pending
        constraint = canonical(original.constraints[receipt.project_constraint_index])
        current = next(project for project in request.projects if project.id == project_id)
        if any(canonical(item) == constraint for item in current.constraints):
            return Revisit("constraint_active", receipt.id)

    detail = db.get(DecisionDetail, key)
    condition = statement(detail.return_condition) if detail is not None else ""
    if not condition:
        return pending
    for ordinal, evidence in enumerate(candidate.fragments, 1):
        span = source_span(db, revision, request, evidence, receipt.decided_at)
        if span is not None and covered_statement(*span, condition):
            if not novelty_unproven(db, revision, receipt.decided_at, condition, snapshot, now):
                return Revisit("condition_observed", receipt.id, ordinal)
            return pending
    return pending
