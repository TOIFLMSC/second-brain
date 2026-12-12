"""Use confirmed page changes without modifying earlier proposal documents."""

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from second_brain.db import Project
from second_brain.decision_models import (
    Idea,
    LinkedObservation,
    Proposal,
    ProposalContent,
    ProposalDocument,
)
from second_brain.policy import EvidenceRef


def linked_observations(db: Session, evidence: EvidenceRef) -> dict[str, LinkedObservation]:
    scope = evidence.scope
    rows = db.scalars(select(LinkedObservation).where(
        LinkedObservation.workspace_id == scope.workspace_id,
        LinkedObservation.source_id == scope.source_id,
        LinkedObservation.revision_id == evidence.revision_id,
        LinkedObservation.policy_ref == scope.policy_ref,
    ).order_by(LinkedObservation.requested_url))
    return {row.requested_url: row for row in rows}


def links_to_reanalyze(db: Session, evidence: EvidenceRef) -> set[str]:
    scope = evidence.scope
    latest = aliased(Proposal)
    newer = select(latest.version).where(
        latest.workspace_id == ProposalContent.workspace_id, latest.idea_id == ProposalContent.idea_id,
        latest.version > ProposalContent.version,
    ).correlate(ProposalContent).exists()
    return set(db.scalars(
        select(ProposalDocument.requested_url).join(ProposalContent, and_(
            ProposalContent.workspace_id == ProposalDocument.workspace_id,
            ProposalContent.idea_id == ProposalDocument.idea_id,
            ProposalContent.version == ProposalDocument.version,
        )).join(LinkedObservation, and_(
            LinkedObservation.workspace_id == ProposalContent.workspace_id,
            LinkedObservation.source_id == ProposalContent.source_id,
            LinkedObservation.revision_id == ProposalContent.revision_id,
            LinkedObservation.policy_ref == ProposalContent.policy_ref,
            LinkedObservation.requested_url == ProposalDocument.requested_url,
            LinkedObservation.generation > ProposalDocument.observation,
        )).join(Idea, and_(
            Idea.workspace_id == ProposalContent.workspace_id, Idea.id == ProposalContent.idea_id,
        )).join(Project, and_(
            Project.workspace_id == Idea.workspace_id, Project.id == Idea.project_id,
            Project.confirmed_revision == Idea.project_revision,
        )).where(
            ProposalContent.workspace_id == scope.workspace_id, ProposalContent.source_id == scope.source_id,
            ProposalContent.revision_id == evidence.revision_id, ProposalContent.policy_ref == scope.policy_ref,
            Project.archived_at.is_(None), ~newer,
        )
    ))
