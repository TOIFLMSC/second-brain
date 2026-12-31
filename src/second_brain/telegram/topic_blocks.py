"""Contiguous archive entries and journal checks shared by review and the reader."""

from datetime import timedelta
from itertools import batched, pairwise

from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.revocation_journal import JournalSnapshot
from second_brain.telegram.batch_planning import FORWARD_GAP
from second_brain.telegram.catalog import (
    PRIVATE_HISTORY_SIZE,
    PrivateHistory,
    PrivateHistoryMessage,
)
from second_brain.telegram.topic_watch import WatchTarget
from second_brain.telegram.topic_watch_models import TopicMessage
from second_brain.telegram_catalog import visible_history


def entry_prefix(items: list[PrivateHistoryMessage]) -> list[PrivateHistoryMessage]:
    for index, (left, right) in enumerate(pairwise(items), 1):
        album = left.grouped_id is not None and left.grouped_id == right.grouped_id
        burst = (left.forwarded and right.forwarded and not left.reply_to and not right.reply_to
                 and timedelta(0) <= right.occurred_at - left.occurred_at <= FORWARD_GAP)
        if not album and not burst:
            return items[:index]
    return items


def archive_entry(db: Session, target: WatchTarget, first: int, through: int) -> list[PrivateHistoryMessage]:
    items: list[PrivateHistoryMessage] = []
    while first <= through:
        rows = db.scalars(select(TopicMessage).where(
            TopicMessage.workspace_id == target.workspace_id, TopicMessage.source_id == target.source_id,
            TopicMessage.message_id >= first, TopicMessage.message_id <= through,
        ).order_by(TopicMessage.message_id).limit(PRIVATE_HISTORY_SIZE)).all()
        page = [PrivateHistoryMessage.model_validate(row.body) for row in rows]
        prefix = entry_prefix(items[-1:] + page)
        items.extend(prefix[1:] if items else prefix)
        if not page or prefix[-1] != page[-1] or len(page) < PRIVATE_HISTORY_SIZE:
            break
        first = page[-1].id + 1
    return items


def visible_items(items: list[PrivateHistoryMessage], target: WatchTarget,
                  snapshot: JournalSnapshot) -> list[PrivateHistoryMessage]:
    return [item for chunk in batched(items, PRIVATE_HISTORY_SIZE)
            for item in visible_history(PrivateHistory(items=list(chunk)), target.scope, snapshot).items]
