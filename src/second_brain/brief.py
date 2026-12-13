"""Build the owner's daily brief from retained proposals and source evidence."""

import base64
import binascii
import hmac
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError
from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief_events import BriefEvidence, Event, Publication, assemble_events
from second_brain.brief_models import EventLink, TelegramVerifiedWindow
from second_brain.capture_models import Capture, Cursor, Grant, Revision, Source
from second_brain.db import Db, Project, ProjectSnapshot
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.ideas import settings_for
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.proposal_store import material_change_after
from second_brain.retention_access import operational_expired, retention_observed
from second_brain.retention_policy import MaterialKind, RetentionUse, deadline
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available, proposal_available
from second_brain.source_access import lock_source
from second_brain.sources import source_views
from second_brain.telegram.models import TelegramBinding, TelegramObservation

router = APIRouter(prefix="/brief")
MAX_CARDS = 3
MAX_PER_PROJECT = 2
type CoverageStatus = Literal["complete", "partial", "unknown", "paused", "unavailable"]


class Coverage(BaseModel):
    source_id: UUID
    name: str
    status: CoverageStatus
    mode: AccessMode
    reason: str | None = None
    covered_from: datetime | None = None
    covered_until: datetime | None = None


class BriefCard(BaseModel):
    event_id: UUID
    idea_id: UUID
    proposal_id: UUID
    version: int
    project_id: UUID
    project_name: str
    project_question: str
    title: str
    summary: str
    next_step: str
    counterargument: str | None = None
    uncertainty: str | None = None
    revisit: str | None = None
    previous_decision_id: UUID | None = None
    priority_reasons: list[str]
    publication_count: int
    selection_count: int
    comment_count: int
    independent_confirmations: int
    independent_disagreements: int
    evidence: list[BriefEvidence]


class BriefView(BaseModel):
    day: date
    timezone: str
    as_of: datetime
    coverage_complete: bool
    coverage: list[Coverage]
    cards: list[BriefCard]
    next_cursor: str | None = None


class BriefCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: UUID
    day: date
    timezone: str
    project: UUID | None
    source_scope: str
    as_of: AwareDatetime
    seen: dict[UUID, UUID]


@dataclass(frozen=True)
class Candidate:
    proposal: Proposal
    content: ProposalContent
    project: ProjectSnapshot
    question_match: bool
    event_id: UUID
    primary: bool


def encode_cursor(value: BriefCursor, key: str) -> str:
    payload = base64.urlsafe_b64encode(value.model_dump_json().encode())
    return payload.decode() + "." + hmac.digest(key.encode(), payload, "sha256").hex()


def decode_cursor(value: str, key: str) -> BriefCursor:
    try:
        payload, signature = value.split(".", 1)
        expected = hmac.digest(key.encode(), payload.encode(), "sha256").hex()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise ValueError("Invalid signature")
        return BriefCursor.model_validate_json(base64.urlsafe_b64decode(payload))
    except (ValueError, ValidationError, binascii.Error):
        raise HTTPException(422, "Invalid brief cursor") from None


