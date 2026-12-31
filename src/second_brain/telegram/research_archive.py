"""Plan a benchmark separately from the sequential worker, preserving complete Telegram entries."""
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.research_board import entries
from second_brain.research_library import fingerprint
from second_brain.revocation_journal import JournalSnapshot
from second_brain.telegram.catalog import PrivateHistoryMessage
from second_brain.telegram.topic_blocks import visible_items
from second_brain.telegram.topic_watch import WatchTarget, watch_state
from second_brain.telegram.topic_watch_models import (
    ManualFinding,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicMessage,
    latest_edition,
)


@dataclass(frozen=True)
class Entry:
    ids: tuple[int, ...]
    runs: tuple[str, ...]
    media_group: bool
    attempted: bool
    digest: str


def digest(batch: list[PrivateHistoryMessage]) -> str:
    return fingerprint([m.model_dump(mode="json") for m in batch])


def history(db: Session, target: WatchTarget, snap: JournalSnapshot,
            imported: Iterable[tuple[int, ...]] = ()) -> list[Entry]:
    """External receipts are supplied by a caller already scoped to this source and generation."""
    state = watch_state(db, target)
    if not state or not state.history_ready:
        return []
    wid, sid = target.workspace_id, target.source_id
    runs: dict[tuple[int, ...], list[str]] = defaultdict(list)
    for key in imported:
        runs[key].append("legacy")
    for finding in db.scalars(select(TopicFinding).where(
            TopicFinding.workspace_id == wid, TopicFinding.source_id == sid)):
        edition, body = latest_edition(db, finding)
        runs[tuple(body.get("entry_ids", [finding.anchor_id]))].append(f"queue:{edition}")
    for manual in db.scalars(select(ManualFinding).where(
            ManualFinding.workspace_id == wid, ManualFinding.source_id == sid)):
        runs[tuple(manual.body.get("entry_ids", [manual.anchor_id]))].append("manual")
    attempts = set()
    receipts: dict[str, list[str]] = defaultdict(list)
    for anchor, slot, signature, data in db.execute(select(
            ResearchTurn.anchor_id, ResearchStep.slot, ResearchStep.fingerprint, ResearchStep.body
    ).outerjoin(ResearchStep).where(
            ResearchTurn.workspace_id == wid, ResearchTurn.source_id == sid,
            ResearchTurn.generation == target.generation, ResearchTurn.edition != -70,
            (ResearchStep.slot.is_(None) | (ResearchStep.slot == "benchmark-complete")))):
        attempts.add(anchor)
        if slot and data["epoch"] == snap.epoch:
            receipts[signature].append(data["policy"])
    rows = db.scalars(select(TopicMessage.body).where(
        TopicMessage.workspace_id == wid, TopicMessage.source_id == sid, TopicMessage.message_id <= state.through_id,
    ).order_by(TopicMessage.message_id).execution_options(yield_per=256))
    result = []
    for batch in entries(PrivateHistoryMessage.model_validate(m) for m in rows):
        if visible_items(batch, target, snap) != batch:
            continue
        ids = tuple(m.id for m in batch)
        signature = digest(batch)
        media = len(ids) > 1 and any(m.grouped_id or m.photo_id or m.document_id for m in batch)
        result.append(Entry(ids, tuple(sorted(runs[ids] + receipts[signature])), media,
                            ids[0] in attempts, signature))
    return result


def plan(archive: list[Entry], count: int = 2, *, include_album: bool = True) -> list[Entry]:
    """An unfinished attempt stays eligible. A distant album never advances the chronological frontier."""
    if count < 1:
        raise ValueError("Choose at least one entry")
    pending = [entry for entry in archive if not entry.runs]
    sample = pending[:count]
    if include_album and not any(entry.media_group for entry in sample):
        sample.extend([entry for entry in pending[count:] if entry.media_group][:1])
    return sample


def already_analyzed(db: Session, target: WatchTarget, snap: JournalSnapshot,
                     batch: list[PrivateHistoryMessage], policy: str) -> bool:
    """Only a full result may advance automatic mode. Historical comparison markers alone never do."""
    anchor = batch[0].id
    manual = db.get(ManualFinding, (target.workspace_id, target.source_id, anchor))
    if manual and manual.body.get("entry_ids", [anchor]) == [m.id for m in batch]:
        return True
    rows = db.scalars(select(ResearchStep.body).join(ResearchTurn).where(
        ResearchTurn.workspace_id == target.workspace_id, ResearchTurn.source_id == target.source_id,
        ResearchTurn.generation == target.generation, ResearchTurn.anchor_id == anchor,
        ResearchTurn.edition < 0, ResearchStep.slot == "benchmark-complete", ResearchStep.fingerprint == digest(batch)))
    return any(r.get("saved") and r["epoch"] == snap.epoch and r["policy"] == policy for r in rows)


def with_legacy(archive: list[Entry], path: Path, target: WatchTarget, snap: JournalSnapshot) -> list[Entry]:
    """Only carry exact, scoped external benchmark matches into planning, never into live decisions."""
    ledger = json.loads(path.read_text(encoding="utf-8"))
    if (ledger["source"] != str(target.source_id) or ledger["generation"] != str(target.generation)
            or ledger["epoch"] != snap.epoch):
        raise ValueError("Archive ledger is out of scope")
    prior = {(tuple(item["ids"]), item["digest"]) for item in ledger["sample"] if "legacy" in item["runs"]}
    return [replace(row, runs=("legacy",)) if not row.runs and (row.ids, row.digest) in prior else row
            for row in archive]
