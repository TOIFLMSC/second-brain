from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Select, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.db import Db, ProjectSnapshot
from second_brain.decision_models import Decision, DecisionDetail, Idea, Proposal, ProposalContent
from second_brain.ideas import Description, idea_proposals, readable_content, settings_for
from second_brain.projects import lock_project, require_active_project
from second_brain.proposal_store import current_grounded_proposal
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import checked_journal, proposal_available
from second_brain.source_access import lock_source

router = APIRouter(prefix="/decisions")


class DeclineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: UUID
    expected_version: int = Field(strict=True, gt=0, le=2**31 - 1)
    action_key: UUID
    reason: Description | None = None
    project_constraint_index: int | None = Field(default=None, strict=True, ge=0, lt=30)
    return_condition: Description

    @model_validator(mode="after")
    def one_reason(self) -> Self:
        if (self.reason is None) == (self.project_constraint_index is None):
            raise ValueError("Provide a reason or select a constraint from the confirmed project")
        return self


class DecisionView(BaseModel):
    id: UUID
    idea_id: UUID | None
    proposal_id: UUID | None
    version: int | None
    decided_at: datetime
    status: Literal["declined"] = "declined"
    evidence_status: Literal["available", "unavailable"]
    title: str | None = None
    reason: str | None = None
    return_condition: str | None = None
    project_name: str | None = None


def snapshot_constraint(db: Session, idea: Idea, index: int) -> str:
    snapshot = db.get(ProjectSnapshot, (idea.workspace_id, idea.project_id, idea.project_revision))
    if snapshot is None or index >= len(snapshot.constraints):
        raise HTTPException(422, "Project constraint unavailable")
    return snapshot.constraints[index]


def stored_decision(
    db: Session, workspace_id: UUID, action_key: UUID
) -> Decision | None:
    return db.scalar(
        select(Decision).where(
            Decision.workspace_id == workspace_id, Decision.action_key == action_key
        )
    )


def view_decision(
    db: Session, receipt: Decision, idea: Idea, content: ProposalContent | None
) -> DecisionView:
    key = (receipt.workspace_id, receipt.idea_id, receipt.version)
    detail = db.get(DecisionDetail, key) if content is not None else None
    constraint = (
        snapshot_constraint(db, idea, receipt.project_constraint_index)
        if receipt.project_constraint_index is not None
        else None
    )
    if detail is None or content is None:
        return DecisionView(
            id=receipt.id,
            idea_id=None,
            proposal_id=None,
            version=None,
            decided_at=receipt.decided_at.astimezone(UTC),
            evidence_status="unavailable",
            reason=constraint,
        )
    proposal = db.get(Proposal, key)
    if proposal is None:
        raise RuntimeError("Decision points to a missing proposal")
    passport = db.get(ProjectSnapshot, (idea.workspace_id, idea.project_id, idea.project_revision))
    return DecisionView(
        id=receipt.id,
        idea_id=receipt.idea_id,
        proposal_id=proposal.id,
        version=receipt.version,
        decided_at=receipt.decided_at.astimezone(UTC),
        evidence_status="available",
        title=content.title,
        reason=constraint if constraint is not None else detail.reason,
        return_condition=detail.return_condition,
        project_name=passport.name if passport is not None else None,
    )


def read_receipt(
    db: Session, config: JournalConfig | None, receipt: Decision, idea: Idea
) -> DecisionView:
    content = readable_content(db, config, idea, receipt.version)
    return view_decision(db, receipt, idea, content)


def receipt_rows(workspace_id: UUID) -> Select[tuple[Decision, Idea]]:
    return select(Decision, Idea).join(
        Idea, (Decision.workspace_id == Idea.workspace_id) & (Decision.idea_id == Idea.id),
    ).where(Decision.workspace_id == workspace_id)


def verify_repeat(
    db: Session, receipt: Decision, idea: Idea, body: DeclineRequest, content: ProposalContent
) -> DecisionView:
    if (receipt.idea_id, receipt.version, receipt.project_constraint_index) != (
        idea.id, body.expected_version, body.project_constraint_index
    ):
        raise HTTPException(409, "Action key was already used")
    result = view_decision(db, receipt, idea, content)
    if (
        result.return_condition != body.return_condition
        or (body.reason is not None and result.reason != body.reason)
    ):
        raise HTTPException(409, "Action key was already used")
    return result


@router.post("", status_code=201)
def decline_proposal(
    body: DeclineRequest, db: Db, identity: MutationIdentity, request: Request, response: Response
) -> DecisionView:
    config = settings_for(request).revocations
    lock_owner_session(db, identity.token_digest)
    journal, snapshot = checked_journal(db, config, identity.workspace_id)
    result, created = record_decline(db, config, identity.workspace_id, body)
    content = db.get(ProposalContent, (identity.workspace_id, result.idea_id, result.version))
    if content is None:
        raise HTTPException(404, "Proposal unavailable")
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        if not proposal_available(db, snapshot, content, now=datetime.now(UTC)):
            raise HTTPException(404, "Proposal unavailable")
        if created:
            db.commit()
    response.headers["Cache-Control"] = "no-store"
    if not created:
        response.status_code = 200
    return result


