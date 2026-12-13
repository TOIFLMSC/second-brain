"""Read and confirm the owner's personal brief schedule."""

from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief_models import BriefSchedule, BriefScheduleAction
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import PersonalBotLink
from second_brain.telegram.delivery import confirmed

router = APIRouter(prefix="/brief/schedule")
DEFAULT_TIME = "09:00"
TIMEZONE = "Europe/Moscow"
type LocalTime = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]


class ScheduleView(BaseModel):
    state: Literal["off", "active", "paused"]
    version: int
    local_time: str
    timezone: str
    confirmed_link_id: UUID | None
    next_due_at: datetime | None = None
    pause_reason: Literal["link_changed"] | None = None

    @field_serializer("next_due_at")
    def format_due(self, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class ScheduleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    expected_version: Annotated[int, Field(ge=0, strict=True)]
    action: Literal["enable", "set_time", "pause", "resume"]
    local_time: LocalTime | None = None
    expected_link_id: UUID | None = None

    @model_validator(mode="after")
    def time_for_action(self) -> "ScheduleChange":
        if (self.local_time is None) != (self.action == "pause"):
            raise ValueError("Time is required when enabling, editing or resuming")
        if (self.expected_link_id is not None) != (self.action in ("enable", "resume")):
            raise ValueError("The confirmed chat generation is required when enabling or resuming")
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


def lock_schedule(db: Session, workspace_id: UUID) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"second-brain:brief-schedule:{workspace_id}",
    }).close()


def pairing_matches(schedule: BriefSchedule, pairing: PersonalBotLink | None) -> bool:
    return pairing is not None and (pairing.bot_id, pairing.link_id) == (schedule.bot_id, schedule.link_id)


def current_pairing(db: Session, workspace: UUID, config: BotConfig | None) -> PersonalBotLink | None:
    if config is None:
        return None
    return confirmed(db.get(PersonalBotLink, (workspace, config.bot_id)), config)


@router.get("")
def read_schedule(db: Db, identity: OwnerIdentity, request: Request, response: Response) -> ScheduleView:
    workspace = identity.workspace_id
    schedule = db.get(BriefSchedule, workspace)
    pairing = current_pairing(db, workspace, settings_for(request).personal_bot)
    link_id = pairing.link_id if pairing is not None else None
    response.headers["Cache-Control"] = "no-store"
    if schedule is None:
        return ScheduleView(state="off", version=0, local_time=DEFAULT_TIME, timezone=TIMEZONE,
                            confirmed_link_id=link_id)
    paused_for_pairing = schedule.state == "active" and not pairing_matches(schedule, pairing)
    active = schedule.state == "active" and not paused_for_pairing
    return ScheduleView(
        state="active" if active else "paused", version=schedule.version, local_time=schedule.local_time,
        timezone=schedule.timezone, confirmed_link_id=link_id,
        next_due_at=schedule.next_due_at if active else None,
        pause_reason="link_changed" if paused_for_pairing else None,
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
    change: ScheduleChange, now: datetime,
) -> BriefSchedule:
    if schedule is None:
        if change.action != "enable" or pairing is None or change.local_time is None:
            raise HTTPException(409, "Confirm a personal Telegram chat before enabling the schedule")
        schedule = BriefSchedule(
            workspace_id=workspace, version=1, state="active", timezone=TIMEZONE,
            local_time=change.local_time, next_due_at=next_due(now, change.local_time, TIMEZONE),
            bot_id=pairing.bot_id, link_id=pairing.link_id,
        )
        db.add(schedule)
        db.flush()
        return schedule
    if change.action == "enable":
        raise HTTPException(409, "Schedule already exists")
    reschedule = change.action == "resume" or (change.local_time is not None and change.local_time != schedule.local_time)
    if change.action == "pause":
        schedule.state = "paused"
        schedule.next_due_at = None
    elif change.action == "resume":
        if pairing is None or (schedule.state == "active" and pairing_matches(schedule, pairing)):
            raise HTTPException(409, "Choose a confirmed chat and a paused schedule")
        schedule.state = "active"
        schedule.bot_id, schedule.link_id = pairing.bot_id, pairing.link_id
    elif schedule.state == "active" and not pairing_matches(schedule, pairing):
        raise HTTPException(409, "Confirm the new chat and resume the schedule explicitly")
    if change.local_time is not None:
        schedule.local_time = change.local_time
    if schedule.state == "active" and reschedule:
        schedule.next_due_at = next_due(now, schedule.local_time, schedule.timezone)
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
    response.headers["Cache-Control"] = "no-store"
    action_digest = sha256(body.model_dump_json().encode()).hexdigest()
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
    saved = apply_schedule_change(db, workspace, schedule, pairing, body, now)
    receipt = BriefScheduleAction(workspace_id=workspace, id=body.id, change_digest=action_digest,
                                  version=saved.version, saved_at=now)
    db.add(receipt)
    result = ScheduleReceipt.model_validate(receipt)
    db.commit()
    return result
