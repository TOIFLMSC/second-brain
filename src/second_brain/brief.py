"""Build the owner's daily brief from retained proposals and source evidence."""

import base64
import binascii
import hmac
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError
from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.orm import Session, defer

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief_events import (
    BriefEvidence,
    Event,
    Publication,
    RevisionKey,
    assemble_events,
    event_graph,
)
from second_brain.brief_feedback_store import (
    FeedbackChoice,
    FeedbackState,
    feedback_choice,
    feedback_sequence,
    load_feedback,
)
from second_brain.brief_models import EventLink, TelegramVerifiedWindow
from second_brain.capture_models import Capture, Cursor, Grant, Revision, Source
from second_brain.db import Db, Project, ProjectSnapshot
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.ideas import settings_for
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.projects import lock_project
from second_brain.proposal_store import material_change_after
from second_brain.retention_access import (
    operational_expired,
    operational_visible,
    retention_observed,
)
from second_brain.retention_policy import MaterialKind, RetentionUse, deadline
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available, proposal_available
from second_brain.rss_models import RssCheck, RssSubscription
from second_brain.rss_reader import bound_mode
from second_brain.source_access import lock_source
from second_brain.sources import source_views
from second_brain.telegram.models import TelegramBinding, TelegramObservation

router = APIRouter(prefix="/brief")
MAX_CARDS = 3
MAX_PER_PROJECT = 2
type CoverageStatus = Literal["complete", "partial", "unknown", "paused", "unavailable"]


class CoverageInterval(BaseModel):
    covered_from: datetime
    covered_until: datetime


class Coverage(BaseModel):
    source_id: UUID
    name: str
    status: CoverageStatus
    mode: AccessMode
    reason: str | None = None
    covered_from: datetime | None = None
    covered_until: datetime | None = None
    source_kind: Literal["telegram", "rss"] = "telegram"
    intervals: list[CoverageInterval] = []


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
    selected_card: BriefCard | None = None
    next_cursor: str | None = None
    feedback_revision: int = 0


class BriefCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace: UUID
    day: date
    timezone: str
    project: UUID | None
    source_scope: str
    as_of: AwareDatetime
    seen: dict[UUID, UUID]
    feedback_revision: int = 0


@dataclass(frozen=True)
class Candidate:
    proposal: Proposal
    content: ProposalContent
    project: ProjectSnapshot
    question_match: bool
    event_id: UUID
    primary: bool
    material: Publication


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


def rss_coverage(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, scope: set[UUID], start: datetime, end: datetime, now: datetime,
) -> list[Coverage]:
    windows: dict[UUID, list[CoverageInterval]] = defaultdict(list)
    outcomes = {source: outcome for source, outcome in db.execute(select(RssCheck.source_id, RssCheck.outcome).where(
        RssCheck.workspace_id == workspace, RssCheck.source_id.in_(scope), RssCheck.checked_at >= start,
        RssCheck.checked_at < end, RssCheck.checked_at <= now,
        operational_visible(snapshot, RssCheck.checked_at, now=now),
    ).distinct(RssCheck.source_id).order_by(RssCheck.source_id, RssCheck.checked_at.desc(), RssCheck.sequence.desc()))}
    for source, lower, upper in db.execute(select(RssCheck.source_id, RssCheck.covered_from, RssCheck.checked_at).where(
        RssCheck.workspace_id == workspace, RssCheck.source_id.in_(scope), RssCheck.covered_from < end,
        RssCheck.checked_at > start, RssCheck.checked_at <= now,
    ).order_by(RssCheck.covered_from, RssCheck.checked_at)):
        if lower is None or operational_expired(snapshot, lower, now=now):
            continue
        left, right = max(start, lower), min(end, upper)
        intervals = windows[source]
        if intervals and intervals[-1].covered_until >= left:
            intervals[-1].covered_until = max(intervals[-1].covered_until, right)
        else:
            intervals.append(CoverageInterval(covered_from=left, covered_until=right))
    entries = []
    for row in db.scalars(select(RssSubscription).join(Grant, and_(
        Grant.workspace_id == RssSubscription.workspace_id, Grant.source_id == RssSubscription.source_id,
        Grant.id == RssSubscription.policy_ref,
    )).where(RssSubscription.workspace_id == workspace, RssSubscription.source_id.in_(scope),
             RssSubscription.address.is_not(None), Grant.starts_at < end)):
        mode = bound_mode(db, snapshot, row, now)
        entry = Coverage(source_id=row.source_id, name=row.name or "RSS-лента", source_kind="rss", mode=mode, status="unknown")
        entries.append(entry)
        if mode == AccessMode.DENY:
            entry.name = "RSS-лента"
            entry.status, entry.reason = "unavailable", "no_grant"
        elif retained := windows.get(row.source_id):
            entry.intervals = retained
            if len(retained) == 1:
                entry.covered_from, entry.covered_until = retained[0].covered_from, retained[0].covered_until
            if entry.covered_from == start and entry.covered_until == end:
                entry.status = "complete"
            else:
                entry.status, entry.reason = "partial", "coverage_gap"
        elif row.paused and start <= now < end:
            entry.status, entry.reason = "paused", "paused"
        elif (outcome := outcomes.get(row.source_id)) in ("invalid", "redirect", "failed"):
            entry.reason = f"rss_{outcome}"
        elif outcome is None and row.first_success is None and start <= now < end:
            entry.reason = "rss_pending"
        elif outcome == "first":
            entry.reason = "rss_first"
        else:
            entry.reason = "coverage_gap"
    return entries