def record_decline(
    db: Session, config: JournalConfig | None, workspace_id: UUID, body: DeclineRequest
) -> tuple[DecisionView, bool]:
    """Record an authorized decline inside the caller's transaction."""
    proposal = db.scalar(
        select(Proposal).where(Proposal.workspace_id == workspace_id, Proposal.id == body.proposal_id)
    )
    if proposal is None:
        raise HTTPException(404, "Proposal unavailable")
    idea = db.get(Idea, (workspace_id, proposal.idea_id))
    if idea is None:
        raise RuntimeError("Proposal points to a missing idea")
    lock_source(db, workspace_id, idea.source_id)
    content = readable_content(db, config, idea, proposal.version)
    if content is None:
        raise HTTPException(404, "Proposal unavailable")

    latest = db.scalar(idea_proposals(idea).limit(1))
    if latest is None:
        raise RuntimeError("Idea has no proposal")
    if proposal.version != body.expected_version:
        raise HTTPException(409, {"code": "stale_proposal", "current_version": latest.version})
    existing = stored_decision(db, workspace_id, body.action_key)
    if existing is not None:
        return verify_repeat(db, existing, idea, body, content), False
    if latest.version != proposal.version:
        raise HTTPException(409, {"code": "stale_proposal", "current_version": latest.version})
    if content.missing_evidence is not None:
        raise HTTPException(409, {"code": "insufficient_evidence"})
    require_active_project(lock_project(db, workspace_id, idea.project_id))
    content = readable_content(db, config, idea, proposal.version)
    if content is None:
        raise HTTPException(404, "Proposal unavailable")
    if not current_grounded_proposal(db, idea, content):
        raise HTTPException(409, {"code": "stale_evidence"})
    if body.project_constraint_index is not None:
        snapshot_constraint(db, idea, body.project_constraint_index)
    previous = db.get(Decision, (workspace_id, idea.id, proposal.version))
    if previous is not None:
        return view_decision(db, previous, idea, content), False

    receipt = db.scalar(
        insert(Decision).values(
            workspace_id=workspace_id,
            idea_id=idea.id,
            version=proposal.version,
            id=uuid4(),
            action_key=body.action_key,
            decided_at=datetime.now(UTC),
            project_constraint_index=body.project_constraint_index,
        ).on_conflict_do_nothing().returning(Decision)
    )
    if receipt is None:
        existing = stored_decision(db, workspace_id, body.action_key)
        if existing is None:
            raise HTTPException(409, "A decision already exists for this proposal")
        return verify_repeat(db, existing, idea, body, content), False
    db.add(
        DecisionDetail(
            workspace_id=workspace_id,
            idea_id=idea.id,
            version=proposal.version,
            reason=body.reason,
            return_condition=body.return_condition,
        )
    )
    db.flush()
    return view_decision(db, receipt, idea, content), True


@router.get("")
def list_decisions(
    db: Db,
    identity: OwnerIdentity,
    request: Request,
    response: Response,
    q: Annotated[str, Query(max_length=200)] = "",
    day: Annotated[date | None, Query(alias="date")] = None,
    as_of: AwareDatetime | None = None,
) -> list[DecisionView]:
    config = settings_for(request).revocations
    checked_journal(db, config, identity.workspace_id)
    statement = receipt_rows(identity.workspace_id)
    if day is not None:
        start = datetime.combine(day, time.min, tzinfo=UTC)
        statement = statement.where(Decision.decided_at >= start)
        if day < date.max:
            statement = statement.where(Decision.decided_at < start + timedelta(days=1))
    if as_of is not None:
        statement = statement.where(Decision.decided_at <= as_of)
    rows = db.execute(statement.order_by(Decision.decided_at.desc(), Decision.id.desc())).all()
    # Finish waiting for source locks before checking the validity of any grant.
    for source_id in sorted({idea.source_id for _, idea in rows}):
        lock_source(db, identity.workspace_id, source_id)
    selected = {}
    for receipt, idea in rows:
        content = readable_content(db, config, idea, receipt.version)
        selected[receipt.id] = view_decision(db, receipt, idea, content)
    query = q.strip().casefold()
    response.headers["Cache-Control"] = "no-store"
    return [
        selected[receipt.id] for receipt, _ in rows
        if not query or query in (selected[receipt.id].reason or "").casefold()
    ]


@router.get("/{decision_id}")
def get_decision(
    decision_id: UUID,
    db: Db,
    identity: OwnerIdentity,
    request: Request,
    response: Response,
) -> DecisionView:
    row = db.execute(receipt_rows(identity.workspace_id).where(Decision.id == decision_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Decision unavailable")
    receipt, idea = row
    response.headers["Cache-Control"] = "no-store"
    return read_receipt(db, settings_for(request).revocations, receipt, idea)
