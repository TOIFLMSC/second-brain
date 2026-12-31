"""Read bounded, project-scoped work signals. Never follow arbitrary links or export file bodies."""
import asyncio
import hashlib
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from second_brain.analysis.redaction import PRIVATE_TEXT
from second_brain.codex_projects import Request
from second_brain.project_materials import DENY, SKIP, STORE, Observation, shareable, visible
from second_brain.project_research import ranked, safe_excerpt
from second_brain.thread_consent import ResearchConsent

LINK = re.compile(r"\[([^\]\r\n]{1,100})\]\(<?([^<>\r\n)]{1,750})>?\)")
WORK_KINDS = {"deliverable", "active", "progress"}
PROBE_SECONDS = 10


def turn_label(tid: str, turn: dict) -> str:
    # Distinguish adjacent turns even if their timestamps are missing or identical.
    identity = turn.get("id") or repr(turn.get("items", ()))
    turn_key = hashlib.sha256(f"{tid}/{identity}".encode()).hexdigest()[:16]
    return f"{tid[:8]} · {stamp(turn)} · {turn_key}"


def stamp(turn: dict) -> str:
    value = turn.get("startedAt")
    if isinstance(value, (int, float)) and 0 < value < 4102444800:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M UTC")
    return "время неизвестно"


def linked_output(root: Path, excluded: frozenset[Path], tid: str, raw: str) -> Path | None:
    # Only files in this checkout or the exact Codex thread's visualization directory.
    path = Path(raw)
    if not path.is_absolute() or path.suffix.lower() not in {".html", ".md", ".pdf", ".png", ".svg"}:
        return None
    visual = Path.home() / ".codex" / "visualizations"
    if path.is_relative_to(root):
        base = root
    elif path.is_relative_to(visual):
        parts = path.relative_to(visual).parts
        if (len(parts) < 5 or parts[3] != tid
                or not re.fullmatch(r"\d{4}/\d\d/\d\d", "/".join(parts[:3]))):
            return None
        base = visual
    else:
        return None
    relative = path.relative_to(base)
    if (any(p.startswith(".") or ":" in p or p.lower() in SKIP or DENY.search(p) or STORE.search(p)
            for p in relative.parts) or any(path.is_relative_to(p) for p in excluded)):
        return None
    try:
        if base.resolve(strict=True) != base or not visible(base, path):
            return None
        if (path.is_file() and path.resolve(strict=True) == path and path.stat().st_size
                and path.stat().st_nlink == 1):
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def deliverables(root: Path, excluded: frozenset[Path], tid: str, project: UUID,
                 turn: dict, item: dict) -> list[Observation]:
    if item.get("type") != "agentMessage" or item.get("phase") not in (None, "final_answer"):
        return []
    body = item.get("text", "")
    if not isinstance(body, str) or len(body) > 16000 or not shareable(body) or PRIVATE_TEXT.search(body):
        return []
    output = []
    for name, raw in LINK.findall(body)[:8]:
        label = " ".join(name.split())
        if not safe_excerpt("Результат работы " + label) or not shareable(label):
            continue
        path = linked_output(root, excluded, tid, raw)
        if path:
            output.append(Observation(
                project, "deliverable", f"Материал · {turn_label(tid, turn)}",
                f"Подтверждён файл {path.suffix[1:].upper()} «{label}» из итогового ответа. "
                "Наличие файла не подтверждает внедрение.",
            ))
    return output


async def sample(rpc: Request, consent: ResearchConsent, turn: dict) -> tuple[int, list[dict]]:
    """Only commentary from the specified turn. Discard calls, commands and their output."""
    if not turn.get("id") or not consent.allowed():
        return 0, []
    try:
        page = await rpc("thread/items/list", {
            "threadId": consent.tid, "turnId": turn["id"], "limit": 18, "deferImages": True,
            "deferOutput": {"commandExecution": True, "mcpToolCall": True},
            "sortDirection": "asc" if turn.get("status") == "completed" else "desc",
        }, 151)
    except ValueError as error:
        if "did not accept thread/items/list" not in str(error):
            raise
        return 0, []
    if not consent.allowed():
        return 0, []
    rows = [r for r in page["data"] if r.get("turnId") == turn["id"]]
    stamp_ms = max((r["completedAtMs"] for r in rows if isinstance(r.get("completedAtMs"), int)
                    and r["item"].get("type") in {"commandExecution", "mcpToolCall", "agentMessage",
                                                  "dynamicToolCall", "subAgentActivity"}), default=0)
    return stamp_ms, [r["item"] for r in rows if r["item"].get("type") == "agentMessage"
                      and r["item"].get("phase") == "commentary"]


