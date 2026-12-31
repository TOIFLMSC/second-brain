"""Read and confirm the owner's personal brief schedule."""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session, load_only

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief_models import (
    BriefRestoreFence,
    BriefRun,
    BriefSchedule,
    BriefScheduleAction,
)
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.retention_access import operational_expired
from second_brain.revocation_journal import JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import PersonalBotLink
from second_brain.telegram.delivery import confirmed

router = APIRouter(prefix="/brief/schedule")
DEFAULT_TIME = "09:00"
TIMEZONE = "Europe/Moscow"
WINDOW_BATCH = 32
type LocalTime = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    day: date
    due_at: datetime
    state: Literal["missed", "quiet", "gap", "unavailable", "unknown", "sent"]
    coverage_complete: bool | None

    @field_serializer("due_at")
    def format_due(self, value: datetime) -> datetime:
        return value.astimezone(UTC)


class ScheduleView(BaseModel):
    state: Literal["off", "active", "paused"]
    version: int
    local_time: str
    timezone: str
    confirmed_link_id: UUID | None
    next_due_at: datetime | None = None
    next_report_day: date | None = None
    pause_reason: Literal["link_changed"] | None = None
    last_run: RunView | None = None
    history_available: bool = True
    preview_due_at: datetime | None = None

    @field_serializer("next_due_at", "preview_due_at")
    def format_due(self, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class ScheduleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: Annotated[int, Field(ge=0, strict=True)]
    action: Literal["enable", "set_time", "pause", "resume"]
    local_time: LocalTime | None = None
    expected_link_id: UUID | None = None
    expected_due_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def time_for_action(self) -> "ScheduleChange":
        if (self.local_time is None) != (self.action == "pause"):
            raise ValueError("Time is required when enabling, editing or resuming")
        if (self.expected_link_id is not None) != (self.action in ("enable", "resume")):
            raise ValueError("The confirmed chat generation is required when enabling or resuming")
        if self.action == "pause" and self.expected_due_at is not None:
            raise ValueError("Pausing does not confirm a due time")
        return self


class ScheduleReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    version: int
    saved_at: datetime

    @field_serializer("saved_at")
    def format_saved_at(self, value: datetime) -> datetime:
        return value.astimezone(UTC)


def next_due(now: datetime, local_time: str, timezone: str) -> datetime:
    zone = ZoneInfo(timezone)
    day = now.astimezone(zone).date()
    clock = time.fromisoformat(local_time)
    due = datetime.combine(day, clock, zone).astimezone(UTC)
    if due <= now:
        due = datetime.combine(day + timedelta(days=1), clock, zone).astimezone(UTC)
    return due


def report_day(due_at: datetime, timezone: str) -> date:
    return due_at.astimezone(ZoneInfo(timezone)).date() - timedelta(days=1)


def due_after_run(now: datetime, local_time: str, timezone: str, last_day: date | None) -> datetime:
    due = next_due(now, local_time, timezone)
    if last_day is not None and report_day(due, timezone) <= last_day:
        following_date = last_day + timedelta(days=2)
        return datetime.combine(following_date, time.fromisoformat(local_time), ZoneInfo(timezone)).astimezone(UTC)
    return due


def next_schedule_due(
    now: datetime, schedule: BriefSchedule, *, preview_time: str | None = None, include_elapsed: bool = False,
) -> datetime:
    local_time = preview_time or schedule.local_time
    last_day = schedule.last_run_day
    if include_elapsed and schedule.next_due_at is not None and schedule.next_due_at <= now:
        # A change of time first records the latest elapsed window using the old clock.
        upcoming = next_due(now, schedule.local_time, schedule.timezone)
        elapsed_day = report_day(upcoming, schedule.timezone) - timedelta(days=1)
        last_day = max(last_day, elapsed_day) if last_day is not None else elapsed_day
    return due_after_run(now, local_time, schedule.timezone, last_day)


def record_due_windows(
    db: Session, schedule: BriefSchedule, checked_at: datetime, *, eligible: Callable[[datetime], bool] | None = None,
) -> date | None:
    reserved = None
    for _ in range(WINDOW_BATCH):
        due_at = schedule.next_due_at
        if due_at is None or due_at > checked_at:
            break
        day = report_day(due_at, schedule.timezone)
        if schedule.last_run_day is None or day > schedule.last_run_day:
            covered = eligible is not None and eligible(due_at)
            db.add(BriefRun(
                workspace_id=schedule.workspace_id, day=day, schedule_version=schedule.version, link_id=schedule.link_id,
                due_at=due_at, recorded_at=checked_at, state="unknown" if covered else "missed",
            ))
            schedule.last_run_day = day
            if covered:
                reserved = day
        schedule.next_due_at = next_schedule_due(due_at, schedule)
    return reserved


def lock_schedule(db: Session, workspace_id: UUID) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"second-brain:brief-schedule:{workspace_id}",
    }).close()


