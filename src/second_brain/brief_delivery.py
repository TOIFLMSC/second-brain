"""Send the reserved daily brief through the confirmed private bot session."""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from unicodedata import category
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.redaction import redacted
from second_brain.brief import BriefCursor, BriefView, build_brief, day_bounds
from second_brain.brief_feedback_store import feedback_sequence
from second_brain.brief_models import BriefRun, BriefSchedule
from second_brain.brief_schedule import lock_schedule, pairing_matches
from second_brain.brief_windows import POLL_CONTINUITY, PollWindow, reserve_window
from second_brain.capture_models import PilotSourceGrant, Source
from second_brain.db import Project
from second_brain.retention_access import operational_expired
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.source_access import lock_source
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.delivery import BotSendUnknown, confirmed, eligible_proposal

type SendBrief = Callable[[int, str, Callable[[], None]], int]


class RunUnavailable(RuntimeError):
    pass


def compact_line(value: str, limit: int) -> str:
    line = " ".join(value.split())
    line = "".join(char for char in line if not category(char).startswith("C"))
    line = redacted(line)
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def render_brief(view: BriefView) -> str:
    day = view.day.strftime("%d.%m.%Y")
    zone = "Москва" if view.timezone == "Europe/Moscow" else view.timezone
    blocks = [f"Second Brain · {day} · {zone}"]
    if not view.coverage_complete:
        blocks.append(
            "Чтение за день подтверждено частично."
            if any(row.status in ("complete", "partial") for row in view.coverage)
            else "Покрытие дня не подтверждено."
        )
    for number, card in enumerate(view.cards, 1):
        blocks.append(
            f"{number}. {compact_line(card.title, 180)}\n"
            f"Проект · {compact_line(card.project_name, 100)}\n"
            f"{compact_line(card.next_step, 240)}"
        )
    blocks.append(f"Откройте «Сегодня» и выберите {day}.")
    return "\n\n".join(blocks)


def delivery_scopes(db: Session, workspace: UUID) -> set[UUID]:
    sources = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace)))
    for source in sorted(sources):
        lock_source(db, workspace, source)
    pilot = set(db.scalars(select(PilotSourceGrant.source_id).where(PilotSourceGrant.workspace_id == workspace)))
    # Lock project state after sources, as ordinary proposal and decision actions do.
    db.scalars(select(Project.id).where(Project.workspace_id == workspace).order_by(Project.id).with_for_update()).all()
    return sources - pilot


def dispatch_brief(
    factory: sessionmaker[Session], journal_config: JournalConfig | None, workspace: UUID, bot: BotConfig,
    poll: PollWindow, send: SendBrief, *, require_worker: Callable[[], None], clock: Callable[[], datetime],
    check_window: Callable[[], None] | None = None,
) -> None:
    require_worker()
    with factory.begin() as db:
        day = reserve_window(db, workspace, bot, poll)
    if day is not None:
        _send_reserved_brief(
            factory, journal_config, workspace, bot, day, send,
            require_worker=require_worker, clock=clock, check_window=check_window,
        )


def _send_reserved_brief(
    factory: sessionmaker[Session], journal_config: JournalConfig | None, workspace: UUID, bot: BotConfig,
    day: date, send: SendBrief, *, require_worker: Callable[[], None], clock: Callable[[], datetime],
    check_window: Callable[[], None] | None,
) -> None:
    body_started = False
    try:
        with factory.begin() as db:
            link = confirmed(lock_link(db, workspace, bot), bot)
            lock_schedule(db, workspace)
            schedule = db.get(BriefSchedule, workspace)
            if (
                schedule is None or schedule.state != "active" or schedule.last_run_day != day
                or link is None or link.chat_id is None or not pairing_matches(schedule, link)
            ):
                raise RunUnavailable("The scheduled recipient changed")
            scopes = delivery_scopes(db, workspace)
            run = db.get(BriefRun, (workspace, day), with_for_update=True)
            if run is None or run.state != "unknown":
                return
            if (run.link_id, run.schedule_version) != (link.link_id, schedule.version):
                raise RunUnavailable("The scheduled run changed")
            due_at, recorded_at = run.due_at, run.recorded_at
            backend = db.scalar(select(func.pg_backend_pid()))
            journal, snapshot = checked_journal(db, journal_config, workspace)
            now = clock()
            start, end = day_bounds(day, schedule.timezone)
            cursor = BriefCursor(
                workspace=workspace, day=day, timezone=schedule.timezone, project=None, source_scope="",
                as_of=min(now, end - timedelta(microseconds=1)), seen={},
            )
            view, expiry = build_brief(
                db, snapshot, scopes, cursor, now, start, end,
                accept=lambda proposal: eligible_proposal(db, journal_config, proposal) is not None,
            )

            def require_current() -> None:
                require_worker()
                if check_window is not None:
                    check_window()
                # The poller's session lock is held on a separate connection.
                # Verify the transaction that still holds recipient and evidence locks.
                with db.no_autoflush:
                    if db.scalar(select(func.pg_backend_pid())) != backend:
                        raise RunUnavailable("The scheduled release transaction changed")
                    if feedback_sequence(db, workspace) != view.feedback_revision:
                        raise RunUnavailable("Feedback changed before the scheduled release")
                instant = clock()
                if (
                    not due_at <= instant <= due_at + POLL_CONTINUITY
                    or (expiry is not None and instant >= expiry)
                    or operational_expired(snapshot, recorded_at, now=instant)
                ):
                    raise RunUnavailable("The scheduled release window or evidence expired")

            def before_body() -> None:
                nonlocal body_started
                if body_started:
                    raise BotSendUnknown("The daily brief transport attempted to replay its body")
                require_current()
                body_started = True

            with journal.guard_epoch(snapshot.epoch):
                require_current()
                run.coverage_complete = view.coverage_complete
                if not view.cards:
                    run.state = "quiet" if view.coverage_complete else "gap"
                    return
                message_id = send(link.chat_id, render_brief(view), before_body)
                if not body_started or type(message_id) is not int or not 0 < message_id < 2**63:
                    raise BotSendUnknown("Telegram did not confirm the scheduled brief")
                run.state, run.message_id = "sent", message_id
    except (BotSendUnknown, RunUnavailable, JournalUnavailable, HTTPException, SQLAlchemyError):
        if not body_started:
            with factory.begin() as db:
                run = db.get(BriefRun, (workspace, day), with_for_update=True)
                if run is not None and run.state == "unknown":
                    run.state = "unavailable"
