"""Preview and record adjustments to the owner's daily brief."""

import hmac
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief import (
    BriefCard,
    BriefCursor,
    Candidate,
    day_bounds,
    eligible_candidates,
    event_cards,
    next_access_expiry,
)
from second_brain.brief_events import Event, assemble_events
from second_brain.brief_feedback_store import (
    FeedbackAction,
    digest_text,
    event_basis,
    feedback_choice,
    feedback_sequence,
    load_feedback,
    lock_feedback,
)
from second_brain.brief_models import BriefFeedback
from second_brain.capture_models import Source
from second_brain.db import Db, Project, ProjectSnapshot
from second_brain.decision_models import Idea, ProposalContent
from second_brain.ideas import settings_for
from second_brain.projects import lock_project
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, proposal_available
from second_brain.rss_models import RssSubscription
from second_brain.source_access import lock_source
from second_brain.sources import source_views

router = APIRouter(prefix="/brief/feedback")
CHANGED = "Brief card changed; review its current edition"


class FeedbackDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idea_id: UUID
    version: Annotated[int, Field(gt=0, le=2**31 - 1)]
    action: FeedbackAction
    not_before: date | None = None
    timezone: Annotated[str, Field(max_length=100)] = "Europe/Moscow"


class FeedbackCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    draft: FeedbackDraft
    fingerprint: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class UndoCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    receipt_id: UUID


class FeedbackPreview(BaseModel):
    fingerprint: str
    title: str
    project_name: str
    source_name: str
    affected_title: str | None
    unaffected_title: str | None
    return_at: datetime | None


class FeedbackReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    sequence: int
    action: str
    idea_id: UUID
    version: int
    project_id: UUID
    recorded_at: datetime
    return_at: datetime | None
    undo_id: UUID | None

    @field_serializer("recorded_at", "return_at", when_used="json")
    def as_utc(self, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class FeedbackHistoryItem(FeedbackReceipt):
    title: str | None = None
    project_name: str | None = None
    undone: bool = False


def receipts(workspace: UUID) -> Select[tuple[BriefFeedback]]:
    return select(BriefFeedback).where(BriefFeedback.workspace_id == workspace)


def lock_sources(db: Session, workspace: UUID) -> set[UUID]:
    scope = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace)))
    for source in sorted(scope):
        lock_source(db, workspace, source)
    return scope


def guard_access(db: Session, identity: OwnerIdentity, expiry: datetime | None) -> None:
    active_owner_session(db, identity.token_digest)
    if expiry is not None and datetime.now(UTC) >= expiry:
        raise HTTPException(503, "Evidence access changed during the preview")


def lock_idea_project(db: Session, workspace: UUID, idea_id: UUID) -> Idea:
    idea = db.get(Idea, (workspace, idea_id))
    if idea is None:
        raise HTTPException(409, CHANGED)
    lock_project(db, workspace, idea.project_id)
    return idea


def preference_examples(
    db: Session, workspace: UUID, project: UUID, feed: UUID, timezone: str, now: datetime,
    candidates: list[Candidate], events: dict[UUID, Event],
) -> tuple[BriefCard | None, BriefCard | None]:
    try:
        day = now.astimezone(ZoneInfo(timezone)).date()
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Invalid brief timezone") from None
    start, _ = day_bounds(day, timezone)
    state = BriefCursor(workspace=workspace, day=day, timezone=timezone, project=project, source_scope="", as_of=now, seen={})
    existing = load_feedback(db, workspace)
    choices = {item.proposal.id: feedback_choice(db, existing, item, events[item.event_id], now) for item in candidates}
    scoped = {item.proposal.id for item in candidates if item.material.revision.source_id == feed}
    changed = {key: replace(choice, demoted=True) if key in scoped else choice for key, choice in choices.items()}
    before = event_cards(candidates, events, start, now, state, choices)
    after = {card.proposal_id: rank for rank, card in enumerate(event_cards(candidates, events, start, now, state, changed))}
    affected = next((card for rank, card in enumerate(before)
                     if card.proposal_id in scoped and after.get(card.proposal_id) != rank), None)
    unaffected = next((card for rank, card in enumerate(before)
                       if card.proposal_id not in scoped and after.get(card.proposal_id) == rank), None)
    return affected, unaffected


