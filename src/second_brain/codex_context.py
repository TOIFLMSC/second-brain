"""Build a balanced catalogue for routing and a separate evidence search per project."""
import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import UUID

from second_brain.analysis.redaction import PRIVATE_TEXT, redacted
from second_brain.codex_projects import CodexDiscovery, Request, catalog, codex_session
from second_brain.project_branches import (
    GitSnapshot,
    evidence,
    relevant_branches,
    scoped_worktrees,
    snapshot,
)
from second_brain.project_materials import Observation, materials, shareable, visible
from second_brain.project_research import ranked, safe_excerpt
from second_brain.thread_consent import research_thread
from second_brain.work_memory import (
    Probe,
    deliverables,
    moving_turn,
    outcome_rows,
    sample,
    start_probe,
    turn_label,
    work_rows,
)


@dataclass(frozen=True)
class Workspace:
    identifier: str
    root: Path
    exclude: frozenset[Path]
    history: tuple[Observation, ...]
    git: GitSnapshot = field(default_factory=GitSnapshot)


def fragments(item: dict) -> list[str]:
    if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer"):
        texts = [item.get("text")]
    elif item.get("type") == "userMessage":
        texts = [part.get("text") for part in item.get("content", [])
                 if isinstance(part, dict) and part.get("type") == "text"]
    else:
        return []
    body = "\n".join(t for t in texts if isinstance(t, str))
    if (len(body) > 8000 or not shareable(body) or PRIVATE_TEXT.search(body)
            or PRIVATE_TEXT.search(body.replace("\n", ""))):
        return []
    return [line.strip() for line in re.split(r"\n|(?<=[.!?])\s+", redacted(body))
            if "~" not in line and safe_excerpt(line.strip())][:3]