def day_bounds(day: date, tz: str) -> tuple[datetime, datetime]:
    try:
        zone = ZoneInfo(tz)
        start = datetime.combine(day, time.min, zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    except (ZoneInfoNotFoundError, OverflowError, ValueError):
        raise HTTPException(422, "Invalid brief day or timezone") from None
    return start, end


def brief_coverage(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, scope_ids: set[UUID],
    start: datetime, end: datetime, now: datetime,
) -> list[Coverage]:
    entries = []
    for source in source_views(db, workspace_id, snapshot):
        if source.id not in scope_ids:
            continue
        entry = Coverage(source_id=source.id, name=source.name, status="unknown", mode=source.mode)
        entries.append(entry)
        if source.paused:
            entry.status, entry.reason = "paused", "paused"
            continue
        if source.mode is AccessMode.DENY:
            entry.status = "unavailable"
            entry.reason = "revoked" if source.revoked else source.blocked_reason or "no_grant"
            continue
        cursor = db.get(Cursor, (workspace_id, source.id))
        binding = db.get(TelegramBinding, (workspace_id, source.id))
        window = db.get(TelegramVerifiedWindow, (workspace_id, source.id, source.generation))
        if (
            window is None or binding is None or cursor is None or window.policy_ref != binding.policy_ref
            or cursor.generation != window.generation or cursor.confirmed_through is None
            or operational_expired(snapshot, window.covered_from, now=now)
        ):
            entry.reason = "unverified"
            continue
        if cursor.has_gap or cursor.unsettled_albums or int(cursor.confirmed_through) < window.confirmed_pts:
            entry.reason = "coverage_gap"
            if int(cursor.confirmed_through) < window.confirmed_pts:
                continue
        if window.covered_until <= start or window.covered_from >= end:
            entry.reason = entry.reason or "unverified_day"
        else:
            entry.covered_from = max(start, window.covered_from)
            entry.covered_until = min(end, window.covered_until)
            complete = entry.covered_from == start and entry.covered_until == end and entry.reason is None
            entry.status = "complete" if complete else "partial"
            if not complete:
                entry.reason = entry.reason or "unverified_period"
    return sorted(entries, key=lambda row: (row.name.casefold(), row.source_id))


def next_access_expiry(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, scope: set[UUID], cutoff: datetime, now: datetime,
) -> datetime | None:
    """Find the next possible access transition for the locked sources in this view."""
    expiry = db.scalar(select(func.min(Grant.expires_at)).where(
        Grant.workspace_id == workspace, Grant.source_id.in_(scope), Grant.revoked_at.is_(None),
        Grant.starts_at <= now, Grant.expires_at > now,
    ))
    expiries = [expiry] if expiry is not None else []
    if snapshot.retention:
        ages = db.execute(select(Source.kind, retention_observed(snapshot, Revision)).select_from(Revision).join(
            Source, and_(Source.workspace_id == Revision.workspace_id, Source.id == Revision.source_id),
        ).where(Revision.workspace_id == workspace, Revision.source_id.in_(scope), Revision.observed_at <= cutoff))
        uses: tuple[RetentionUse, ...] = ("material", "derived", "media")
        for kind, observed in ages:
            material: MaterialKind = "telegram" if kind == "telegram" else "manual"
            for use in uses:
                until = deadline(snapshot.retention, observed, material, use)
                if until is not None and until > now:
                    expiries.append(until)
        for checked in db.scalars(select(TelegramVerifiedWindow.covered_from).where(
            TelegramVerifiedWindow.workspace_id == workspace, TelegramVerifiedWindow.source_id.in_(scope),
        )):
            until = deadline(snapshot.retention, checked, "manual", "operations")
            if until is not None and until > now:
                expiries.append(until)
    return min(expiries, default=None)


def eligible_candidates(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, project_id: UUID | None,
    events: dict[UUID, Event], cutoff: datetime, now: datetime,
    *, accept: Callable[[Proposal], bool] | None = None,
) -> list[Candidate]:
    current: dict[tuple[UUID, UUID], tuple[UUID, Publication, bool]] = {
        (member.revision.source_id, member.revision.document_id): (event_id, member, role == "primary")
        for event_id, item in events.items() for member, role in item.publications if member.analyze
    }
    if not current:
        return []
    latest = select(Proposal.idea_id, Proposal.version).where(
        Proposal.workspace_id == workspace_id, Proposal.published_at <= cutoff,
    ).distinct(Proposal.idea_id).order_by(Proposal.idea_id, Proposal.version.desc()).subquery()
    stmt = select(Proposal, ProposalContent, ProjectSnapshot, Revision.document_id, Revision.digest).join(latest, and_(
        latest.c.idea_id == Proposal.idea_id, latest.c.version == Proposal.version,
    )).join(Idea, and_(Idea.workspace_id == Proposal.workspace_id, Idea.id == Proposal.idea_id)).join(
        ProposalContent, and_(ProposalContent.workspace_id == Proposal.workspace_id,
                             ProposalContent.idea_id == Proposal.idea_id, ProposalContent.version == Proposal.version),
    ).join(Revision, and_(
        Revision.workspace_id == ProposalContent.workspace_id, Revision.source_id == ProposalContent.source_id,
        Revision.id == ProposalContent.revision_id, Revision.policy_ref == ProposalContent.policy_ref,
    )).join(Project, and_(Project.workspace_id == Idea.workspace_id, Project.id == Idea.project_id)).join(
        ProjectSnapshot, and_(ProjectSnapshot.workspace_id == Idea.workspace_id,
                              ProjectSnapshot.project_id == Idea.project_id, ProjectSnapshot.revision == Idea.project_revision),
    ).where(
        Proposal.workspace_id == workspace_id, ProposalContent.missing_evidence.is_(None),
        Revision.source_id.in_({source for source, _ in current}),
        Revision.observed_at <= cutoff, Revision.occurred_at <= cutoff, Revision.local_only.is_(False),
        ~material_change_after(Revision, as_of=cutoff),
        Project.confirmed_revision == Idea.project_revision,
        Project.archived_at.is_(None),
    )
    if project_id is not None:
        stmt = stmt.where(Idea.project_id == project_id)
    eligible = []
    for proposal, content, project, document, digest in db.execute(stmt):
        witness = current.get((content.source_id, document))
        if witness is None:
            continue
        event_id, member, primary = witness
        if member.revision.policy_ref != content.policy_ref or member.revision.digest != digest:
            continue
        if not proposal_available(db, snapshot, content, now=now):
            continue
        decision = db.get(Decision, (workspace_id, proposal.idea_id, proposal.version))
        if decision is not None and decision.decided_at <= cutoff:
            continue
        if content.revisit_state in ("awaiting_condition", "constraint_active"):
            continue
        if accept is not None and not accept(proposal):
            continue
        eligible.append(Candidate(proposal, content, project, content.analysis_provider is not None, event_id, primary))
    return eligible


def event_cards(
    candidates: list[Candidate], events: dict[UUID, Event], start: datetime, cutoff: datetime,
    day_state: BriefCursor,
) -> list[BriefCard]:
    choices: list[tuple[UUID, Candidate]] = []
    for candidate in candidates:
        event_id = candidate.event_id
        if event_id in day_state.seen:
            continue
        if (
            candidate.proposal.published_at < start
            and not any(start <= item.revision.observed_at <= cutoff for item, _ in events[event_id].publications)
        ):
            continue
        choices.append((event_id, candidate))
    choices.sort(key=lambda pair: (
        pair[1].content.revisit_state == "condition_observed", pair[1].question_match,
        pair[1].primary and events[pair[0]].count("selection") > 0,
        events[pair[0]].independent("supports") if pair[1].primary else 0,
        pair[1].primary,
        pair[1].proposal.published_at, pair[1].proposal.id,
    ), reverse=True)
    selected = set(day_state.seen)
    per_project: Counter[UUID] = Counter(day_state.seen.values())
    cards = []
    for event_id, candidate in choices:
        project = candidate.project
        if event_id in selected or per_project[project.project_id] >= MAX_PER_PROJECT:
            continue
        proposal, content = candidate.proposal, candidate.content
        event = events[event_id]
        selected.add(event_id)
        per_project[project.project_id] += 1
        reasons = []
        if content.revisit_state == "condition_observed":
            reasons.append("Выполнилось условие возврата")
        if candidate.question_match:
            reasons.append("Связано с вопросом проекта")
        if candidate.primary and event.count("selection"):
            reasons.append("Отмечено в подборке")
        independent = event.independent("supports") if candidate.primary else 0
        disagreements = event.independent("challenges") if candidate.primary else 0
        if independent:
            reasons.append("Есть независимое подтверждение")
        cards.append(BriefCard(
            event_id=event_id, idea_id=proposal.idea_id, proposal_id=proposal.id, version=proposal.version,
            project_id=project.project_id, project_name=project.name, project_question=project.question,
            title=content.title, summary=content.summary, next_step=content.next_step,
            counterargument=content.counterargument, uncertainty=content.uncertainty, revisit=content.revisit_state,
            previous_decision_id=content.previous_decision_id, priority_reasons=reasons or ["Новое предложение"],
            publication_count=event.count("primary", "republish", "supports", "challenges"),
            selection_count=event.count("selection"), comment_count=event.count("comment"),
            independent_confirmations=independent, independent_disagreements=disagreements,
            evidence=event.evidence(),
        ))
        if len(selected) == MAX_CARDS:
            break
    return cards


def build_brief(
    db: Session, snapshot: JournalSnapshot, scopes: set[UUID], state: BriefCursor, now: datetime,
    start: datetime, end: datetime, *, accept: Callable[[Proposal], bool] | None = None,
) -> tuple[BriefView, datetime | None]:
    workspace = state.workspace
    expiry = next_access_expiry(db, workspace, snapshot, scopes, state.as_of, now)
    events = assemble_events(db, workspace, snapshot, scopes, state.as_of, now)
    candidates = eligible_candidates(db, workspace, snapshot, state.project, events, state.as_of, now, accept=accept)
    coverage = brief_coverage(db, workspace, snapshot, scopes, start, end, now)
    return BriefView(
        day=state.day, timezone=state.timezone, as_of=state.as_of,
        coverage_complete=bool(coverage) and all(item.status == "complete" for item in coverage),
        coverage=coverage, cards=event_cards(candidates, events, start, state.as_of, state),
    ), expiry


@router.get("")
def get_brief(
    db: Db, identity: OwnerIdentity, request: Request, response: Response,
    day: Annotated[date, Query()], timezone: Annotated[str, Query(max_length=100)] = "Europe/Moscow",
    project_id: UUID | None = None, source_id: Annotated[list[UUID] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_CARDS)] = MAX_CARDS,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
) -> BriefView:
    workspace = identity.workspace_id
    start, end = day_bounds(day, timezone)
    known_sources = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace)))
    scopes = known_sources if source_id is None else known_sources.intersection(source_id)
    if source_id is not None and not set(source_id).issubset(known_sources):
        raise HTTPException(404, "Brief source unavailable")
    for source in sorted(scopes):
        lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    source_scope = sha256(b"".join(source.bytes for source in sorted(scopes))).hexdigest()
    params = workspace, day, timezone, project_id, source_scope
    state = decode_cursor(cursor, identity.token_digest) if cursor else BriefCursor(
        workspace=workspace, day=day, timezone=timezone, project=project_id, source_scope=source_scope,
        as_of=min(now, end - timedelta(microseconds=1)), seen={},
    )
    if (state.workspace, state.day, state.timezone, state.project, state.source_scope) != params:
        raise HTTPException(422, "Brief cursor does not match this view")
    view, expiry = build_brief(db, snapshot, scopes, state, now, start, end)
    if len(view.cards) > limit:
        view.cards = view.cards[:limit]
        for card in view.cards:
            state.seen[card.event_id] = card.project_id
        view.next_cursor = encode_cursor(state, identity.token_digest)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        if expiry is not None and datetime.now(UTC) >= expiry:
            raise HTTPException(503, "Evidence access changed during the brief. Reload this view.")
        response.headers["Cache-Control"] = "no-store"
        return view


class EventLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    member_source_id: UUID
    member_revision_id: UUID
    anchor_source_id: UUID
    anchor_revision_id: UUID
    relation: Literal["republish", "supports", "challenges", "detached"]


def would_chain_links(db: Session, workspace_id: UUID, body: EventLinkRequest) -> bool:
    member = body.member_source_id, body.member_revision_id
    anchor = body.anchor_source_id, body.anchor_revision_id
    link = EventLink
    # Rank before filtering by anchor to discard a member's superseded relationships.
    current = select(
        link.member_source_id, link.member_revision_id, link.anchor_source_id, link.anchor_revision_id, link.relation,
    ).where(link.workspace_id == workspace_id).distinct(link.member_source_id, link.member_revision_id).order_by(
        link.member_source_id, link.member_revision_id, link.recorded_at.desc(), link.id.desc(),
    ).subquery()
    return db.scalar(select(current.c.member_revision_id).where(
        current.c.relation != "detached", or_(
            tuple_(current.c.member_source_id, current.c.member_revision_id) == anchor,
            tuple_(current.c.anchor_source_id, current.c.anchor_revision_id) == member,
        ),
    ).limit(1)) is not None


def uses_telegram_action(db: Session, workspace: UUID, editions: list[tuple[UUID, UUID]]) -> bool:
    return db.scalar(select(Capture.id).join(TelegramObservation, and_(
        TelegramObservation.workspace_id == Capture.workspace_id, TelegramObservation.source_id == Capture.source_id,
        TelegramObservation.capture_id == Capture.id,
    )).where(Capture.workspace_id == workspace, tuple_(Capture.source_id, Capture.revision_id).in_(editions)).limit(1)) is not None