def prepare(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, scope: set[UUID], idea: Idea, draft: FeedbackDraft, now: datetime,
) -> tuple[FeedbackPreview, dict[str, object]]:
    if draft.not_before is not None and draft.action != "later":
        raise HTTPException(422, "Choose a return date for the later action")
    return_at = day_bounds(draft.not_before, draft.timezone)[0] if draft.not_before is not None else None
    events = assemble_events(db, workspace, snapshot, scope, now, now)
    candidates = eligible_candidates(db, workspace, snapshot, idea.project_id, events, now, now)
    candidate = next((item for item in candidates if item.content.idea_id == draft.idea_id), None)
    if candidate is None or candidate.content.version != draft.version:
        raise HTTPException(409, CHANGED)
    event = events[candidate.event_id]
    edition = candidate.material.revision
    feed = edition.source_id
    basis = sorted(event_basis(db, candidate, event))
    check = digest_text(candidate.content.next_step)
    affected, unaffected = preference_examples(db, workspace, idea.project_id, feed, draft.timezone, now, candidates, events) \
        if draft.action == "feed" else (None, None)
    source = next((item.name for item in source_views(db, workspace, snapshot, source_id=feed)), None)
    rss = db.get(RssSubscription, (workspace, feed)) if source is None else None
    source_name = source or (rss.name if rss is not None else None) or "Ручной захват"
    manifest = [
        draft.model_dump(mode="json"), str(candidate.proposal.id), str(event.id), str(idea.project_id),
        candidate.project.revision, sorted((str(item.key[0]), str(item.key[1]), role) for item, role in event.publications),
        basis, check, source_name, [str(card.proposal_id) if card else None for card in (affected, unaffected)],
    ]
    fingerprint = sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
    preview = FeedbackPreview(
        fingerprint=fingerprint, title=candidate.content.title, project_name=candidate.project.name,
        source_name=source_name, affected_title=affected.title if affected is not None else None,
        unaffected_title=unaffected.title if unaffected is not None else None, return_at=return_at,
    )
    return preview, {"event_id": event.id, "idea_id": idea.id, "version": draft.version,
                     "project_id": idea.project_id, "source_id": edition.source_id, "document_id": edition.document_id,
                     "feed_id": feed, "basis": basis, "check_digest": check, "return_at": return_at, "undo_id": None}


def replay(db: Session, workspace: UUID, action_id: UUID, digest: str, response: Response) -> FeedbackReceipt | None:
    old = db.get(BriefFeedback, (workspace, action_id))
    if old is None:
        return None
    if old.request_digest != digest:
        raise HTTPException(409, "Feedback receipt already belongs to a different request")
    response.status_code = 200
    return FeedbackReceipt.model_validate(old)