def outcome_fragments(item: dict) -> list[str]:
    """Keep bounded beginning, middle and ending of an actual completed final response."""
    body = item.get("text", "")
    if (item.get("type") != "agentMessage" or item.get("phase") != "final_answer"
            or not isinstance(body, str) or len(body) > 24000 or not shareable(body)
            or PRIVATE_TEXT.search(body) or PRIVATE_TEXT.search(body.replace("\n", ""))):
        return []
    # Strip the link destination before excerpting; do not export local paths or URLs.
    body = re.sub(r"\[[^\]\r\n]{1,240}\]\([^\r\n)]*\)", "", body)
    lines = [line.strip() for line in re.split(r"\n|(?<=[.!?])\s+", redacted(body))
             if "~" not in line and safe_excerpt(line.strip())]
    if len(lines) <= 20:
        return lines
    middle = lines[7:-7]
    sample = [middle[i * len(middle) // 6] for i in range(6)]
    return list(dict.fromkeys([*lines[:7], *sample, *lines[-7:]]))


async def probe_rows(rpc: Request, probe: Probe) -> list[Observation]:
    facts = []
    for item in await moving_turn(rpc, probe):
        request = item.get("type") == "userMessage"
        label = "Подтверждена активность" if request else "Промежуточный отчёт"
        for line in fragments(dict(item, phase=None)):
            facts.append(Observation(probe.project, "active" if request else "progress",
                                     f"{label} · {turn_label(probe.consent.tid, probe.turn)}", line, probe.turn.get("startedAt")))
    return facts


async def history(rpc: Request, root: Path, project: UUID, identifier: str,
                  excluded: frozenset[Path] = frozenset(),
                  probes: list[Probe] | None = None,
                  worktrees: tuple[Path, ...] = ()) -> tuple[Observation, ...]:
    roots = {root, *worktrees}
    cwd = [str(p) for p in (root, *worktrees)] if worktrees else str(root)
    pages: list[tuple[dict, bool]] = []
    for archived in (False, True):
        page = await rpc("thread/list", {
            "limit": 40 if not archived else 20, "cwd": cwd, "currentAccountOnly": True, "archived": archived,
            "sortKey": "updated_at", "sortDirection": "desc",
        }, 101)
        pages.extend((thread, archived) for thread in page["data"])
    rows: list[Observation] = []
    count = {False: 0, True: 0}
    seen = set()
    for thread, archived in pages:
        if not isinstance(thread, dict) or not isinstance(thread.get("cwd"), str):
            continue
        location = Path(thread["cwd"])
        if (count[archived] >= (4 if archived else 10)
                or not archived and thread.get("archived")
                or archived and thread.get("archived") is False
                or location not in roots):
            continue
        require_binding = archived or location != root
        consent = research_thread(thread, location, identifier, require_binding=require_binding)
        if consent is None or consent.tid in seen:
            continue
        tid = consent.tid
        seen.add(tid)
        result = await rpc("thread/turns/list", {
            "threadId": tid, "limit": 24, "sortDirection": "desc", "itemsView": "summary",
            "deferImages": True,
        }, 102 + sum(count.values()))
        if not consent.allowed():
            continue
        thread_rows: list[Observation] = []
        inspected = 0
        for position, turn in enumerate(result["data"]):
            if not archived and position == 0 and (probe := await start_probe(rpc, thread, turn, project, consent)):
                if probes is None:
                    thread_rows.extend(await probe_rows(rpc, probe))
                else:
                    probes.append(probe)
            updated = thread.get("updatedAt", turn.get("startedAt"))
            active = (not archived and position == 0 and turn.get("status") == "inProgress"
                      and turn.get("completedAt") is None and not turn.get("error")
                      and (updated is None or isinstance(updated, int) and 0 <= time.time() - updated < 300)
                      and not any(i.get("phase") == "final_answer" for i in turn.get("items", [])))
            if not active and turn.get("status") not in (None, "completed"):
                continue
            outputs = [fact for item in turn.get("items", []) if not active and location == root
                       for fact in deliverables(root, excluded, tid, project, turn, item)]
            thread_rows.extend(outputs)
            items = list(turn.get("items", []))
            if (active or outputs) and inspected < 3:
                _, comments = await sample(rpc, consent, turn)
                items.extend(comments)
                inspected += 1
            for item in items:
                comment = item.get("type") == "agentMessage" and item.get("phase") == "commentary"
                if comment and not (outputs or active):
                    continue
                if comment:
                    item = dict(item, phase=None)
                request = item.get("type") == "userMessage"
                kind = "progress" if comment else "active" if active and request else "request" if request else "agent"
                label = ("Промежуточный отчёт" if comment else "Текущая задача" if active
                         else "Архивный запрос" if archived and request
                         else "Завершённый запрос" if request and turn.get("status") == "completed"
                         else "Запрос" if request else "Ответ агента")
                completed = outcome_fragments(item) if turn.get("status") == "completed" and not comment else []
                if completed:
                    for line in completed:
                        thread_rows.append(Observation(project, "outcome", f"Итог завершённого хода · {turn_label(tid, turn)}",
                                                line, turn.get("startedAt")))
                else:
                    for line in fragments(item):
                        thread_rows.append(Observation(project, kind, f"{label} · {turn_label(tid, turn)}", line, turn.get("startedAt")))
        if consent.allowed():
            rows.extend(thread_rows)
        count[archived] += 1
    return tuple(rows)


async def portfolio(config: CodexDiscovery, links: dict[str, UUID],
                    eligible: set[UUID]) -> dict[UUID, Workspace]:
    result = {}
    probes: list[Probe] = []
    async with codex_session(config, timeout=100) as rpc:
        projects = await catalog(rpc, config)
        for entry in projects:
            key = links.get(entry.id)
            if (key is None or key not in eligible or config.bindings.get(entry.id, key) != key
                    or list(links.values()).count(key) != 1 or len(entry.roots) != 1):
                continue
            root, = entry.roots
            if not visible(config.root, root) or sum(root in p.roots for p in projects) != 1:
                continue
            exclude = frozenset(r for p in projects if p.id != entry.id for r in p.roots
                                if r.is_relative_to(root))
            if root / "global" in exclude:
                continue
            state = await asyncio.to_thread(snapshot, root)
            other_roots = {r for p in projects if p.id != entry.id for r in p.roots}
            trees = await asyncio.to_thread(scoped_worktrees, root, state, config.root, other_roots)
            result[key] = Workspace(entry.id, root, exclude,
                                    await history(rpc, root, key, entry.id, exclude, probes, trees), state)
        for probe in probes:
            space = result[probe.project]
            live = tuple(await probe_rows(rpc, probe))
            result[probe.project] = replace(space, history=live + space.history)
    return result


def overview(space: Workspace, query: str, *, include_outcomes: bool = True) -> list[dict[str, str]]:
    """Keep fresh topics even when they have no words in common with the source."""
    outcomes = outcome_rows(space.history, query, 8)
    general = tuple(r for r in space.history if r.kind != "outcome" and r not in outcomes)
    recent = [next((r for r in general if r.kind == kind), None) for kind in ("request", "agent")]
    matches = ranked(general, query, 4)
    signals = [{"role": r.kind, "text": f"{r.label} — {r.text[:320]}"}
               for r in work_rows(space.history, query, 6)]
    if include_outcomes:
        signals.extend({"role": r.kind, "text": f"{r.label} — {r.text[:500]}"} for r in outcomes)
    if space.git.available:
        signals.extend({"role": "git_branch", "text": f"{'Основная ветка (локальный снимок)' if b.integration else 'Отслеживаемая ветка' if b.tracking else 'Локальная ветка'} {b.name} @ {b.commit}"}
                       for b in relevant_branches(space.git, query) if b.commit != space.git.head)
        if len(space.git.branches) > 12:
            signals.append({"role": "git_coverage", "text": f"Всего локальных веток: {len(space.git.branches)}; показаны наиболее актуальные."})
    return signals + [{"role": r.kind, "text": r.text[:320]}
                      for r in dict.fromkeys([*recent, *matches]) if r]


def search_project(space: Workspace, project: UUID, index: int, context: list[Observation],
                   query: str) -> list[dict[str, Any]]:
    if space.root.resolve(strict=True) != space.root or not visible(space.root.parent, space.root):
        raise ValueError("Project root changed")
    rows = outcome_rows(space.history, query, 10) + ranked(space.history, query, 4) + materials(
        space.root, project, query, excluded=set(space.exclude), budget=12000,
    )
    rows.extend(evidence(space.root, project, query, state=space.git,
                         excluded=set(space.exclude), budget=10000))
    results = []
    for fact in dict.fromkeys(rows):
        if fact.project != project:
            raise ValueError("Cross-project result")
        if fact not in context:
            context.append(fact)
        results.append({"ref": context.index(fact) + 1, "kind": fact.kind, "label": fact.label,
                        "text": fact.text, "project": index})
    return results
