"""Use confirmed page changes without modifying earlier proposal documents."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, or_, select
from sqlalchemy.orm import Session, aliased

from second_brain.analysis.fetch import FetchedDocument
from second_brain.analysis.pdf import PDF_TYPE
from second_brain.db import Project
from second_brain.decision_models import (
    Idea,
    LinkedObservation,
    Proposal,
    ProposalContent,
    ProposalDocument,
)
from second_brain.jobs import LINKED_ANALYSIS, enqueue_analysis_update
from second_brain.policy import EvidenceRef

RecheckStatus = Literal["unchanged", "changed", "unavailable"]


def linked_observations(db: Session, evidence: EvidenceRef) -> dict[str, LinkedObservation]:
    scope = evidence.scope
    rows = db.scalars(select(LinkedObservation).where(
        LinkedObservation.workspace_id == scope.workspace_id,
        LinkedObservation.source_id == scope.source_id,
        LinkedObservation.revision_id == evidence.revision_id,
        LinkedObservation.policy_ref == scope.policy_ref,
    ).order_by(LinkedObservation.requested_url))
    return {row.requested_url: row for row in rows}


def current_linked_citations() -> Select[tuple[ProposalDocument]]:
    latest = aliased(Proposal)
    newer = select(latest.version).where(
        latest.workspace_id == ProposalContent.workspace_id, latest.idea_id == ProposalContent.idea_id,
        latest.version > ProposalContent.version,
    ).correlate(ProposalContent).exists()
    return (
        select(ProposalDocument).join(ProposalContent, and_(
            ProposalContent.workspace_id == ProposalDocument.workspace_id,
            ProposalContent.idea_id == ProposalDocument.idea_id,
            ProposalContent.version == ProposalDocument.version,
        )).join(Idea, and_(
            Idea.workspace_id == ProposalContent.workspace_id, Idea.id == ProposalContent.idea_id,
        )).join(Project, and_(
            Project.workspace_id == Idea.workspace_id, Project.id == Idea.project_id,
            Project.confirmed_revision == Idea.project_revision,
        )).where(Project.archived_at.is_(None), ~newer, ProposalDocument.telegram_message_id.is_(None))
    )


def observation_scope(workspace_id: UUID, source_id: UUID, revision_id: UUID, policy_ref: UUID) -> ColumnElement[bool]:
    return and_(
        ProposalContent.workspace_id == workspace_id, ProposalContent.source_id == source_id,
        ProposalContent.revision_id == revision_id, ProposalContent.policy_ref == policy_ref,
    )


def links_to_reanalyze(db: Session, evidence: EvidenceRef) -> set[str]:
    scope = evidence.scope
    return set(db.scalars(
        current_linked_citations().with_only_columns(ProposalDocument.requested_url)
        .join(LinkedObservation, and_(
            LinkedObservation.workspace_id == ProposalContent.workspace_id,
            LinkedObservation.source_id == ProposalContent.source_id,
            LinkedObservation.revision_id == ProposalContent.revision_id,
            LinkedObservation.policy_ref == ProposalContent.policy_ref,
            LinkedObservation.requested_url == ProposalDocument.requested_url,
            LinkedObservation.generation > ProposalDocument.observation,
            LinkedObservation.generation > LinkedObservation.reviewed_generation,
        )).where(observation_scope(scope.workspace_id, scope.source_id, evidence.revision_id, scope.policy_ref))
    ))


def record_recheck(
    db: Session, evidence: EvidenceRef, documents: tuple[ProposalDocument, ...],
    observed: dict[str, FetchedDocument], current: dict[str, LinkedObservation], *, background: bool,
) -> dict[int, RecheckStatus]:
    """Compare fetched results and enqueue a single versioned analysis under the source lock."""
    scope = evidence.scope
    checks: dict[int, RecheckStatus] = {}
    advanced = False
    for document in documents:
        if document.telegram_message_id is not None:
            continue
        fresh = observed.get(document.requested_url)
        if fresh is None:
            checks[document.ordinal] = "unavailable"
            continue
        latest = current.get(document.requested_url)
        same_citations = current_linked_citations().where(
            observation_scope(scope.workspace_id, scope.source_id, evidence.revision_id, scope.policy_ref),
            ProposalDocument.requested_url == document.requested_url,
        )
        if fresh.media_type == PDF_TYPE and not fresh.pdf_scan_checked and (
            document.pdf_ocr_pages or (latest is not None and latest.pdf_ocr_pages) or db.scalar(
                same_citations.with_only_columns(ProposalDocument.ordinal)
                .where(ProposalDocument.pdf_ocr_pages.is_not(None)).limit(1),
            ) is not None
        ):
            checks[document.ordinal] = "unavailable"
            continue
        digest, pages, ocr = fresh.digest, fresh.stored_pdf_pages(), fresh.stored_pdf_ocr()
        observed_edition = (digest, fresh.final_url, pages, ocr)
        changed = observed_edition != (document.digest, document.final_url, document.pdf_pages, document.pdf_ocr_pages)
        if latest is not None:
            advance = observed_edition != (latest.digest, latest.final_url, latest.pdf_pages, latest.pdf_ocr_pages)
        else:
            advance = changed or db.scalar(same_citations.with_only_columns(ProposalDocument.ordinal).where(
                or_(ProposalDocument.digest != digest, ProposalDocument.final_url != fresh.final_url,
                    ProposalDocument.pdf_pages.is_distinct_from(pages),
                    ProposalDocument.pdf_ocr_pages.is_distinct_from(ocr)),
            ).limit(1)) is not None
        stale = latest is not None and latest.generation > document.observation
        checks[document.ordinal] = "changed" if changed or advance or stale else "unchanged"
        if advance:
            advanced = True
            if latest is None:
                latest = LinkedObservation(
                    workspace_id=scope.workspace_id, source_id=scope.source_id,
                    revision_id=evidence.revision_id, policy_ref=scope.policy_ref,
                    requested_url=document.requested_url, generation=0,
                )
                db.add(latest)
            latest.generation += 1
            latest.background = background
            latest.final_url = fresh.final_url
            latest.media_type = fresh.media_type
            latest.fetched_at = fresh.fetched_at
            latest.text = fresh.text
            latest.digest = digest
            latest.pdf_pages = pages
            latest.pdf_ocr_pages = ocr
    if advanced:
        enqueue_analysis_update(db, evidence, LINKED_ANALYSIS, now=datetime.now(UTC))
    return checks