def brief_coverage(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, scope_ids: set[UUID],
    start: datetime, end: datetime, now: datetime,
) -> list[Coverage]:
    entries = []
    for source in source_views(db, workspace_id, snapshot):
        if source.id not in scope_ids or not source.public:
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
    entries.extend(rss_coverage(db, workspace_id, snapshot, scope_ids, start, end, now))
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
        for covered in db.scalars(select(func.coalesce(RssCheck.covered_from, RssCheck.checked_at)).where(
            RssCheck.workspace_id == workspace, RssCheck.source_id.in_(scope),
        )):
            until = deadline(snapshot.retention, covered, "manual", "operations")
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
        eligible.append(Candidate(proposal, content, project, content.analysis_provider is not None, event_id, primary, member))
    return eligible


def event_cards(
    candidates: list[Candidate], events: dict[UUID, Event], start: datetime, cutoff: datetime,
    day_state: BriefCursor, choices_feedback: dict[UUID, FeedbackChoice] | None = None,
) -> list[BriefCard]:
    choices: list[tuple[UUID, Candidate, FeedbackChoice]] = []
    for candidate in candidates:
        event_id = candidate.event_id
        feedback = (choices_feedback or {}).get(candidate.proposal.id, FeedbackChoice())
        if feedback.hidden:
            continue
        if (
            candidate.proposal.published_at < start
            and not any(start <= item.revision.observed_at <= cutoff for item, _ in events[event_id].publications)
            and not (feedback.returns_at is not None and start <= feedback.returns_at <= cutoff)
        ):
            continue
        choices.append((event_id, candidate, feedback))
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
    by_project: dict[UUID, list[tuple[UUID, Candidate, FeedbackChoice]]] = defaultdict(list)
    for pair in choices:
        by_project[pair[1].project.project_id].append(pair)
    project_priority = {key: iter(sorted(items, key=lambda pair: pair[2].demoted)) for key, items in by_project.items()}
    for _, original, _ in choices:
        event_id, candidate, feedback = next(project_priority[original.project.project_id])
        project = candidate.project
        if event_id in selected or per_project[project.project_id] >= MAX_PER_PROJECT:
            continue
        event = events[event_id]
        selected.add(event_id)
        per_project[project.project_id] += 1
        card = render_brief_card(candidate, event)
        add_return_reason(card, feedback, start, cutoff)
        cards.append(card)
        if len(selected) == MAX_CARDS:
            break
    return cards


def add_return_reason(card: BriefCard, feedback: FeedbackChoice, start: datetime, cutoff: datetime) -> None:
    if feedback.returns_at is None or not start <= feedback.returns_at <= cutoff:
        return
    card.priority_reasons.insert(0, "Появилось новое основание после отсрочки")
    for item in card.evidence:
        if (item.source_id, item.revision_id) == feedback.return_evidence:
            item.returned_after_feedback = True