@router.post("/links", status_code=201)
def link_event(body: EventLinkRequest, db: Db, identity: MutationIdentity, request: Request, response: Response) -> EventLinkRequest:
    workspace = identity.workspace_id
    member = body.member_source_id, body.member_revision_id
    anchor = body.anchor_source_id, body.anchor_revision_id
    if member == anchor:
        raise HTTPException(422, "Use two different editions")
    lock_owner_session(db, identity.token_digest)
    for source in sorted({member[0], anchor[0]}):
        lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    refs = []
    for source, revision in (member, anchor):
        row = db.get(Revision, (workspace, source, revision))
        if row is None or row.local_only:
            raise HTTPException(404, "Event evidence unavailable")
        refs.append(EvidenceRef(CaptureScope(workspace, source, row.policy_ref), revision))
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        now = datetime.now(UTC)
        if not evidence_available(db, snapshot, refs, AccessMode.ANALYZE, now=now, use="derived"):
            raise HTTPException(404, "Event evidence unavailable")
        saved = db.get(EventLink, (workspace, body.id))
        if saved is not None:
            if EventLinkRequest.model_validate(saved, from_attributes=True) != body:
                raise HTTPException(409, "Event action ID was already used")
            response.status_code = 200
        else:
            if body.relation != "detached":
                if uses_telegram_action(db, workspace, [member, anchor]):
                    raise HTTPException(409, "Link original publications; imported replies and forwards carry their own provenance")
                if would_chain_links(db, workspace, body):
                    raise HTTPException(409, "Link each edition directly to the primary evidence")
            db.add(EventLink(workspace_id=workspace, recorded_at=now, **body.model_dump()))
            db.commit()
        response.headers["Cache-Control"] = "no-store"
        return body
