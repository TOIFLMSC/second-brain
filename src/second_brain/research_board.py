"""Read-only projection for the project boards, including the shared pre-selection queue."""
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain

from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.revocation_journal import JournalSnapshot
from second_brain.telegram.catalog import PrivateHistoryMessage
from second_brain.telegram.topic_blocks import entry_prefix, visible_items
from second_brain.telegram.topic_watch import WatchTarget, watch_state
from second_brain.telegram.topic_watch_models import (
    ManualFinding,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicMessage,
    TopicWatch,
    latest_edition,
)


def entries(items: Iterator[PrivateHistoryMessage]) -> Iterator[list[PrivateHistoryMessage]]:
    """Keep album/forward boundaries intact across fetch batches."""
    batch: list[PrivateHistoryMessage] = []
    for item in items:
        if batch and len(entry_prefix([batch[-1], item])) == 1:
            yield batch
            batch = []
        batch.append(item)
    if batch:
        yield batch


def visible_entry(batch: list[PrivateHistoryMessage], target: WatchTarget, snapshot: JournalSnapshot) -> dict | None:
    if not batch or visible_items(batch, target, snapshot) != batch:
        return None
    first = batch[0]
    return {
        "source": str(target.source_id), "anchor": first.id, "count": len(batch), "origin": first.origin,
        "title": next((" ".join(m.body.split())[:140] for m in batch if m.body.strip()), "Вложение"),
        "date": first.occurred_at.isoformat(),
    }


def checks(db: Session, row: TopicWatch, snapshot: JournalSnapshot, active: set[tuple[str, int]],
           post: dict, edition: int) -> list[dict]:
    meta = row.research_progress
    if (not meta or not row.retry_after or meta["epoch"] != snapshot.epoch or meta["anchor"] != post["anchor"]
            or meta["edition"] != edition or meta["lease"] != row.retry_after.astimezone(UTC).isoformat()):
        return []
    receipts = db.execute(select(ResearchTurn.project_id, ResearchStep.thread_id).outerjoin(ResearchStep).where(
        ResearchTurn.workspace_id == row.workspace_id, ResearchTurn.source_id == row.source_id,
        ResearchTurn.generation == row.generation, ResearchTurn.anchor_id == post["anchor"],
        ResearchTurn.edition == edition, ResearchTurn.attempt == meta["attempt"],
    ))
    started = {str(pid): bool(step) for pid, step in receipts if pid}
    selected = []
    for item in meta["projects"]:
        pid = item["id"]
        if (pid, item["revision"]) in active:
            complete = item["cached"] or started.get(pid)
            selected.append({
                **post, "project_id": pid, "title": item["title"], "kind": item["kind"],
                "progress": "finalizing" if complete else "checking" if pid in started else "selected",
            })
    return selected


def flow(db: Session, target: WatchTarget, snapshot: JournalSnapshot,
         active: set[tuple[str, int]]) -> Iterator[dict]:
    row = watch_state(db, target)
    if not row or not row.history_ready:
        return
    workspace, source = target.workspace_id, target.source_id
    running = row.analysis_state == "processing" and row.retry_after is not None and row.retry_after > datetime.now(UTC)
    if running:
        review = db.scalar(select(TopicFinding).where(
            TopicFinding.workspace_id == workspace, TopicFinding.source_id == source,
            TopicFinding.reviewed_at.is_(None)))
        if review:
            version, body = latest_edition(db, review)
            keys = body.get("entry_ids", [review.anchor_id])
            batch = [PrivateHistoryMessage.model_validate(m.body) for m in db.scalars(select(TopicMessage).where(
                TopicMessage.workspace_id == workspace, TopicMessage.source_id == source,
                TopicMessage.message_id.in_(keys)).order_by(TopicMessage.message_id))]
            post = visible_entry(batch, target, snapshot)
            if post and keys == [m.id for m in batch]:
                yield {**post, "running": True, "checks": checks(db, row, snapshot, active, post, version + 1)}
            running = False
    from second_brain.relevance import VERSION
    from second_brain.telegram.research_archive import digest

    done = {tuple(body.get("entry_ids", [anchor])) for anchor, body in db.execute(select(
        ManualFinding.anchor_id, ManualFinding.body).where(
        ManualFinding.workspace_id == workspace, ManualFinding.source_id == source,
    ))}
    saved = {anchor: signature for anchor, signature in db.execute(select(
        ResearchTurn.anchor_id, ResearchStep.fingerprint).join(ResearchStep).where(
        ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source,
        ResearchTurn.generation == target.generation, ResearchTurn.edition < 0,
        ResearchStep.slot == "benchmark-complete", ResearchStep.body["epoch"].as_integer() == snapshot.epoch,
        ResearchStep.body["policy"].as_string() == VERSION, ResearchStep.body["saved"].as_boolean().is_(True)))}

    messages = db.scalars(select(TopicMessage.body).where(
        TopicMessage.workspace_id == workspace, TopicMessage.source_id == source,
        TopicMessage.message_id > row.analyzed_through, TopicMessage.message_id <= row.through_id,
    ).order_by(TopicMessage.message_id).execution_options(yield_per=256))
    for batch in entries(PrivateHistoryMessage.model_validate(m) for m in messages):
        current, running = running, False
        if not current and (tuple(m.id for m in batch) in done
                            or (batch[0].id in saved and digest(batch) == saved[batch[0].id])):
            continue
        post = visible_entry(batch, target, snapshot)
        if post:
            yield {**post, "running": current, "checks": checks(db, row, snapshot, active, post, 0) if current else []}


def board(db: Session, watched: list[WatchTarget], snapshot: JournalSnapshot, active: set[tuple[str, int]],
          projects: dict[str, str], groups: list[dict], selected: list[dict], detail: dict | None,
          page: int) -> dict:
    def lane(group: dict) -> str:
        event = next(e for e in reversed(group["events"]) if not e["repeat"])
        if group["state"] == "uncertain" and not event.get("relevance") and event["result"]:
            return "open"
        return str(group["state"])

    counts = Counter(g["project_id"] for g in groups if lane(g) == "open")
    prospective_counts = Counter(g["project_id"] for g in groups if lane(g) == "prospective")
    pending, running, validating = [], [], []
    total = 0
    for post in chain.from_iterable(flow(db, t, snapshot, active) for t in watched):
        cards = post.pop("checks")
        if cards:
            validating.extend(cards)
        elif post.pop("running"):
            running.append(post)
        else:
            if (page-1)*30 <= total < page*30:
                pending.append(post)
            total += 1
    return {
        "projects": projects, "counts": counts, "prospective_counts": prospective_counts, "detail": detail, "pending": pending, "incoming": total,
        "processing": running, "checks": validating,
        "states": sorted({row.analysis_state for t in watched if (row := watch_state(db, t))}),
        "items": [
            {k: g[k] for k in ("id", "project_id", "state", "title", "kind")} | {
                "anchor": g["events"][-1]["anchor"], "date": g["events"][-1]["date"],
                "lane": lane(g), "count": len(g["events"]),
            } for g in selected
        ],
    }
