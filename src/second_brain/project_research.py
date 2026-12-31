"""Read narrowly scoped project evidence. Neither messages nor model output supply paths."""
import asyncio
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.analysis.redaction import redacted
from second_brain.codex_projects import CodexDiscovery, Request, catalog, codex_session
from second_brain.project_branches import evidence, snapshot
from second_brain.project_materials import ARTIFACTS, Observation, materials, read_text, visible
from second_brain.thread_consent import research_thread

SENSITIVE = re.compile(
    r"(?i)https?[:/]|www\.|@|[\\/]{2}|[a-z]:[\\/]|(?:^|\s)[~/\\]|(?:\d[ \-()]*){7}|"
    r"[a-z0-9+/=_-]{28,}|\.env\b|-----BEGIN|<[^>]+>|\b(?:sk-|gh[pousr]_|github_pat_)|"
    r"\b(?:пароль|токен|секрет|ключ доступа) (?:от|для) [^.!?]*\b(?:такой|следующий)\b|"
    r"^\s*(?:ключ доступа|api[_ -]?key|пароль|password|токен|token|secret)\s*$"
)


def safe_excerpt(line: str) -> bool:
    return (12 <= len(line) <= 500 and line.isprintable()
            and not SENSITIVE.search(line) and redacted(line) == line)


def stems(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"[a-zа-яё]{4,}", text.casefold())}


def ranked(rows: Iterable[Observation], query: str, limit: int) -> list[Observation]:
    words = stems(query)
    unique: dict[str, Observation] = {}
    for row in rows:
        unique.setdefault(row.text, row)
    scored = [(len(words & stems(row.text)), row) for row in unique.values()]
    return [row for score, row in sorted(scored, key=lambda s: -s[0]) if score][:limit]


def read_small(root: Path, name: str) -> list[str]:
    return read_text(root, root / name).splitlines()


def collect_files(root: Path, project: UUID | None, query: str) -> list[Observation]:
    override = "AGENTS.override.md"
    rules = override if any(line.strip() for line in read_small(root, override)) else "AGENTS.md"
    files = [(rules, "global" if project is None else "rule", 8)]
    if project is not None:
        files.extend([("README.md", "readme", 3), ("global/workflow.md", "template", 7)])
    facts = []
    for name, kind, limit in files:
        rows = []
        for number, raw in enumerate(read_small(root, name), 1):
            line = " ".join(raw.strip("- *|").split())
            # References to documentation are not credentials, but don't export URLs.
            line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
            line = re.sub(r"\b(AGENTS(?:\.override)?|SKILL|README|workflow)\.md\b", r"\1", line)
            if safe_excerpt(line):
                label = ("Codex · " if project is None else "") + f"{name}:{number}"
                rows.append(Observation(project, kind, label, line))
        if kind in ("global", "template") and len(rows) <= limit:
            facts.extend(rows)
        elif kind == "rule":
            facts.extend(ranked((r for r in rows if len(stems(r.text) & stems(query)) >= 2), query, limit))
        else:
            facts.extend(ranked(rows, query, limit))
    return facts


async def recent_requests(
    rpc: Request, root: Path, project: UUID, query: str, *, identifier: str,
) -> list[Observation]:
    page = await rpc("thread/list", {
        "limit": 4, "cwd": str(root), "currentAccountOnly": True, "archived": False,
    }, 100)
    facts = []
    for index, thread in enumerate(page["data"][:4]):
        if not isinstance(thread, dict):
            continue
        if thread.get("archived") or not (consent := research_thread(thread, root, identifier)):
            continue
        thread_id = consent.tid
        turns = await rpc("thread/turns/list", {
            "threadId": thread_id, "limit": 6, "sortDirection": "desc", "itemsView": "summary",
        }, 101 + index)
        if not consent.allowed():
            continue
        for turn in turns["data"][:6]:
            if not isinstance(turn, dict):
                continue
            stamp = turn.get("startedAt")
            if not isinstance(stamp, int) or not 0 < stamp < 10**10:
                continue
            day = datetime.fromtimestamp(stamp, UTC).date()
            for item in turn["items"]:
                if not isinstance(item, dict) or item.get("type") != "userMessage":
                    continue
                for part in item["content"]:
                    if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                        continue
                    text = part["text"].strip()
                    if SENSITIVE.search(text) or len(text) > 1600 or redacted(text) != text:
                        continue
                    for line in re.split(r"(?<=[.!?])\s+|\n", text):
                        if safe_excerpt(line):
                            facts.append(Observation(project, "request", f"Запрос в Codex · {day} · {thread_id[:8]}", line))
    return ranked((f for f in facts if len(stems(f.text) & stems(query)) >= 2), query, 3)


async def investigate(
    config: CodexDiscovery, links: dict[str, UUID], queries: dict[UUID, str], *, chats: bool,
) -> list[Observation]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve(strict=True)
    facts = collect_files(home, None, " ".join(queries.values()))
    async with codex_session(config, timeout=50) as rpc:
        projects = await catalog(rpc, config)
        for entry in projects:
            key = links.get(entry.id)
            if key not in queries or key is None or config.bindings.get(entry.id, key) != key:
                continue
            if len(entry.roots) != 1 or list(links.values()).count(key) != 1:
                continue
            root, = entry.roots
            if not visible(config.root, root):
                continue
            if sum(root in other.roots for other in projects) != 1:
                continue
            excluded = {folder for other in projects if other.id != entry.id for folder in other.roots
                        if folder.is_relative_to(root)}
            if any(folder in {root / "global", root} for folder in excluded):
                continue
            facts.extend(collect_files(root, key, queries[key]))
            if chats:
                facts.extend(await recent_requests(rpc, root, key, queries[key], identifier=entry.id))
            query = queries[key] + " " + " ".join(f.text for f in facts if f.project == key and f.kind == "request")
            facts.extend(await asyncio.to_thread(materials, root, key, query, excluded=excluded))
            state = await asyncio.to_thread(snapshot, root)
            facts.extend(await asyncio.to_thread(evidence, root, key, query, state=state, excluded=excluded))
    return facts


def checked_refs(project: UUID, refs: list[int], facts: list[Observation], *,
                 require_artifact: bool = False) -> list[Observation]:
    if len(refs) != len(set(refs)) or any(n < 1 or n > len(facts) for n in refs):
        raise AnalysisInvalid("Invalid observation reference")
    rows = [facts[n-1] for n in refs]
    if (not any(row.project == project and row.kind != "prior" for row in rows)
            or any(row.project not in (project, None) for row in rows)):
        raise AnalysisInvalid("Missing project evidence or wrong project")
    if require_artifact and not any(row.project == project and row.kind in ARTIFACTS for row in rows):
        raise AnalysisInvalid("Missing repository evidence")
    return rows