def pairing_matches(schedule: BriefSchedule, pairing: PersonalBotLink | None) -> bool:
    return pairing is not None and (pairing.bot_id, pairing.link_id) == (schedule.bot_id, schedule.link_id)


def preview_schedule_due(
    schedule: BriefSchedule | None, pairing: PersonalBotLink | None, local_time: str, now: datetime,
    *, restored_day: date | None = None,
) -> datetime | None:
    if schedule is None:
        return due_after_run(now, local_time, TIMEZONE, restored_day)
    if schedule.state == "active" and pairing_matches(schedule, pairing) and local_time == schedule.local_time:
        return schedule.next_due_at
    return next_schedule_due(now, schedule, preview_time=local_time, include_elapsed=True)


def restore_day(db: Session, workspace_id: UUID, schedule: BriefSchedule | None) -> date | None:
    fence = db.get(BriefRestoreFence, workspace_id) if schedule is None else None
    return fence.blocked_through if fence else None


def current_pairing(db: Session, workspace: UUID, config: BotConfig | None) -> PersonalBotLink | None:
    if config is None:
        return None
    link = db.get(PersonalBotLink, (workspace, config.bot_id), options=[load_only(
        PersonalBotLink.link_id, PersonalBotLink.expected_user_id, PersonalBotLink.expires_at
    )])
    return confirmed(link, config)


@router.get("")
def read_schedule(
    db: Db, identity: OwnerIdentity, request: Request, response: Response, preview_time: LocalTime | None = None,
) -> ScheduleView:
    workspace = identity.workspace_id
    settings = settings_for(request)
    schedule = db.get(BriefSchedule, workspace)
    pairing = current_pairing(db, workspace, settings.personal_bot)
    link_id = pairing.link_id if pairing is not None else None
    preview_due = preview_schedule_due(
        schedule, pairing, preview_time, datetime.now(UTC), restored_day=restore_day(db, workspace, schedule),
    ) if preview_time is not None else None
    response.headers["Cache-Control"] = "no-store"
    if schedule is None:
        return ScheduleView(state="off", version=0, local_time=DEFAULT_TIME, timezone=TIMEZONE,
                            confirmed_link_id=link_id, preview_due_at=preview_due)
    paused_for_pairing = schedule.state == "active" and not pairing_matches(schedule, pairing)
    active = schedule.state == "active" and not paused_for_pairing
    next_due_at = schedule.next_due_at if active else None
    last_run = None
    history_available = True
    if schedule.last_run_day is not None:
        run = db.scalar(select(BriefRun).where(BriefRun.workspace_id == workspace).order_by(BriefRun.day.desc()).limit(1))
        if run is not None:
            try:
                journal, snapshot = checked_journal(db, settings.revocations, workspace)
                with journal.guard_epoch(snapshot.epoch):
                    if not operational_expired(snapshot, run.recorded_at, now=datetime.now(UTC)):
                        last_run = RunView.model_validate(run)
            except JournalUnavailable:
                history_available = False
    return ScheduleView(
        state="active" if active else "paused", version=schedule.version, local_time=schedule.local_time,
        timezone=schedule.timezone, confirmed_link_id=link_id,
        next_due_at=next_due_at, next_report_day=report_day(next_due_at, schedule.timezone) if next_due_at else None,
        pause_reason="link_changed" if paused_for_pairing else None,
        last_run=last_run, history_available=history_available,
        preview_due_at=preview_due,
    )


@router.get("/actions/{action_id}")
def read_receipt(action_id: UUID, db: Db, identity: OwnerIdentity, response: Response) -> ScheduleReceipt:
    action = db.get(BriefScheduleAction, (identity.workspace_id, action_id))
    if action is None:
        raise HTTPException(404, "Schedule action unavailable")
    response.headers["Cache-Control"] = "no-store"
    return ScheduleReceipt.model_validate(action)


