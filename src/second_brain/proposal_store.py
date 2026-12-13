"""Write a proposal edition through the existing decision log."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session, aliased

from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.capture_models import Job, PilotSourceGrant, RetiredJobStage, Revision
from second_brain.db import Project
from second_brain.decision_models import (
    Idea,
    LinkedObservation,
    Proposal,
    ProposalContent,
    ProposalDocument,
    ProposalFragment,
)
from second_brain.retention_access import positions_after


@dataclass(frozen=True)
class ProposalText:
    title: str
    summary: str
    next_step: str
    missing_evidence: str | None
    counterargument: str | None = None
    uncertainty: str | None = None
    analysis_provider: str | None = None
    analysis_model: str | None = None
    analysis_schema: str | None = None
    ocr_generation: int = 0
    revisit_state: str | None = None
    previous_decision_id: UUID | None = None
    return_proof_ordinal: int | None = None
    media_input: bool = False


def material_change_after(
    revision: type[Revision], *, exact: bool | ColumnElement[bool] = False, as_of: datetime | None = None,
) -> ColumnElement[bool]:
    later = aliased(Revision)
    newer = select(later.id).where(
        later.workspace_id == revision.workspace_id, later.source_id == revision.source_id,
        later.document_id == revision.document_id, later.source_order > revision.source_order,
    )
    if exact is not True:
        newer = newer.where(or_(exact, later.digest != revision.digest, later.policy_ref != revision.policy_ref))
    if as_of is not None:
        newer = newer.where(later.observed_at <= as_of, later.occurred_at <= as_of)
    return or_(newer.correlate(revision).exists(), positions_after(
        revision.workspace_id, revision.source_id, revision.document_id, revision.source_order,
    ))


def current_evidence(db: Session, workspace_id: UUID, source_id: UUID, revision_id: UUID, *, exact: bool = False) -> bool:
    return db.scalar(select(Revision.id).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.id == revision_id,
        ~material_change_after(Revision, exact=exact),
    )) is not None


def eligible_revision(db: Session, revision: Revision) -> bool:
    if not current_evidence(db, revision.workspace_id, revision.source_id, revision.id):
        return False
    # An out-of-order duplicate can have another prepare job even with identical text.
    successor = select(Revision.id).where(
        Revision.workspace_id == revision.workspace_id, Revision.source_id == revision.source_id,
        Revision.document_id == revision.document_id, Revision.source_order > revision.source_order,
    )
    stages = [select(stage.revision_id).where(
        stage.workspace_id == Revision.workspace_id, stage.source_id == Revision.source_id,
        stage.revision_id == Revision.id, stage.stage == "prepare",
    ).correlate(Revision).exists() for stage in (Job, RetiredJobStage)]
    return db.scalar(successor.where(or_(*stages)).limit(1)) is None


def ocr_superseded(content: type[ProposalContent]) -> ColumnElement[bool]:
    return select(ProposalFragment.ordinal).join(OCRSnapshot, and_(
        OCRSnapshot.workspace_id == ProposalFragment.workspace_id,
        OCRSnapshot.source_id == ProposalFragment.ocr_source_id,
        OCRSnapshot.revision_id == ProposalFragment.ocr_revision_id,
        OCRSnapshot.image_digest == ProposalFragment.ocr_image_digest,
        OCRSnapshot.version > ProposalFragment.ocr_version,
    )).where(
        ProposalFragment.workspace_id == content.workspace_id,
        ProposalFragment.idea_id == content.idea_id,
        ProposalFragment.version == content.version,
    ).correlate(content).exists()


def obsolete_linked_documents(content: type[ProposalContent]) -> ColumnElement[bool]:
    return select(ProposalDocument.ordinal).join(LinkedObservation, and_(
        LinkedObservation.workspace_id == ProposalDocument.workspace_id,
        LinkedObservation.requested_url == ProposalDocument.requested_url,
        LinkedObservation.generation > ProposalDocument.observation,
    )).where(
        ProposalDocument.workspace_id == content.workspace_id,
        ProposalDocument.idea_id == content.idea_id,
        ProposalDocument.version == content.version,
        ProposalDocument.telegram_message_id.is_(None),
        LinkedObservation.source_id == content.source_id,
        LinkedObservation.revision_id == content.revision_id,
        LinkedObservation.policy_ref == content.policy_ref,
    ).correlate(content).exists()


def current_grounded_proposal(db: Session, idea: Idea, content: ProposalContent) -> bool:
    if content.analysis_provider is None:
        return True
    project = db.get(Project, (idea.workspace_id, idea.project_id))
    pilot = db.get(PilotSourceGrant, (content.workspace_id, content.source_id)) is not None
    return (
        project is not None and project.confirmed_revision == idea.project_revision
        and current_evidence(db, idea.workspace_id, content.source_id, content.revision_id, exact=pilot)
        and db.scalar(select(ProposalContent.version).where(
            ProposalContent.workspace_id == content.workspace_id,
            ProposalContent.idea_id == content.idea_id,
            ProposalContent.version == content.version,
            ~ocr_superseded(ProposalContent),
            ~obsolete_linked_documents(ProposalContent),
        )) is not None
    )


def write_proposal(
    db: Session, idea: Idea, version: int, *, revision_id: UUID, policy_ref: UUID,
    source_order: int, text: ProposalText,
) -> tuple[Proposal, ProposalContent]:
    proposal = Proposal(
        workspace_id=idea.workspace_id, idea_id=idea.id, version=version, id=uuid4(),
        source_order=source_order, published_at=datetime.now(UTC),
    )
    db.add(proposal)
    db.flush()
    content = ProposalContent(
        workspace_id=idea.workspace_id, idea_id=idea.id, version=version, source_id=idea.source_id,
        revision_id=revision_id, policy_ref=policy_ref, **asdict(text),
    )
    db.add(content)
    return proposal, content
