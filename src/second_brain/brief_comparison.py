"""Freeze a daily pair and give the owner a blind review of its exact editions."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from secrets import randbelow
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer, model_validator
from sqlalchemy import func, select, union_all
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief import (
    BriefCursor,
    brief_coverage,
    day_bounds,
    eligible_candidates,
    event_cards,
)
from second_brain.brief_events import Event, Publication, assemble_events
from second_brain.brief_feedback_store import feedback_choice, feedback_sequence, load_feedback
from second_brain.brief_models import BriefRun, BriefSchedule
from second_brain.brief_pilot_scope import (
    lock_comparisons,
    pair_matches_scope,
    scope_for_day,
    scope_is_current,
    scope_policies,
)
from second_brain.brief_schedule import (
    TIMEZONE,
    current_pairing,
    lock_schedule,
    pairing_matches,
    report_day,
)
from second_brain.brief_windows import POLL_CONTINUITY
from second_brain.capture_models import PilotSourceGrant, Revision, Source
from second_brain.comparison_models import (
    PilotBallot,
    PilotComparison,
    PilotImportance,
    PilotObservation,
    PilotScope,
)
from second_brain.db import Db, Project
from second_brain.decision_models import Decision, ProposalContent
from second_brain.evaluation import (
    CardAssessment,
    DayChoice,
    DeliveryWindow,
    Diagnosis,
    PilotDay,
    PilotReport,
    Rating,
    ReleaseState,
    score,
)
from second_brain.ideas import settings_for
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.retention_access import operational_expired, operational_visible
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available, proposal_available
from second_brain.source_access import lock_source
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_config import BotConfig

router = APIRouter(prefix="/brief/comparisons")
Arm = Literal["a", "b"]
Choice = Literal["a", "b", "tie", "unmatched", "skipped"]
COLLECTION_LIMIT = 40
PAIR_LIMIT = 3


class PrepareComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: Annotated[str, Field(min_length=1, max_length=100)] = "Europe/Moscow"
    source_ids: Annotated[list[UUID], Field(max_length=COLLECTION_LIMIT)] | None = None


class Slot(BaseModel):
    id: UUID
    arm: Arm
    event_id: UUID
    source_id: UUID
    revision_id: UUID
    policy_ref: UUID
    idea_id: UUID | None = None
    version: int | None = None


OmissionStage = Literal["no_eligible_proposal", "eligible_proposal_not_selected"]


class OmissionReference(BaseModel):
    event_id: UUID
    source_id: UUID
    revision_id: UUID
    policy_ref: UUID
    topic_id: int | None
    stage: OmissionStage


class ComparisonCard(BaseModel):
    id: UUID
    title: str
    summary: str
    source_id: UUID
    revision_id: UUID


class CardVote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    novelty: Rating | None = None
    correctness: Rating | None = None
    relevance: Rating | None = None
    actionable: Rating | None = None

    @property
    def complete(self) -> bool:
        return None not in (self.novelty, self.correctness, self.relevance, self.actionable)


class Vote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: UUID
    comparison_id: UUID
    choice: Choice
    ratings: Annotated[list[CardVote], Field(max_length=PAIR_LIMIT * 2)]
    active_seconds: Annotated[int, Field(strict=True, ge=0, le=86_400)] | None = None
    longest_pause_seconds: Annotated[int, Field(strict=True, ge=0, le=86_400)] | None = None


class VoteReceipt(BaseModel):
    id: UUID
    choice: str
    saved_at: datetime
    ratings: list[CardVote]
    project_arm: Arm | None = None


class ComparisonView(BaseModel):
    id: UUID
    day: date
    timezone: str
    state: Literal["ready", "quiet", "incomplete"]
    a: list[ComparisonCard]
    b: list[ComparisonCard]
    receipt: VoteReceipt | None = None


class WindowView(BaseModel):
    due_at: datetime
    version: int
    state: str
    delivered_at: datetime | None = None
    marked_at: datetime | None = None
    important: bool | None = None
    coverage_complete: bool | None = None
    known_delay: Diagnosis | None = None
    observed_pc_offline: tuple[datetime, datetime] | None = None
    last_source_sync: datetime | None = None
    queue_recovered_at: datetime | None = None

    @field_serializer("due_at", "delivered_at", "marked_at", "last_source_sync", "queue_recovered_at")
    def utc_stamp(self, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class ImportanceChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    due_at: AwareDatetime
    version: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    important: Annotated[bool, Field(strict=True)]


class FollowUp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision_id: UUID
    ballot_id: UUID
    card_id: UUID
    useful: Annotated[bool, Field(strict=True)]


class HoldoutCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    found_in_top_five: Annotated[bool, Field(strict=True)]
    frozen_settings: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ObservationFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cost: Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=6, allow_inf_nan=False)] | None = None
    cost_unit: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    follow_ups: Annotated[list[FollowUp], Field(max_length=100)] = Field(default_factory=list)
    holdout: Annotated[list[HoldoutCheck], Field(max_length=100)] = Field(default_factory=list)
    known_delay: Diagnosis | None = None
    observed_pc_offline: tuple[AwareDatetime, AwareDatetime] | None = None
    last_source_sync: AwareDatetime | None = None
    queue_recovered_at: AwareDatetime | None = None
    access_violation: bool = False
    unauthorized_execution: bool = False
    unverifiable_draft: bool = False
    owner_prefers_search: bool | None = None

    @model_validator(mode="after")
    def matching_measurements(self) -> "ObservationFacts":
        if (self.cost is None) != (self.cost_unit is None):
            raise ValueError("Cost and its unit must be supplied together")
        if len({case.id for case in self.holdout}) != len(self.holdout) or len({case.frozen_settings for case in self.holdout}) > 1:
            raise ValueError("Holdout cases need distinct IDs and one frozen setting")
        if len({item.decision_id for item in self.follow_ups}) != len(self.follow_ups):
            raise ValueError("Each documented decision can be listed once")
        if self.observed_pc_offline is not None:
            start, end = self.observed_pc_offline
            if self.known_delay != "pc_offline" or start >= end:
                raise ValueError("Provide a valid interval for the observed outage")
        return self


class SaveObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Annotated[int, Field(strict=True, ge=0, le=2**31 - 2)]
    facts: ObservationFacts


class ObservationView(BaseModel):
    version: int
    facts: ObservationFacts


def digest(value: object) -> str:
    return sha256(dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def neutral_corpus(events: dict[UUID, Event], start: datetime, cutoff: datetime) -> list[tuple[UUID, Publication]]:
    corpus = []
    for event_id, event in events.items():
        allowed = [publication for publication, role in event.publications if (
            role in ("primary", "republish") and publication.analyze and publication.revision.body
            and not publication.revision.local_only
        )]
        if not allowed or not any(start <= publication.revision.observed_at <= cutoff for publication, _ in event.publications):
            continue
        corpus.append((event_id, max(allowed, key=lambda publication: (publication.revision.observed_at, publication.key))))
    return sorted(corpus, key=lambda entry: (entry[1].revision.observed_at, entry[0]), reverse=True)


def freeze_slots(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, events: dict[UUID, Event], cursor: BriefCursor,
    corpus: list[tuple[UUID, Publication]], start: datetime, now: datetime, project_first: bool,
) -> tuple[list[Slot], set[UUID]]:
    admissible = {event_id: events[event_id] for event_id, _ in corpus}
    candidates = eligible_candidates(db, workspace, snapshot, None, admissible, cursor.as_of, now)
    feedback = load_feedback(db, workspace)
    cursor.feedback_revision = feedback.sequence
    choices = {candidate.proposal.id: feedback_choice(db, feedback, candidate, events[candidate.event_id], cursor.as_of)
               for candidate in candidates} if feedback.sequence else None
    project_tables = event_cards(candidates, admissible, start, cursor.as_of, cursor, choices)
    count = min(PAIR_LIMIT, len(project_tables), len(corpus))
    project_arm: Arm = "a" if project_first else "b"
    control_arm: Arm = "b" if project_first else "a"
    slots = [Slot(id=uuid4(), arm=control_arm, event_id=event_id, source_id=publication.revision.source_id,
                  revision_id=publication.revision.id, policy_ref=publication.revision.policy_ref)
             for event_id, publication in corpus[:count]]
    for card in project_tables[:count]:
        content = db.get(ProposalContent, (workspace, card.idea_id, card.version))
        if content is None:
            raise HTTPException(409, "Comparison material changed")
        slots.append(Slot(id=uuid4(), arm=project_arm, event_id=card.event_id, source_id=content.source_id,
                          revision_id=content.revision_id, policy_ref=content.policy_ref, idea_id=card.idea_id,
                          version=card.version))
    return sorted(slots, key=lambda slot: slot.arm), {candidate.event_id for candidate in candidates}


def stored_slots(db: Session, pair: PilotComparison, snapshot: JournalSnapshot, now: datetime) -> list[tuple[Slot, ComparisonCard]]:
    cards = []
    for row in pair.slots:
        slot = Slot.model_validate(row)
        scope = CaptureScope(pair.workspace_id, slot.source_id, slot.policy_ref)
        if not evidence_available(db, snapshot, [EvidenceRef(scope, slot.revision_id)], AccessMode.ANALYZE, now=now):
            return []
        revision = db.get(Revision, (pair.workspace_id, slot.source_id, slot.revision_id))
        if revision is None or revision.local_only or not revision.body:
            return []
        host = urlsplit(revision.origin).hostname or "Публикация"
        title = f"{host} · {revision.occurred_at.astimezone(UTC):%d.%m %H:%M} UTC"
        if slot.idea_id is None:
            text = revision.body
        else:
            content = db.get(ProposalContent, (pair.workspace_id, slot.idea_id, slot.version))
            if (content is None or (content.source_id, content.revision_id, content.policy_ref)
                    != (slot.source_id, slot.revision_id, slot.policy_ref)
                    or not proposal_available(db, snapshot, content, now=now)):
                return []
            text = content.summary
        summary = " ".join(text.split())[:320]
        cards.append((slot, ComparisonCard(id=slot.id, source_id=slot.source_id, revision_id=slot.revision_id, title=title, summary=summary)))
    return cards


def no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def comparison_view(
    db: Session, pair: PilotComparison, snapshot: JournalSnapshot, now: datetime,
) -> ComparisonView:
    if operational_expired(snapshot, pair.created_at, now=now):
        return ComparisonView(id=pair.id, day=pair.day, timezone=pair.timezone, state="incomplete", a=[], b=[])
    cards = stored_slots(db, pair, snapshot, now)
    ballot = db.get(PilotBallot, (pair.workspace_id, pair.day))
    receipt = None
    if ballot is not None and not operational_expired(snapshot, ballot.recorded_at, now=now):
        arm: Arm | None = None
        if cards and ballot.choice in ("a", "b", "tie"):
            arm = "a" if pair.project_first else "b"
        receipt = VoteReceipt(
            id=ballot.id, choice=ballot.choice, saved_at=ballot.recorded_at.astimezone(UTC),
            ratings=[CardVote.model_validate(rating) for rating in ballot.ratings] if cards else [], project_arm=arm,
        )
    state: Literal["ready", "quiet", "incomplete"] = "ready" if cards else "quiet" if pair.state == "quiet" else "incomplete"
    return ComparisonView(id=pair.id, day=pair.day, timezone=pair.timezone, state=state,
                          a=[card for slot, card in cards if slot.arm == "a"],
                          b=[card for slot, card in cards if slot.arm == "b"], receipt=receipt)


def existing_pair(db: Session, workspace: UUID, day: date) -> PilotComparison:
    pair = db.get(PilotComparison, (workspace, day))
    if pair is None or not pair_matches_scope(pair, scope_for_day(db, workspace, day)):
        raise HTTPException(404, "Comparison is not prepared")
    return pair


def lock_pair_sources(db: Session, pair: PilotComparison) -> None:
    for source in sorted({Slot.model_validate(row).source_id for row in pair.slots}):
        lock_source(db, pair.workspace_id, source)


def freeze_comparison(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, scopes: set[UUID], day: date, timezone: str, now: datetime,
    *, measured: PilotScope | None = None,
) -> tuple[PilotComparison, int]:
    start, end = day_bounds(day, timezone)
    if end > now:
        raise HTTPException(409, "The comparison day has not closed")
    cutoff = end - timedelta(microseconds=1)
    policies = scope_policies(measured) if measured is not None else None
    if measured is not None and not scope_is_current(db, workspace, snapshot, measured):
        raise HTTPException(422, "A recorded pilot source binding changed")
    coverage = brief_coverage(db, workspace, snapshot, scopes, start, end, now)
    complete = bool(coverage) and all(source.status == "complete" for source in coverage)
    if policies is not None:
        complete = complete and {source.source_id for source in coverage} == set(policies)
    events = assemble_events(db, workspace, snapshot, scopes, cutoff, now, policies=policies) if complete else {}
    corpus = neutral_corpus(events, start, cutoff)
    source_scope = digest([str(source) for source in sorted(scopes)])
    cursor = BriefCursor(workspace=workspace, day=day, timezone=timezone, project=None,
                         source_scope=source_scope, as_of=cutoff, seen={})
    first = bool(randbelow(2))
    slots, eligible = freeze_slots(db, workspace, snapshot, events, cursor, corpus, start, now, first) if corpus else ([], set())
    shown = {slot.event_id for slot in slots}
    omission_refs = [
        OmissionReference(
            event_id=event_id, source_id=item.revision.source_id, revision_id=item.revision.id,
            policy_ref=item.revision.policy_ref, topic_id=item.topic_id,
            stage="eligible_proposal_not_selected" if event_id in eligible else "no_eligible_proposal",
        ).model_dump(mode="json")
        for event_id, item in corpus if event_id not in shown
    ] if complete else None
    pair = PilotComparison(
        workspace_id=workspace, day=day, id=uuid4(), timezone=timezone, created_at=now, cutoff=cutoff,
        state="ready" if slots else "incomplete" if corpus or not complete else "quiet", project_first=first,
        coverage_complete=complete,
        corpus_digest=digest([source_scope, cursor.feedback_revision, [(str(event), str(item.revision.id)) for event, item in corpus]]),
        slots=[slot.model_dump(mode="json") for slot in slots],
        omission_refs=omission_refs,
        scope_start_day=measured.start_day if measured is not None else None,
    )
    return pair, cursor.feedback_revision


def pilot_window(
    db: Session, workspace: UUID, day: date, snapshot: JournalSnapshot, now: datetime, bot: BotConfig | None,
) -> WindowView | None:
    run = db.get(BriefRun, (workspace, day))
    if run is not None:
        if operational_expired(snapshot, run.recorded_at, now=now):
            return None
        version, due = run.schedule_version, run.due_at
        result = WindowView(due_at=due, version=version, state=run.state, delivered_at=run.delivered_at,
                            coverage_complete=run.coverage_complete)
    else:
        schedule = db.get(BriefSchedule, workspace)
        if (schedule is None or schedule.state != "active" or schedule.next_due_at is None
                or not pairing_matches(schedule, current_pairing(db, workspace, bot))
                or report_day(schedule.next_due_at, schedule.timezone) != day):
            return None
        version, due = schedule.version, schedule.next_due_at
        result = WindowView(due_at=due, version=version, state="pending")
    mark = db.get(PilotImportance, (workspace, day, due, version))
    if mark is not None and not operational_expired(snapshot, mark.recorded_at, now=now):
        result.marked_at, result.important = mark.recorded_at, mark.important
    return result


def latest_observation(db: Session, workspace: UUID, day: date, snapshot: JournalSnapshot, now: datetime) -> ObservationView:
    row = db.scalar(select(PilotObservation).where(
        PilotObservation.workspace_id == workspace, PilotObservation.day == day,
    ).order_by(PilotObservation.version.desc()).limit(1))
    if row is None:
        return ObservationView(version=0, facts=ObservationFacts())
    facts = ObservationFacts() if operational_expired(snapshot, row.recorded_at, now=now) else ObservationFacts.model_validate(row.facts)
    return ObservationView(version=row.version, facts=facts)


@router.get("/{day}/window")
def read_window(day: date, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> WindowView | None:
    no_cache(response)
    settings = settings_for(request)
    journal, snapshot = checked_journal(db, settings.revocations, identity.workspace_id)
    with journal.guard_epoch(snapshot.epoch):
        now = datetime.now(UTC)
        window = pilot_window(db, identity.workspace_id, day, snapshot, now, settings.personal_bot)
        if window is not None:
            facts = latest_observation(db, identity.workspace_id, day, snapshot, now).facts
            window.known_delay, window.observed_pc_offline = facts.known_delay, facts.observed_pc_offline
            window.last_source_sync, window.queue_recovered_at = facts.last_source_sync, facts.queue_recovered_at
        return window


@router.post("/{day}/window")
def mark_window(day: date, body: ImportanceChange, db: Db, identity: MutationIdentity, request: Request, response: Response) -> WindowView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    settings = settings_for(request)
    if settings.personal_bot is not None:
        lock_link(db, workspace, settings.personal_bot)
    lock_schedule(db, workspace)
    _, snapshot = checked_journal(db, settings.revocations, workspace)
    window = pilot_window(db, workspace, day, snapshot, datetime.now(UTC), settings.personal_bot)
    if window is None or (body.due_at, body.version) != (window.due_at, window.version):
        raise HTTPException(409, "Scheduled window changed")
    now = datetime.now(UTC)
    if window.important is body.important:
        no_cache(response)
        return window
    if window.state != "pending" or now >= window.due_at:
        raise HTTPException(409, "Scheduled window already started")
    active_owner_session(db, identity.token_digest)
    mark = db.get(PilotImportance, (workspace, day, window.due_at, window.version))
    if mark is None:
        db.add(PilotImportance(workspace_id=workspace, day=day, due_at=window.due_at,
                               schedule_version=window.version, important=body.important, recorded_at=now))
    else:
        mark.important, mark.recorded_at = body.important, now
    window.important, window.marked_at = body.important, now
    db.commit()
    no_cache(response)
    return window


@router.get("/{day}/observations")
def read_observation(day: date, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> ObservationView:
    no_cache(response)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, identity.workspace_id)
    with journal.guard_epoch(snapshot.epoch):
        return latest_observation(db, identity.workspace_id, day, snapshot, datetime.now(UTC))


@router.post("/{day}/observations")
def save_observation(day: date, body: SaveObservation, db: Db, identity: MutationIdentity, request: Request, response: Response) -> ObservationView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_comparisons(db, workspace)
    settings = settings_for(request)
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    now = datetime.now(UTC)
    current = latest_observation(db, workspace, day, snapshot, now)
    replay = current.version > 0 and body.expected_version in (current.version, current.version - 1) and current.facts == body.facts
    if not replay and body.expected_version != current.version:
        raise HTTPException(409, "Pilot observation changed")
    if day > now.date():
        raise HTTPException(422, "Pilot observations require an elapsed date")
    reported_times = (body.facts.last_source_sync, body.facts.queue_recovered_at, *(body.facts.observed_pc_offline or ()))
    if any(stamp is not None and stamp > now for stamp in reported_times):
        raise HTTPException(422, "Observed milestones must already have happened")
    if body.facts.known_delay is not None:
        window = pilot_window(db, workspace, day, snapshot, now, settings.personal_bot)
        if window is None or window.due_at > now:
            raise HTTPException(422, "Delay diagnosis requires an elapsed delivery window")
    referenced_pairs = []
    for follow_up in body.facts.follow_ups:
        decision = db.scalar(select(Decision).where(Decision.workspace_id == workspace, Decision.id == follow_up.decision_id))
        ballot = db.scalar(select(PilotBallot).where(PilotBallot.workspace_id == workspace, PilotBallot.id == follow_up.ballot_id))
        if (decision is None or ballot is None or ballot.day > day or ballot.choice not in ("a", "b", "tie")
                or operational_expired(snapshot, ballot.recorded_at, now=now)):
            raise HTTPException(404, "Rated decision unavailable")
        pair = existing_pair(db, workspace, ballot.day)
        target = next((slot for row in pair.slots if (slot := Slot.model_validate(row)).id == follow_up.card_id), None)
        if (target is None or (target.idea_id, target.version) != (decision.idea_id, decision.version)
                or not any(CardVote.model_validate(rating).id == target.id for rating in ballot.ratings)):
            raise HTTPException(404, "Rated decision unavailable")
        referenced_pairs.append((pair, ballot.id))
    for source in sorted({Slot.model_validate(slot).source_id for pair, _ in referenced_pairs for slot in pair.slots}):
        lock_source(db, workspace, source)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        instant = datetime.now(UTC)
        for pair, receipt_id in referenced_pairs:
            view = comparison_view(db, pair, snapshot, instant)
            if view.state != "ready" or view.receipt is None or view.receipt.id != receipt_id or view.receipt.project_arm is None:
                raise HTTPException(404, "Rated decision unavailable")
        if replay:
            no_cache(response)
            return current
        version = current.version + 1
        db.add(PilotObservation(workspace_id=workspace, day=day, version=version,
                                recorded_at=now, facts=body.facts.model_dump(mode="json")))
        db.commit()
    no_cache(response)
    return ObservationView(version=version, facts=body.facts)


def rating_for(card: ComparisonCard, values: dict[UUID, CardVote]) -> CardAssessment:
    rating = values.get(card.id)
    if rating is None:
        return CardAssessment()
    return CardAssessment(rating.novelty, rating.correctness, rating.relevance, rating.actionable)


def delivery_for(window: WindowView | None, facts: ObservationFacts) -> DeliveryWindow | None:
    if window is None:
        return None
    state: ReleaseState = "pending"
    if window.state in ("quiet", "gap"):
        state = "not_required"
    if window.state in ("missed", "unavailable"):
        state = "missed"
    if window.state == "unknown":
        state = "unknown"
    if window.state == "sent" and window.delivered_at is None:
        state = "time_unmeasured"
    return DeliveryWindow(window.due_at, window.delivered_at, window.marked_at, cause=facts.known_delay,
                          observed_pc_offline=facts.observed_pc_offline, release_state=state, importance_answer=window.important,
                          tolerance_seconds=int(POLL_CONTINUITY.total_seconds()))


def with_observations(day: PilotDay, facts: ObservationFacts, holdout: list[HoldoutCheck]) -> PilotDay:
    return replace(
        day, cost=facts.cost, cost_unit=facts.cost_unit,
        follow_up_ids=frozenset(str(item.decision_id) for item in facts.follow_ups),
        useful_decision_ids=frozenset(str(item.decision_id) for item in facts.follow_ups if item.useful),
        holdout_cases=len(holdout), holdout_hits=sum(case.found_in_top_five for case in holdout),
        access_violation=facts.access_violation, unauthorized_execution=facts.unauthorized_execution,
        unverifiable_draft=facts.unverifiable_draft, owner_prefers_search=facts.owner_prefers_search,
    )


def default_report_start(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, end: date, floor: date, now: datetime,
) -> date:
    # A routine brief run is evidence of a pilot day only when the owner marked that exact window.
    activity = union_all(
        select(PilotComparison.day).where(PilotComparison.workspace_id == workspace),
        select(PilotObservation.day).where(
            PilotObservation.workspace_id == workspace, operational_visible(snapshot, PilotObservation.recorded_at, now=now),
        ),
        select(BriefRun.day).join(PilotImportance, (
            (PilotImportance.workspace_id == BriefRun.workspace_id) & (PilotImportance.day == BriefRun.day)
            & (PilotImportance.due_at == BriefRun.due_at) & (PilotImportance.schedule_version == BriefRun.schedule_version)
        )).where(
            BriefRun.workspace_id == workspace, PilotImportance.recorded_at < BriefRun.due_at,
            operational_visible(snapshot, BriefRun.recorded_at, now=now),
            operational_visible(snapshot, PilotImportance.recorded_at, now=now),
        ),
    ).subquery()
    first = db.scalar(select(func.min(activity.c.day)).where(activity.c.day <= end))
    return max(floor, min(end - timedelta(days=13), first or end))


@router.get("/report/{end}")
def read_report(
    end: date, db: Db, identity: OwnerIdentity, request: Request, response: Response, start: date | None = None,
) -> PilotReport:
    workspace = identity.workspace_id
    if end < date.min + timedelta(days=13) or end == date.max:
        raise HTTPException(422, "Comparison report date is out of range")
    if day_bounds(end, "Europe/Moscow")[1] > datetime.now(UTC):
        raise HTTPException(422, "Choose an elapsed reporting day")
    floor = end - timedelta(days=min(89, (end - date.min).days))
    if start is not None and not floor <= start <= end:
        raise HTTPException(422, "Choose a report period of at most 90 days")
    lock_comparisons(db, workspace)
    measured = scope_for_day(db, workspace, end)
    if measured is not None:
        if start is not None and start < measured.start_day:
            raise HTTPException(422, "Choose a report period inside the measured pilot")
        start = start or measured.start_day
    else:
        previous_end = db.scalar(select(func.max(PilotScope.end_day)).where(
            PilotScope.workspace_id == workspace, PilotScope.end_day < end,
        ))
        if previous_end is not None and previous_end >= floor:
            if start is not None and start <= previous_end:
                raise HTTPException(422, "Choose a report period outside the measured pilot")
            floor = previous_end + timedelta(days=1)
    pairs = list(db.scalars(select(PilotComparison).where(
        PilotComparison.workspace_id == workspace, PilotComparison.day.between(start or floor, end),
        PilotComparison.scope_start_day == (measured.start_day if measured is not None else None),
    ).order_by(PilotComparison.day)))
    for source in sorted({Slot.model_validate(slot).source_id for pair in pairs for slot in pair.slots}):
        lock_source(db, workspace, source)
    settings = settings_for(request)
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    empty_observation = ObservationFacts()
    days = []
    checked_cases: set[UUID] = set()
    frozen_settings: str | None = None
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        now = datetime.now(UTC)
        if start is None:
            start = default_report_start(db, workspace, snapshot, end, floor, now)
        available = {pair.day: pair for pair in pairs if pair.day >= start}
        observations: dict[date, ObservationFacts] = {}
        observation_rows = db.scalars(select(PilotObservation).where(
            PilotObservation.workspace_id == workspace, PilotObservation.day.between(start, end),
            operational_visible(snapshot, PilotObservation.recorded_at, now=now),
        ).order_by(PilotObservation.day, PilotObservation.version.desc()))
        for row in observation_rows:
            facts = ObservationFacts.model_validate(row.facts)
            latest = observations.setdefault(row.day, facts)
            latest.access_violation |= facts.access_violation
            latest.unauthorized_execution |= facts.unauthorized_execution
            latest.unverifiable_draft |= facts.unverifiable_draft
        views = {day: comparison_view(db, pair, snapshot, now) for day, pair in available.items()}
        visible_ballots = {view.receipt.id: day for day, view in views.items()
                           if view.state == "ready" and view.receipt is not None and view.receipt.project_arm is not None}
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            pair = available.get(day)
            facts = observations.get(day, empty_observation)
            facts = facts.model_copy(update={"follow_ups": [item for item in facts.follow_ups if (
                item.ballot_id in visible_ballots and visible_ballots[item.ballot_id] <= day
            )]})
            holdout = []
            for case in facts.holdout:
                if frozen_settings is None:
                    frozen_settings = case.frozen_settings
                if case.frozen_settings == frozen_settings and case.id not in checked_cases:
                    holdout.append(case)
                    checked_cases.add(case.id)
            delivery = delivery_for(pilot_window(db, workspace, day, snapshot, now, settings.personal_bot), facts)
            if pair is None:
                if day in observations or (delivery is not None and (delivery.delivered_at is not None or delivery.release_state != "pending")):
                    days.append(with_observations(PilotDay(day, "incomplete", delivery=delivery), facts, holdout))
                continue
            view = views[day]
            project, control = (view.a, view.b) if pair.project_first else (view.b, view.a)
            values = {rating.id: rating for rating in view.receipt.ratings} if view.receipt and view.receipt.project_arm else {}
            ballot = db.get(PilotBallot, (workspace, day))
            choice: DayChoice | None = None
            if ballot is not None:
                if ballot.choice in ("a", "b"):
                    choice = "project" if (ballot.choice == "a") == pair.project_first else "control"
                elif ballot.choice == "tie":
                    choice = "tie"
                elif ballot.choice == "unmatched":
                    choice = "unmatched"
                elif ballot.choice == "skipped":
                    choice = "skipped"
            days.append(with_observations(PilotDay(
                day, view.state, tuple(rating_for(card, values) for card in project),
                tuple(rating_for(card, values) for card in control), choice=choice,
                active_seconds=ballot.active_seconds if ballot is not None else None,
                longest_pause_seconds=ballot.longest_pause_seconds if ballot is not None else None, delivery=delivery,
            ), facts, holdout))
        no_cache(response)
        return score(days, period=(start, end))


@router.get("/{day}")
def read_comparison(day: date, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> ComparisonView:
    workspace = identity.workspace_id
    pair = existing_pair(db, workspace, day)
    lock_pair_sources(db, pair)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        no_cache(response)
        return comparison_view(db, pair, snapshot, datetime.now(UTC))


@router.post("/{day}")
def create_comparison(
    day: date, body: PrepareComparison, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> ComparisonView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_comparisons(db, workspace)
    measured = scope_for_day(db, workspace, day)
    scopes = set(scope_policies(measured)) if measured is not None else None
    if measured is not None and (body.timezone != TIMEZONE or body.source_ids is not None and set(body.source_ids) != scopes):
        raise HTTPException(422, "Use the recorded source scope and timezone for this pilot day")
    pair = db.get(PilotComparison, (workspace, day))
    if pair is not None:
        if not pair_matches_scope(pair, measured):
            raise HTTPException(422, "The saved comparison belongs to a different source scope")
        return read_comparison(day, db, identity, request, response)
    if day == date.max:
        raise HTTPException(422, "Comparison date is out of range")
    if scopes is None:
        known = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace, Source.is_public.is_(True))))
        excluded = set(db.scalars(select(PilotSourceGrant.source_id).where(PilotSourceGrant.workspace_id == workspace)))
        scopes = known - excluded if body.source_ids is None else set(body.source_ids)
        if not scopes.issubset(known - excluded):
            raise HTTPException(404, "Comparison source unavailable")
    for source in sorted(scopes):
        lock_source(db, workspace, source)
    db.scalars(select(Project.id).where(Project.workspace_id == workspace).order_by(Project.id).with_for_update()).all()
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    pair, feedback_revision = freeze_comparison(db, workspace, snapshot, scopes, day, body.timezone, datetime.now(UTC),
                                               measured=measured)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        if pair.slots and feedback_sequence(db, workspace) != feedback_revision:
            raise HTTPException(409, "Review settings changed")
        result = comparison_view(db, pair, snapshot, datetime.now(UTC))
        if pair.slots and result.state != "ready":
            raise HTTPException(409, "Comparison material changed")
        db.add(pair)
        db.commit()
    no_cache(response)
    return result


@router.post("/{day}/vote")
def vote_comparison(
    day: date, body: Vote, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> ComparisonView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_comparisons(db, workspace)
    pair = existing_pair(db, workspace, day)
    if body.comparison_id != pair.id:
        raise HTTPException(409, "Comparison changed")
    lock_pair_sources(db, pair)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    ratings = sorted(body.ratings, key=lambda rating: rating.id)
    serialized = [rating.model_dump(mode="json") for rating in ratings]
    signature = digest([str(pair.id), body.choice, serialized, body.active_seconds, body.longest_pause_seconds])
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        current = comparison_view(db, pair, snapshot, datetime.now(UTC))
        saved = db.get(PilotBallot, (workspace, day))
        if saved is not None:
            if saved.id != body.action_id or saved.request_digest != signature:
                raise HTTPException(409, "A rating is already saved")
        else:
            if current.state != "ready":
                raise HTTPException(409, "Comparison material unavailable")
            existing_action = db.scalar(select(PilotBallot.day).where(
                PilotBallot.workspace_id == workspace, PilotBallot.id == body.action_id,
            ))
            if existing_action is not None:
                raise HTTPException(409, "Rating action already used")
            supplied = {rating.id for rating in ratings}
            expected = {card.id for card in (*current.a, *current.b)}
            if len(supplied) != len(ratings) or not supplied.issubset(expected):
                raise HTTPException(422, "Choose ratings from this comparison")
            if body.choice in ("a", "b", "tie") and (supplied != expected or not all(rating.complete for rating in ratings)):
                raise HTTPException(422, "Complete both variants or skip the comparison")
            ballot = PilotBallot(workspace_id=workspace, day=day, id=body.action_id, request_digest=signature,
                                 choice=body.choice, ratings=serialized, recorded_at=datetime.now(UTC),
                                 active_seconds=body.active_seconds, longest_pause_seconds=body.longest_pause_seconds)
            db.add(ballot)
            db.flush()
            current = comparison_view(db, pair, snapshot, datetime.now(UTC))
            if current.state != "ready":
                raise HTTPException(409, "Comparison material unavailable")
            db.commit()
    no_cache(response)
    return current