def render_brief_card(candidate: Candidate, event: Event) -> BriefCard:
    proposal, content, project = candidate.proposal, candidate.content, candidate.project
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
    return BriefCard(
        event_id=event.id, idea_id=proposal.idea_id, proposal_id=proposal.id, version=proposal.version,
        project_id=project.project_id, project_name=project.name, project_question=project.question,
        title=content.title, summary=content.summary, next_step=content.next_step,
        counterargument=content.counterargument, uncertainty=content.uncertainty, revisit=content.revisit_state,
        previous_decision_id=content.previous_decision_id, priority_reasons=reasons or ["Новое предложение"],
        publication_count=event.count("primary", "republish", "supports", "challenges"),
        selection_count=event.count("selection"), comment_count=event.count("comment"),
        independent_confirmations=independent, independent_disagreements=disagreements,
        evidence=event.evidence(),
    )


def exact_brief_card(
    db: Session, snapshot: JournalSnapshot, scopes: set[UUID], state: BriefCursor, now: datetime,
    events: dict[UUID, Event], feedback: FeedbackState, start: datetime, idea_id: UUID, version: int,
) -> BriefCard | None:
    workspace = state.workspace
    idea = db.get(Idea, (workspace, idea_id))
    if idea is None or idea.source_id not in scopes or state.project not in (None, idea.project_id):
        return None
    project = lock_project(db, workspace, idea.project_id)
    if project.archived_at is not None:
        return None
    proposal = db.get(Proposal, (workspace, idea_id, version))
    content = db.get(ProposalContent, (workspace, idea_id, version))
    if proposal is None or proposal.published_at > state.as_of or content is None:
        return None
    if not proposal_available(db, snapshot, content, now=now):
        return None
    edition = db.get(Revision, (workspace, content.source_id, content.revision_id), options=[defer(Revision.body)])
    if edition is None or edition.local_only or edition.observed_at > state.as_of or edition.occurred_at > state.as_of:
        return None
    passport = db.get(ProjectSnapshot, (workspace, idea.project_id, idea.project_revision))
    if passport is None:
        return None
    unchanged = db.scalar(select(Revision.id).where(
        Revision.workspace_id == workspace, Revision.source_id == edition.source_id, Revision.id == edition.id,
        ~material_change_after(Revision, as_of=state.as_of),
    )) is not None
    for event in events.values():
        for item, role in event.publications:
            witness = item.revision
            identical_edition = unchanged and (
                witness.source_id, witness.document_id, witness.policy_ref, witness.digest
            ) == (edition.source_id, edition.document_id, edition.policy_ref, edition.digest)
            if item.key == (edition.source_id, edition.id) or identical_edition:
                candidate = Candidate(proposal, content, passport, content.analysis_provider is not None, event.id, role == "primary", item)
                card = render_brief_card(candidate, event)
                add_return_reason(card, feedback_choice(db, feedback, candidate, event, state.as_of), start, state.as_of)
                return card
    event_id = uuid5(workspace, f"brief-edition/{edition.source_id}/{edition.document_id}")
    actor = ("source", str(edition.source_id))
    publication = Publication(edition, (*actor, str(edition.document_id)), actor, edition.telegram_topic_id, True)
    candidate = Candidate(proposal, content, passport, content.analysis_provider is not None, event_id, True, publication)
    return render_brief_card(candidate, Event(event_id, [(publication, "primary")]))


def build_brief(
    db: Session, snapshot: JournalSnapshot, scopes: set[UUID], state: BriefCursor, now: datetime,
    start: datetime, end: datetime, *, accept: Callable[[Proposal], bool] | None = None,
    selected_event: UUID | None = None, selected_edition: tuple[UUID, int] | None = None,
    selected_as_of: datetime | None = None,
) -> tuple[BriefView, datetime | None]:
    workspace = state.workspace
    expiry = next_access_expiry(db, workspace, snapshot, scopes, state.as_of, now)
    events = assemble_events(db, workspace, snapshot, scopes, state.as_of, now)
    candidates = eligible_candidates(db, workspace, snapshot, state.project, events, state.as_of, now, accept=accept)
    coverage = brief_coverage(db, workspace, snapshot, scopes, start, end, now)
    feedback = load_feedback(db, workspace)
    selected = None
    if selected_edition is not None:
        selected_state = state
        selected_events = events
        if selected_as_of is not None and selected_as_of != state.as_of:
            selected_state = state.model_copy(update={"as_of": selected_as_of})
            selected_events = assemble_events(db, workspace, snapshot, scopes, selected_as_of, now)
        selected = exact_brief_card(db, snapshot, scopes, selected_state, now, selected_events, feedback, start, *selected_edition)
    elif selected_event is not None:
        focused = [candidate for candidate in candidates if candidate.event_id == selected_event]
        focused_cards = event_cards(focused, events, start, state.as_of, state)
        selected = focused_cards[0] if focused_cards else None
    choices = {candidate.proposal.id: feedback_choice(db, feedback, candidate, events[candidate.event_id], state.as_of)
               for candidate in candidates} if feedback.sequence else None
    return BriefView(
        day=state.day, timezone=state.timezone, as_of=state.as_of,
        coverage_complete=bool(coverage) and all(item.status == "complete" for item in coverage),
        coverage=coverage, cards=event_cards(candidates, events, start, state.as_of, state, choices),
        selected_card=selected, feedback_revision=feedback.sequence,
    ), expiry


