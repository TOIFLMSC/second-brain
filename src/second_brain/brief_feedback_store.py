"""Apply durable owner feedback before picking one proposal per event."""

import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from second_brain.analysis.redaction import redacted
from second_brain.analysis.revisit import canonical
from second_brain.brief_events import Event, RevisionKey
from second_brain.brief_models import BriefFeedback
from second_brain.decision_models import ProposalFragment

if TYPE_CHECKING:
    from second_brain.brief import Candidate

type FeedbackAction = Literal["known", "not_project", "tried", "later", "feed"]
type FindingKey = tuple[UUID, UUID, UUID]


def lock_feedback(db: Session, workspace_id: UUID) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"second-brain:brief-feedback:{workspace_id}",
    }).close()


def feedback_sequence(db: Session, workspace_id: UUID) -> int:
    return db.scalar(select(func.max(BriefFeedback.sequence)).where(BriefFeedback.workspace_id == workspace_id)) or 0


def digest_text(value: str) -> str | None:
    # Changes in a link, casing or repeated whitespace do not add a claim.
    normalized = canonical(re.sub(r"~+", " ", redacted(value))).rstrip(".! ")
    return sha256(normalized.encode()).hexdigest() if normalized else None


@dataclass(frozen=True, order=True)
class BasisEvidence:
    admitted_at: datetime
    key: RevisionKey


def event_basis(db: Session, candidate: "Candidate", event: Event) -> dict[str, BasisEvidence]:
    content = candidate.content
    proofs: dict[str, BasisEvidence] = {}

    def remember(value: str | None, proof: BasisEvidence) -> None:
        key = digest_text(value or "")
        if key is not None:
            proofs[key] = min(proofs.get(key, proof), proof)

    primary_actors = {item.actor_scope for item, role in event.publications if role == "primary"}
    for item, role in event.publications:
        if not item.analyze:
            continue
        seen = item.revision.observed_at
        if role == "primary":
            remember(item.revision.body, BasisEvidence(seen, item.key))
            if not item.revision.body and item.key == (content.source_id, content.revision_id):
                fragments = db.scalars(select(ProposalFragment.quote).where(
                    ProposalFragment.workspace_id == content.workspace_id, ProposalFragment.idea_id == content.idea_id,
                    ProposalFragment.version == content.version,
                ))
                for quotation in fragments:
                    remember(quotation, BasisEvidence(max(seen, candidate.proposal.published_at), item.key))
        elif role in ("supports", "challenges") and item.actor_scope not in primary_actors:
            admitted_at = max(seen, item.related_at) if item.related_at is not None else seen
            remember(item.revision.body, BasisEvidence(admitted_at, item.key))
    return proofs


@dataclass(frozen=True)
class FeedbackState:
    sequence: int
    findings: dict[FindingKey, BriefFeedback]
    events: dict[tuple[UUID, UUID], BriefFeedback]
    preferences: dict[tuple[UUID, UUID], BriefFeedback]

    def finding(self, candidate: "Candidate") -> BriefFeedback | None:
        project = candidate.project.project_id
        edition = candidate.material.revision
        matches = (
            self.findings.get((project, edition.source_id, edition.document_id)),
            self.events.get((project, candidate.event_id)),
        )
        return max((row for row in matches if row is not None), key=lambda row: row.sequence, default=None)


def load_feedback(db: Session, workspace_id: UUID) -> FeedbackState:
    rows = list(db.scalars(select(BriefFeedback).where(BriefFeedback.workspace_id == workspace_id)
                           .order_by(BriefFeedback.sequence)))
    cancelled = {row.undo_id for row in rows if row.undo_id is not None}
    findings = {}
    preferences = {}
    for row in rows:
        if row.action == "undo" or row.id in cancelled:
            continue
        if row.action == "feed":
            preferences[(row.project_id, row.feed_id)] = row
        else:
            findings[(row.project_id, row.source_id, row.document_id)] = row
    events = {(row.project_id, row.event_id): row for row in sorted(findings.values(), key=lambda row: row.sequence)}
    return FeedbackState(rows[-1].sequence if rows else 0, findings, events, preferences)


@dataclass(frozen=True)
class FeedbackChoice:
    hidden: bool = False
    demoted: bool = False
    returns_at: datetime | None = None
    return_evidence: RevisionKey | None = None


def feedback_choice(
    db: Session, state: FeedbackState, candidate: "Candidate", event: Event, cutoff: datetime,
) -> FeedbackChoice:
    lowered = False
    if state.preferences:
        lowered = (candidate.project.project_id, candidate.material.revision.source_id) in state.preferences
    row = state.finding(candidate)
    if row is None:
        return FeedbackChoice(demoted=lowered)
    if row.action == "not_project":
        return FeedbackChoice(hidden=True)
    if row.action == "tried" and digest_text(candidate.content.next_step) == row.check_digest:
        return FeedbackChoice(hidden=True)
    novel = min((proof for key, proof in event_basis(db, candidate, event).items()
                 if key not in row.basis and row.recorded_at < proof.admitted_at <= cutoff), default=None)
    if novel is None:
        return FeedbackChoice(hidden=True)
    if row.action != "later":
        return FeedbackChoice(demoted=lowered)
    due = max(novel.admitted_at, row.return_at) if row.return_at is not None else novel.admitted_at
    return FeedbackChoice(hidden=due > cutoff, demoted=lowered, returns_at=due, return_evidence=novel.key)
