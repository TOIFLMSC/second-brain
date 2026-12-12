"""Write a proposal edition through the existing decision log."""

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session, aliased

from second_brain.capture_models import Revision
from second_brain.db import Project
from second_brain.decision_models import Idea, Proposal, ProposalContent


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


def material_change_after(revision: type[Revision]) -> ColumnElement[bool]:
    later = aliased(Revision)
    return select(later.id).where(
        later.workspace_id == revision.workspace_id, later.source_id == revision.source_id,
        later.document_id == revision.document_id, later.source_order > revision.source_order,
        or_(later.digest != revision.digest, later.policy_ref != revision.policy_ref),
    ).correlate(revision).exists()


def current_evidence(db: Session, workspace_id: UUID, source_id: UUID, revision_id: UUID) -> bool:
    return db.scalar(select(Revision.id).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.id == revision_id,
        ~material_change_after(Revision),
    )) is not None


def current_grounded_proposal(db: Session, idea: Idea, content: ProposalContent) -> bool:
    if content.analysis_provider is None:
        return True
    project = db.get(Project, (idea.workspace_id, idea.project_id))
    return (
        project is not None and project.confirmed_revision == idea.project_revision
        and current_evidence(db, idea.workspace_id, content.source_id, content.revision_id)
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