def apply_schedule_change(
    db: Session, workspace: UUID, schedule: BriefSchedule | None, pairing: PersonalBotLink | None,
    change: ScheduleChange, now: datetime, *, restored_day: date | None,
) -> BriefSchedule:
    if schedule is None:
        if change.action != "enable" or pairing is None or change.local_time is None:
            raise HTTPException(409, "Confirm a personal Telegram chat before enabling the schedule")
        schedule = BriefSchedule(
            workspace_id=workspace, version=1, state="active", timezone=TIMEZONE,
            local_time=change.local_time, next_due_at=due_after_run(now, change.local_time, TIMEZONE, restored_day),
            bot_id=pairing.bot_id, link_id=pairing.link_id, last_run_day=restored_day,
        )
        db.add(schedule)
        db.flush()
        return schedule
    if change.action == "enable":
        raise HTTPException(409, "Schedule already exists")
    reschedule = change.action == "resume" or (change.local_time is not None and change.local_time != schedule.local_time)
    if change.action == "resume" and (pairing is None or (schedule.state == "active" and pairing_matches(schedule, pairing))):
        raise HTTPException(409, "Choose a confirmed chat and a paused schedule")
    if change.action == "set_time" and schedule.state == "active" and not pairing_matches(schedule, pairing):
        raise HTTPException(409, "Confirm the new chat and resume the schedule explicitly")
    if change.action == "pause" or reschedule:
        while schedule.next_due_at is not None and schedule.next_due_at <= now:
            record_due_windows(db, schedule, now)
            db.flush()
    if change.action == "pause":
        schedule.state = "paused"
        schedule.next_due_at = None
    elif change.action == "resume" and pairing is not None:
        schedule.state = "active"
        schedule.bot_id, schedule.link_id = pairing.bot_id, pairing.link_id
    if change.local_time is not None:
        schedule.local_time = change.local_time
    if schedule.state == "active" and reschedule:
        schedule.next_due_at = next_schedule_due(now, schedule)
    schedule.version += 1
    return schedule


@router.post("/actions", status_code=201)
def save_schedule(
    body: ScheduleChange, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> ScheduleReceipt:
    workspace = identity.workspace_id
    config = settings_for(request).personal_bot
    lock_owner_session(db, identity.token_digest)
    pairing = confirmed(lock_link(db, workspace, config), config) if config is not None else None
    lock_schedule(db, workspace)
    active_owner_session(db, identity.token_digest)
    return save_change(body, db, workspace, pairing, response)


def save_change(
    body: ScheduleChange, db: Session, workspace: UUID, pairing: PersonalBotLink | None, response: Response,
) -> ScheduleReceipt:
    response.headers["Cache-Control"] = "no-store"
    excluded = {"expected_due_at"} if body.expected_due_at is None else None
    action_digest = sha256(body.model_dump_json(exclude=excluded).encode()).hexdigest()
    previous = db.get(BriefScheduleAction, (workspace, body.id))
    if previous is not None:
        if previous.change_digest != action_digest:
            raise HTTPException(409, "Schedule action ID was already used")
        response.status_code = 200
        return ScheduleReceipt.model_validate(previous)
    schedule = db.get(BriefSchedule, workspace)
    if (schedule.version if schedule is not None else 0) != body.expected_version:
        raise HTTPException(409, "Schedule changed; reload its current settings")
    if body.expected_link_id is not None and (pairing is None or pairing.link_id != body.expected_link_id):
        raise HTTPException(409, "Personal Telegram chat changed; review the schedule before confirming")
    now = datetime.now(UTC)
    restored_day = restore_day(db, workspace, schedule)
    if body.expected_due_at is not None and body.local_time is not None and (
        body.expected_due_at != preview_schedule_due(schedule, pairing, body.local_time, now, restored_day=restored_day)
    ):
        raise HTTPException(409, "The first scheduled window moved; review the schedule before confirming")
    saved = apply_schedule_change(db, workspace, schedule, pairing, body, now, restored_day=restored_day)
    receipt = BriefScheduleAction(workspace_id=workspace, id=body.id, change_digest=action_digest,
                                  version=saved.version, saved_at=now)
    db.add(receipt)
    result = ScheduleReceipt.model_validate(receipt)
    db.commit()
    return result