@dataclass(frozen=True)
class Probe:
    project: UUID
    consent: ResearchConsent
    turn: dict
    before: int
    ready_at: float


async def start_probe(
    rpc: Request, thread: dict, turn: dict, project: UUID, consent: ResearchConsent,
) -> Probe | None:
    """Another Desktop process can present its live turn as interrupted to this reader."""
    updated = thread.get("updatedAt")
    if (turn.get("status") != "interrupted" or not turn.get("id") or turn.get("error")
            or turn.get("completedAt") is not None or not isinstance(updated, int)
            or not 0 <= time.time() - updated < 90):
        return None
    before, _ = await sample(rpc, consent, turn)
    if not before or not 0 <= time.time() - before / 1000 < 90:
        return None
    return Probe(project, consent, turn, before, time.monotonic() + PROBE_SECONDS)


async def moving_turn(rpc: Request, probe: Probe) -> list[dict]:
    """Share the waiting window across the portfolio. Return only the still-moving request."""
    await asyncio.sleep(max(0.0, probe.ready_at - time.monotonic()))
    consent, turn = probe.consent, probe.turn
    after, comments = await sample(rpc, consent, turn)
    if not probe.before < after <= time.time() * 1000 or time.time() - after / 1000 > 90:
        return []
    if not consent.allowed():
        return []
    latest = await rpc("thread/turns/list", {
        "threadId": consent.tid, "limit": 1, "sortDirection": "desc", "itemsView": "summary",
        "deferImages": True,
    }, 152)
    if not consent.allowed():
        return []
    current: dict = next(iter(latest["data"]), {})
    if (current.get("id") != turn["id"] or current.get("error") or current.get("completedAt") is not None
            or current.get("status") not in ("interrupted", "inProgress")
            or any(i.get("phase") == "final_answer" for i in current.get("items", []))):
        return []
    return [i for i in current.get("items", []) if i.get("type") == "userMessage"] + comments


def work_rows(history: tuple[Observation, ...], query: str, limit: int) -> list[Observation]:
    """When a result or a current task matches, include sibling observations from the same turn."""
    signals = [r for r in history if r.kind in WORK_KINDS]
    matches = ranked(signals, query, limit)
    by_turn = dict.fromkeys(r.label.partition(" · ")[2] for r in [*matches, *signals])
    # An unrelated, older release can dominate keyword ranking. Reserve a slot for live work.
    rows = list(dict.fromkeys(r for r in signals if r.kind == "active"))[:min(2, limit // 2)]
    for key in by_turn:
        related = [r for r in signals if r.label.partition(" · ")[2] == key]
        best = next((r for r in matches if r in related), None)
        if best:
            related = [best, *related]
        rows.extend(r for r in list(dict.fromkeys(related))[:4] if r not in rows)
        if len(rows) >= limit:
            break
    return rows[:limit]


def outcome_rows(history: tuple[Observation, ...], query: str, limit: int) -> list[Observation]:
    """Relevant completed-turn reports paired with their exact original request."""
    reports = [row for row in history if row.kind == "outcome"]
    requests = [row for row in history if row.kind == "request"]
    matched = ranked([*reports, *requests], query, limit * 2)
    keys = dict.fromkeys(row.label.partition(" · ")[2] for row in matched)
    rows: list[Observation] = []
    for key in keys:
        siblings = [row for row in reports if key and row.label.partition(" · ")[2] == key]
        if not siblings:
            continue
        paired = [r for r in requests if r.label.partition(" · ")[2] == key][:1]
        picks = list(dict.fromkeys([*ranked(siblings, query, 3), *siblings[:1], *siblings[-1:]]))[:4]
        for row in [*paired, *picks]:
            if row not in rows:
                rows.append(row)
            if len(rows) == limit:
                return rows
    return rows
