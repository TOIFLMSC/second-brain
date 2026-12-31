"""Explicitly refresh selected local projects through Codex. Never read raw rollouts."""
import re
import sqlite3
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from uuid import UUID

from second_brain.agent_memory import Episode, Memory, bind, checked, digest
from second_brain.analysis.redaction import QUALIFIED
from second_brain.codex_context import fragments, outcome_fragments
from second_brain.codex_projects import CodexDiscovery, Request, catalog, codex_session
from second_brain.codex_turns import MARKER

MULTILINE_CREDENTIAL_PATTERN = re.compile(
    r"^[ \t]*(?:[-+*][ \t]+)?(?:\*\*|__|`)?(?:" + QUALIFIED
    + r")(?:\*\*|__|`)?[ \t]*[:=]?[ \t]*\r?\n\s*\S+",
    re.IGNORECASE | re.MULTILINE)


async def pages(rpc: Request, method: str, options: dict) -> AsyncIterator[dict]:
    seen: set[str] = set()
    params = dict(options)
    while True:
        result = await rpc(method, params, 300+len(seen))
        if not isinstance(result["data"], list):
            raise TypeError("Missing page")
        for record in result["data"]:
            yield record
        cursor = result.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 2000:
            raise ValueError("Incomplete Codex pagination")
        seen.add(cursor)
        params = {**options, "cursor": cursor}


def request_fragments(item: dict) -> list[str]:
    if item.get("type") != "userMessage":
        return []
    parts = [p["text"] for p in item.get("content", []) if isinstance(p, dict)
             and p.get("type") == "text" and isinstance(p.get("text"), str)]
    raw = "\n".join(parts)
    if MULTILINE_CREDENTIAL_PATTERN.search(raw):
        return []
    if ("# Files mentioned by the user:" not in raw
            and "This block is automatically supplied ambient UI state" not in raw
            and "<in-app-browser-context" not in raw):
        return fragments(item)
    # Never index attachment metadata or ambient UI as a user's request.
    sections = re.split(r"(?m)^## My request[^\r\n]*:\s*\r?\n", raw, maxsplit=1)
    if len(sections) != 2 or not fragments(item):
        return []
    return fragments({"type": "userMessage", "content": [{"type": "text", "text": sections[1]}]})


def episode(thread: str, turn: dict) -> Episode | None:
    if turn.get("status") != "completed" or turn.get("error"):
        return None
    items = turn.get("items") or []
    questions = [line for item in items for line in request_fragments(item)]
    answers = [line for item in items
               if not MULTILINE_CREDENTIAL_PATTERN.search(str(item.get("text", "")))
               for line in outcome_fragments(item)]
    if not questions or not answers:
        return None
    try:
        return Episode(str(UUID(thread)), str(UUID(turn["id"])), checked(questions[0]),
                       checked(answers[0]), int(turn.get("completedAt") or turn.get("startedAt") or 0))
    except (ValueError, TypeError, KeyError):
        return None


def in_root(cwd: Path, root: Path, *, child: bool = False) -> bool:
    """Compare filesystem identity, including Windows extended-length path spelling."""
    try:
        if cwd.samefile(root):
            return True
        return child and any(parent.samefile(root) for parent in cwd.resolve(strict=True).parents)
    except OSError:
        return False


def permitted(state: Path, thread: str, root: Path, project: str,
              *, allow_child: bool = False) -> bool:
    return thread_permission(state, thread, root, project, allow_child=allow_child) is True


def thread_permission(state: Path, thread: str, root: Path, project: str,
                      *, allow_child: bool = False) -> bool | None:
    """None means the host has not persisted this thread's metadata yet."""
    """The RPC list does not expose memory_mode. Resolve only the selected ID, read-only."""
    with closing(sqlite3.connect(state.as_uri()+"?mode=ro", uri=True)) as db:
        row = db.execute("SELECT cwd, project_id, memory_mode FROM threads WHERE id=?",
                         (thread,)).fetchone()
    if not row:
        return None
    if row[2] != "enabled" or row[1] not in (None, project):
        return False
    return in_root(Path(row[0]), root, child=allow_child and row[1] == project)


