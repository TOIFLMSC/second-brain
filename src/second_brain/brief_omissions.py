"""Sample omitted events from the frozen review inputs."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.auth import OwnerIdentity, active_owner_session
from second_brain.brief import day_bounds
from second_brain.brief_comparison import (
    OmissionReference,
    OmissionStage,
    Slot,
    comparison_view,
    digest,
    no_cache,
)
from second_brain.brief_pilot_scope import lock_comparisons, scope_for_day
from second_brain.comparison_models import PilotBallot, PilotComparison
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.retention_access import operational_expired, operational_visible
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available
from second_brain.source_access import lock_source

router = APIRouter(prefix="/brief/comparisons")
WEEK_DAYS = 7
SAMPLE_LIMIT = 10
AuditDayState = Literal["auditable", "missing", "incomplete_coverage", "awaiting_review", "unavailable"]


class AuditDay(BaseModel):
    day: date
    state: AuditDayState


class OmittedEvent(BaseModel):
    day: date
    event_id: UUID
    source_id: UUID
    revision_id: UUID
    stage: OmissionStage


class WeeklyOmissions(BaseModel):
    start: date
    end: date
    days: list[AuditDay]
    sample: list[OmittedEvent]


def sample_omissions(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, end: date, now: datetime,
    candidates: dict[UUID, list[tuple[date, OmissionReference]]],
) -> list[OmittedEvent]:
    possible_groups = {(item.source_id, item.topic_id) for events in candidates.values() for _, item in events}
    groups: set[tuple[UUID, int | None]] = set()
    first: list[OmittedEvent] = []
    additional: list[OmittedEvent] = []
    for event_id in sorted(candidates, key=lambda identifier: digest([str(workspace), end.isoformat(), str(identifier)])):
        for day, item in candidates[event_id]:
            scope = CaptureScope(workspace, item.source_id, item.policy_ref)
            if not evidence_available(db, snapshot, [EvidenceRef(scope, item.revision_id)], AccessMode.ANALYZE, now=now):
                continue
            found = OmittedEvent(day=day, event_id=event_id, source_id=item.source_id,
                                 revision_id=item.revision_id, stage=item.stage)
            group = item.source_id, item.topic_id
            if group not in groups:
                first.append(found)
                groups.add(group)
            elif len(additional) < SAMPLE_LIMIT:
                additional.append(found)
            break
        if len(first) == SAMPLE_LIMIT or (groups == possible_groups and len(first) + len(additional) >= SAMPLE_LIMIT):
            break
    return (first + additional)[:SAMPLE_LIMIT]


@router.get("/omissions/{end}")
def read_weekly_omissions(end: date, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> WeeklyOmissions:
    if end < date.min + timedelta(days=WEEK_DAYS - 1) or end == date.max:
        raise HTTPException(422, "Audit date is out of range")
    if day_bounds(end, "Europe/Moscow")[1] > datetime.now(UTC):
        raise HTTPException(422, "Choose an elapsed audit day")
    start = end - timedelta(days=WEEK_DAYS - 1)
    workspace = identity.workspace_id
    lock_comparisons(db, workspace)
    measured = scope_for_day(db, workspace, end)
    pairs = list(db.scalars(select(PilotComparison).where(
        PilotComparison.workspace_id == workspace, PilotComparison.day.between(start, end),
        PilotComparison.scope_start_day == (measured.start_day if measured is not None else None),
    ).order_by(PilotComparison.day.desc())))
    refs = {pair.day: [OmissionReference.model_validate(row) for row in pair.omission_refs]
            for pair in pairs if pair.omission_refs is not None}
    slots = {pair.day: [Slot.model_validate(row) for row in pair.slots] for pair in pairs}
    source_ids = {row.source_id for day_refs in refs.values() for row in day_refs}
    source_ids.update(row.source_id for day_slots in slots.values() for row in day_slots)
    for source_id in sorted(source_ids):
        lock_source(db, workspace, source_id)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        now = datetime.now(UTC)
        reviewed = set(db.scalars(select(PilotBallot.day).where(
            PilotBallot.workspace_id == workspace, PilotBallot.day.between(start, end),
            operational_visible(snapshot, PilotBallot.recorded_at, now=now),
        )))
        # A retained comparison can prove that an event was shown even when it predates the omission inventory.
        retained = {pair.day: pair for pair in pairs if not operational_expired(snapshot, pair.created_at, now=now)}
        shown = {slot.event_id for day in retained for slot in slots[day]}
        states: dict[date, AuditDay] = {}
        candidates: dict[UUID, list[tuple[date, OmissionReference]]] = defaultdict(list)
        state: AuditDayState
        for pair in pairs:
            day = pair.day
            if day not in retained:
                state = "unavailable"
            elif not pair.coverage_complete:
                state = "incomplete_coverage"
            elif pair.state == "ready" and day not in reviewed:
                state = "awaiting_review" if comparison_view(db, pair, snapshot, now).state == "ready" else "unavailable"
            elif day not in refs:
                state = "unavailable"
            else:
                state = "auditable"
                for item in refs[day]:
                    if item.event_id not in shown:
                        candidates[item.event_id].append((day, item))
            states[day] = AuditDay(day=day, state=state)
        awaiting = any(day.state == "awaiting_review" for day in states.values())
        sample = [] if awaiting else sample_omissions(db, workspace, snapshot, end, now, candidates)
    days = [start + timedelta(days=offset) for offset in range(WEEK_DAYS)]
    no_cache(response)
    return WeeklyOmissions(start=start, end=end, days=[states.get(day, AuditDay(day=day, state="missing")) for day in days],
                           sample=sample)