@router.get("")
def get_brief(
    db: Db, identity: OwnerIdentity, request: Request, response: Response,
    day: Annotated[date, Query()], timezone: Annotated[str, Query(max_length=100)] = "Europe/Moscow",
    project_id: UUID | None = None, source_id: Annotated[list[UUID] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_CARDS)] = MAX_CARDS,
    cursor: Annotated[str | None, Query(max_length=4096)] = None,
    event_id: UUID | None = None, idea_id: UUID | None = None,
    version: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
    selected_as_of: AwareDatetime | None = None,
) -> BriefView:
    workspace = identity.workspace_id
    start, end = day_bounds(day, timezone)
    known_sources = set(db.scalars(select(Source.id).where(
        Source.workspace_id == workspace, (Source.kind != "telegram") | Source.is_public,
    )))
    scopes = known_sources if source_id is None else known_sources.intersection(source_id)
    if source_id is not None and not set(source_id).issubset(known_sources):
        raise HTTPException(404, "Brief source unavailable")
    for source in sorted(scopes):
        lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    if (idea_id is None) != (version is None) or (selected_as_of is not None and idea_id is None):
        raise HTTPException(422, "Choose an exact brief card and version")
    if selected_as_of is not None and not start <= selected_as_of <= min(now, end - timedelta(microseconds=1)):
        raise HTTPException(422, "Brief card observation time is outside this view")
    source_scope = sha256(b"".join(source.bytes for source in sorted(scopes))).hexdigest()
    params = workspace, day, timezone, project_id, source_scope
    state = decode_cursor(cursor, identity.token_digest) if cursor else BriefCursor(
        workspace=workspace, day=day, timezone=timezone, project=project_id, source_scope=source_scope,
        as_of=min(now, end - timedelta(microseconds=1)), seen={},
    )
    if (state.workspace, state.day, state.timezone, state.project, state.source_scope) != params:
        raise HTTPException(422, "Brief cursor does not match this view")
    selected_edition = (idea_id, version) if idea_id is not None and version is not None else None
    view, expiry = build_brief(
        db, snapshot, scopes, state, now, start, end, selected_event=event_id,
        selected_edition=selected_edition, selected_as_of=selected_as_of,
    )
    if cursor and state.feedback_revision != view.feedback_revision:
        raise HTTPException(409, "Brief feedback changed; reload the day")
    state.feedback_revision = view.feedback_revision
    if len(view.cards) > limit:
        view.cards = view.cards[:limit]
        for card in view.cards:
            state.seen[card.event_id] = card.project_id
        view.next_cursor = encode_cursor(state, identity.token_digest)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        if feedback_sequence(db, workspace) != view.feedback_revision:
            raise HTTPException(409, "Brief feedback changed; reload the day")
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


def would_chain_links(db: Session, workspace_id: UUID, body: EventLinkRequest,
                      detached: frozenset[RevisionKey]) -> bool:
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
        current.c.relation != "detached",
        tuple_(current.c.member_source_id, current.c.member_revision_id).not_in(detached), or_(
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
                scope = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace)))
                detached = event_graph(db, workspace, snapshot, scope, now, now).detached
                if would_chain_links(db, workspace, body, detached):
                    raise HTTPException(409, "Link each edition directly to the primary evidence")
            db.add(EventLink(workspace_id=workspace, recorded_at=now, **body.model_dump()))
            db.commit()
        response.headers["Cache-Control"] = "no-store"
        return body