def eligible(t: dict, memory: Memory, archived: bool, *, allow_child: bool = False) -> bool:
    cwd = Path(t["cwd"])
    return (t.get("projectId") in (None, memory.project)
            and (not archived or t.get("projectId") == memory.project)
            and in_root(cwd, memory.root,
                        child=allow_child and t.get("projectId") == memory.project)
            and t.get("source") in ("vscode", "cli", "appServer")
            and not t.get("ephemeral") and t.get("threadSource") != MARKER
            and t.get("originator") != "second-brain" and not str(t.get("name")).startswith("SB · "))


async def writer_thread(rpc: Request, memory: Memory, tid: str, *, allow_exec: bool = False,
                        cwd: Path | None = None) -> bool:
    params = {"limit": 100, "cwd": str(cwd or memory.root), "archived": False, "currentAccountOnly": True}
    if allow_exec:
        params["sourceKinds"] = ["cli", "vscode", "exec", "appServer"]
    async for t in pages(rpc, "thread/list", params):
        if t["id"] == tid:
            if allow_exec and t.get("source") == "exec":
                # Project-configured CLI hooks can participate when the thread opted in.
                t = dict(t, source="cli")
            return eligible(t, memory, False, allow_child=cwd is not None)
    return False


async def snapshot(rpc: Request, memory: Memory, state: Path,
                   *, include_project_children: bool = False) -> tuple[list[Episode], dict]:
    counts: Counter[str] = Counter()
    found: dict[str, Episode] = {}
    seen: set[str] = set()
    scopes = [{"cwd": str(memory.root)}]
    if include_project_children:
        scopes.append({"projectId": memory.project})
    for archived in (False, True):
        for scope in scopes:
            params: dict = {"limit": 100, **scope, "archived": archived,
                      "currentAccountOnly": True, "sortKey": "updated_at", "sortDirection": "desc"}
            if include_project_children:
                params["sourceKinds"] = ["cli", "vscode", "exec", "appServer"]
            async for t in pages(rpc, "thread/list", params):
                if include_project_children and t["id"] in seen:
                    continue
                if include_project_children and t.get("source") == "exec":
                    t = dict(t, source="cli")
                if not eligible(t, memory, archived, allow_child=include_project_children):
                    counts["excluded"] += 1
                    continue
                tid = str(UUID(t["id"]))
                if tid in seen:
                    continue
                seen.add(tid)
                if not permitted(state, tid, memory.root, memory.project,
                                 allow_child=include_project_children):
                    counts["denied"] += 1
                    continue
                counts["archive" if archived else "regular"] += 1
                turns = {"threadId": tid, "limit": 8, "sortDirection": "desc",
                         "itemsView": "summary", "deferImages": True}
                before = len(found)
                async for turn in pages(rpc, "thread/turns/list", turns):
                    counts["turns"] += 1
                    item = episode(tid, turn)
                    if item:
                        found[item.ref] = item
                counts["with_pairs"] += int(len(found) > before)
    allowed = {tid for tid in seen if permitted(state, tid, memory.root, memory.project,
                                                allow_child=include_project_children)}
    items = [e for e in found.values() if e.thread in allowed]
    return items, dict(counts, pairs=len(items))


async def identity(rpc: Request) -> str:
    account = (await rpc("account/read", {"refreshToken": False}, 97))["account"]
    identifier = account.get("id") or account.get("email")
    if account.get("type") != "chatgpt" or not identifier:
        raise ValueError("Missing account identity")
    return digest(identifier)


async def sync(config: CodexDiscovery, roots: list[Path], db: Path, state: Path,
               *, enroll: bool = False) -> list[dict]:
    if not roots or len(set(roots)) != len(roots):
        raise ValueError("Choose distinct registered projects")
    reports = []
    async with codex_session(config, timeout=600) as rpc:
        account = await identity(rpc)
        projects = await catalog(rpc, config)
        for root in roots:
            p, = [p for p in projects if root in p.roots]
            if len(p.roots) != 1:
                raise ValueError("Ambiguous project")
            if enroll:
                bind(db, p.id, root, account)
            m = Memory(db, root)
            if m.project != p.id or m.account != account:
                raise ValueError("Changed binding")
            generation = m.generation()
            began = int(time.time())
            items, stats = await snapshot(rpc, m, state)
            if await identity(rpc) != account:
                raise ValueError("Account changed")
            m.replace_history(items, generation, began=began)
            reports.append({"root": root.name, **stats})
    return reports
