"""Poll only the configured private source and keep a durable, local message cursor."""

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.db import Owner
from second_brain.revoke import JournalUnavailable, checked_journal
from second_brain.settings import Settings
from second_brain.source_access import lock_source, lock_telegram_peer
from second_brain.sources import source_view
from second_brain.telegram.catalog import (
    CatalogError,
    PrivateHistoryPage,
    PrivateHistoryRequest,
    TelegramCatalog,
)
from second_brain.telegram.topic_watch_models import TopicMessage, TopicWatch
from second_brain.telegram_catalog import visible_history

logger = logging.getLogger(__name__)
POLL_SECONDS = 30


@dataclass(frozen=True)
class WatchTarget:
    workspace_id: UUID
    source_id: UUID
    generation: int
    scope: PrivateHistoryRequest


@dataclass(frozen=True)
class Scan:
    through: int
    upper: int | None
    before: int | None
    ready: bool


def configured_watch() -> UUID | None:
    raw = os.environ.get("SECOND_BRAIN_TELEGRAM_WATCH_SOURCE")
    return UUID(raw) if raw else None


def watch_target(db: Session, settings: Settings, source_id: UUID) -> WatchTarget:
    workspace_id = db.scalar(select(Owner.workspace_id))
    if workspace_id is None:
        raise CatalogError(409, "telegram_topic_unavailable")
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    source = source_view(db, workspace_id, snapshot, source_id)
    if not source.private_history or source.topic_id is None:
        raise CatalogError(409, "telegram_topic_unavailable")
    return WatchTarget(workspace_id, source_id, source.generation,
                       PrivateHistoryRequest(peer_id=source.peer_id, topic_id=int(source.topic_id)))


def scan_state(row: TopicWatch) -> Scan:
    return Scan(row.through_id, row.pending_upper, row.page_before, row.history_ready)


def watch_state(db: Session, target: WatchTarget) -> TopicWatch | None:
    row = db.get(TopicWatch, (target.workspace_id, target.source_id), populate_existing=True)
    if row is not None and row.generation != target.generation:
        raise CatalogError(409, "telegram_topic_changed")
    return row


def lock_watch(db: Session, settings: Settings, target: WatchTarget) -> None:
    lock_telegram_peer(db, target.workspace_id, "supergroup", int(target.scope.peer_id))
    lock_source(db, target.workspace_id, target.source_id)
    if watch_target(db, settings, target.source_id) != target:
        raise CatalogError(409, "telegram_topic_changed")


def commit_page(
    db: Session, settings: Settings, target: WatchTarget, reader_id: int,
    previous: Scan | None, page: PrivateHistoryPage,
) -> bool:
    lock_watch(db, settings, target)
    row = watch_state(db, target)
    if (scan_state(row) if row is not None else None) != previous:
        return False
    now = datetime.now(UTC)
    if row is None:
        row = TopicWatch(
            workspace_id=target.workspace_id, source_id=target.source_id, generation=target.generation,
            reader_id=reader_id, through_id=0, pending_upper=None, page_before=None, history_ready=False,
            analyzed_through=0, checked_at=now, analysis_state="idle",
            budget_day=None, requests_today=0, retry_after=None,
        )
        db.add(row)
        db.flush()
    if row.history_ready:
        return False
    if row.reader_id != reader_id:
        raise CatalogError(409, "telegram_topic_reader_changed")
    journal, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
    with journal.guard_epoch(snapshot.epoch):
        row.checked_at = now
        items = visible_history(page.history, target.scope, snapshot).items
        for item in items:
            if item.id <= row.through_id or (row.page_before is not None and item.id >= row.page_before):
                continue
            db.execute(insert(TopicMessage).values(
                workspace_id=target.workspace_id, source_id=target.source_id, message_id=item.id,
                body=item.model_dump(mode="json"),
            ).on_conflict_do_nothing()).close()
        if page.oldest is None:
            row.through_id = row.pending_upper or row.through_id
            row.pending_upper, row.page_before = None, None
            row.history_ready = True
        else:
            if page.oldest <= row.through_id or (row.page_before is not None and page.oldest >= row.page_before):
                raise CatalogError(503, "telegram_topic_page_unavailable")
            row.pending_upper = row.pending_upper or page.newest
            row.page_before = page.oldest
        db.commit()
        return page.oldest is not None


async def watch_topic(
    factory: sessionmaker[Session], settings: Settings, catalog: TelegramCatalog, source_id: UUID, reader_id: int,
) -> None:
    def prepare() -> tuple[WatchTarget, Scan | None]:
        with factory() as db:
            target = watch_target(db, settings, source_id)
            row = watch_state(db, target)
            if row is not None and row.reader_id != reader_id:
                raise CatalogError(409, "telegram_topic_reader_changed")
            return target, scan_state(row) if row is not None else None

    def commit(target: WatchTarget, state: Scan | None, page: PrivateHistoryPage) -> bool:
        with factory() as db:
            return commit_page(db, settings, target, reader_id, state, page)

    while True:
        delay = POLL_SECONDS
        try:
            target, state = await asyncio.to_thread(prepare)
            if state is not None and state.ready:
                return
            page = await catalog.private_history_page(
                target.scope, after=state.through if state else 0, before=(state.before or 0) if state else 0,
                include_media=True,
            )
            if await asyncio.to_thread(commit, target, state, page):
                delay = 1
        except CatalogError as error:
            delay = max(POLL_SECONDS, error.retry_after or 0)
            logger.warning("Private Telegram source waits for the next check (%s)", error.code)
        except (HTTPException, JournalUnavailable, OSError, SQLAlchemyError, TimeoutError) as error:
            logger.warning("Private Telegram source waits for the next check (%s)", type(error).__name__)
        await asyncio.sleep(delay)


def watch_healthy(row: TopicWatch, now: datetime) -> bool:
    return row.checked_at >= now - timedelta(seconds=3 * POLL_SECONDS)