@router.post("/preview")
def preview_feedback(
    draft: FeedbackDraft, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> FeedbackPreview:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    scope = lock_sources(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    idea = lock_idea_project(db, workspace, draft.idea_id)
    now = datetime.now(UTC)
    preview, _ = prepare(db, workspace, snapshot, scope, idea, draft, now)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    with journal.guard_epoch(snapshot.epoch):
        guard_access(db, identity, expiry)
        response.headers["Cache-Control"] = "no-store"
        return preview


@router.post("", status_code=201)
def save_feedback(
    command: FeedbackCommand, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> FeedbackReceipt:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    active_owner_session(db, identity.token_digest)
    response.headers["Cache-Control"] = "no-store"
    digest = sha256(command.model_dump_json().encode()).hexdigest()
    if previous := replay(db, workspace, command.id, digest, response):
        return previous
    scope = lock_sources(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    # A second owner session may have committed the receipt while source locks were pending.
    if previous := replay(db, workspace, command.id, digest, response):
        return previous
    idea = lock_idea_project(db, workspace, command.draft.idea_id)
    lock_feedback(db, workspace)
    def commit(expiry: datetime | None) -> None:
        with journal.guard_epoch(snapshot.epoch):
            guard_access(db, identity, expiry)
            db.commit()

    return record_feedback(command, db, workspace, snapshot, scope, idea, response, commit)


def record_feedback(
    command: FeedbackCommand, db: Session, workspace: UUID, snapshot: JournalSnapshot,
    scope: set[UUID], idea: Idea, response: Response, commit: Callable[[datetime | None], None],
) -> FeedbackReceipt:
    digest = sha256(command.model_dump_json().encode()).hexdigest()
    if previous := replay(db, workspace, command.id, digest, response):
        return previous
    now = datetime.now(UTC)
    preview, scope_fields = prepare(db, workspace, snapshot, scope, idea, command.draft, now)
    if not hmac.compare_digest(preview.fingerprint, command.fingerprint):
        raise HTTPException(409, CHANGED)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    row = BriefFeedback(workspace_id=workspace, id=command.id, sequence=feedback_sequence(db, workspace) + 1,
                        action=command.draft.action, request_digest=digest, recorded_at=datetime.now(UTC), **scope_fields)
    db.add(row)
    commit(expiry)
    return FeedbackReceipt.model_validate(row)


@router.post("/undo", status_code=201)
def undo_feedback(command: UndoCommand, db: Db, identity: MutationIdentity, response: Response) -> FeedbackReceipt:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    active_owner_session(db, identity.token_digest)
    return record_undo(command, db, workspace, response, lambda: active_owner_session(db, identity.token_digest))


def record_undo(
    command: UndoCommand, db: Session, workspace: UUID, response: Response, check: Callable[[], object]
) -> FeedbackReceipt:
    response.headers["Cache-Control"] = "no-store"
    digest = sha256(command.model_dump_json().encode()).hexdigest()
    if previous := replay(db, workspace, command.id, digest, response):
        return previous
    target = db.get(BriefFeedback, (workspace, command.receipt_id))
    if target is None or target.action == "undo":
        raise HTTPException(404, "Feedback receipt unavailable")
    lock_source(db, workspace, target.source_id)
    lock_project(db, workspace, target.project_id)
    lock_feedback(db, workspace)
    if previous := replay(db, workspace, command.id, digest, response):
        return previous
    if db.scalar(receipts(workspace).where(BriefFeedback.undo_id == target.id)) is not None:
        raise HTTPException(409, "Feedback was already undone")
    check()
    row = BriefFeedback(
        workspace_id=workspace, id=command.id, sequence=feedback_sequence(db, workspace) + 1,
        action="undo", request_digest=digest, event_id=target.event_id, idea_id=target.idea_id,
        version=target.version, project_id=target.project_id, source_id=target.source_id,
        document_id=target.document_id, feed_id=target.feed_id, basis=[], check_digest=None,
        undo_id=target.id, return_at=None, recorded_at=datetime.now(UTC),
    )
    db.add(row)
    db.commit()
    return FeedbackReceipt.model_validate(row)


@router.get("")
def feedback_history(
    db: Db, identity: OwnerIdentity, request: Request, response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    before: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
) -> list[FeedbackHistoryItem]:
    workspace = identity.workspace_id
    scope = lock_sources(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    query = receipts(workspace)
    if before is not None:
        query = query.where(BriefFeedback.sequence < before)
    rows = list(db.scalars(query.order_by(BriefFeedback.sequence.desc()).limit(limit)))
    undone = set(db.scalars(select(BriefFeedback.undo_id).where(
        BriefFeedback.workspace_id == workspace, BriefFeedback.undo_id.in_([row.id for row in rows]),
    )))
    result = []
    for row in rows:
        item = FeedbackHistoryItem.model_validate(row)
        item.undone = row.id in undone
        content = db.get(ProposalContent, (workspace, row.idea_id, row.version))
        if content is not None and row.source_id in scope and proposal_available(db, snapshot, content, now=now):
            item.title = content.title
            idea = db.get(Idea, (workspace, row.idea_id))
            project = db.get(Project, (workspace, row.project_id))
            if idea is not None and project is not None and project.archived_at is None:
                passport = db.get(ProjectSnapshot, (workspace, project.id, idea.project_revision))
                item.project_name = passport.name if passport is not None else None
        result.append(item)
    with journal.guard_epoch(snapshot.epoch):
        guard_access(db, identity, expiry)
        response.headers["Cache-Control"] = "no-store"
        return result


@router.get("/{receipt_id}")
def get_feedback_receipt(receipt_id: UUID, db: Db, identity: OwnerIdentity, response: Response) -> FeedbackReceipt:
    row = db.get(BriefFeedback, (identity.workspace_id, receipt_id))
    if row is None:
        raise HTTPException(404, "Feedback receipt unavailable")
    response.headers["Cache-Control"] = "no-store"
    return FeedbackReceipt.model_validate(row)
