"""Numeric-only local telemetry for authorized project memories and native Codex turns."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from second_brain.agent_memory import Memory, connection
from second_brain.agent_sync import eligible, identity, in_root, pages
from second_brain.codex_projects import CodexDiscovery, catalog, codex_session

DDL = (
    """CREATE TABLE IF NOT EXISTS metric_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), started_ms INTEGER NOT NULL,
        backfill_ms INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS metric_hook(
        project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
        id TEXT NOT NULL PRIMARY KEY, session TEXT NOT NULL, turn TEXT,
        audience TEXT NOT NULL, event TEXT NOT NULL, mode TEXT NOT NULL,
        occurred_ms INTEGER NOT NULL, hook_ms INTEGER NOT NULL,
        context_chars INTEGER NOT NULL, refs_json TEXT NOT NULL,
        stored INTEGER, transient INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS metric_turn(
        project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
        session TEXT NOT NULL, turn TEXT NOT NULL, root_session TEXT NOT NULL,
        root_turn TEXT NOT NULL, model TEXT, effort TEXT, status TEXT NOT NULL,
        started_ms INTEGER, ended_ms INTEGER NOT NULL, duration_ms INTEGER,
        first_token_ms INTEGER, input_tokens INTEGER, cached_tokens INTEGER,
        output_tokens INTEGER, total_tokens INTEGER, reasoning_tokens INTEGER,
        cache_write_tokens INTEGER, tools INTEGER NOT NULL,
        PRIMARY KEY(project, session, turn))""",
    """CREATE TABLE IF NOT EXISTS metric_cursor(
        project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
        session TEXT NOT NULL, root_session TEXT NOT NULL, file_id TEXT NOT NULL,
        offset INTEGER NOT NULL, boundary TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
        parser_json TEXT NOT NULL, truncated INTEGER NOT NULL, skipped INTEGER NOT NULL,
        PRIMARY KEY(project,session))""",
    """CREATE TABLE IF NOT EXISTS metric_excluded(
        session TEXT PRIMARY KEY, reason TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS metric_collection(
        project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
        sampled_ms INTEGER NOT NULL, eligible INTEGER NOT NULL, processed INTEGER NOT NULL,
        missing INTEGER NOT NULL, truncated INTEGER NOT NULL, skipped INTEGER NOT NULL,
        PRIMARY KEY(project))""",
    """CREATE TABLE IF NOT EXISTS metric_member(
        project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
        session TEXT NOT NULL, root_session TEXT NOT NULL, created_ms INTEGER,
        updated_ms INTEGER, available INTEGER NOT NULL, truncated INTEGER NOT NULL,
        active_root TEXT, PRIMARY KEY(project,session))""",
    "CREATE INDEX IF NOT EXISTS metric_turn_period ON metric_turn(project,ended_ms)",
    "CREATE INDEX IF NOT EXISTS metric_hook_period ON metric_hook(project,occurred_ms)",
)
TAIL = 16 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024
FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_output_tokens",
    "cache_write_input_tokens",
)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def ensure(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='metric_member'").fetchone():
        for ddl in DDL:
            conn.execute(ddl)
    stamp = now_ms()
    conn.execute(
        "INSERT OR IGNORE INTO metric_settings VALUES(1,?,?)", (stamp, stamp - 7 * 86400_000)
    )


def initialize(db: Path) -> int:
    with connection(db) as conn:
        ensure(conn)
        return int(conn.execute("SELECT started_ms FROM metric_settings").fetchone()[0])


def exclude(db: Path, sessions: list[str], reason: str) -> None:
    with connection(db) as conn:
        ensure(conn)
        for sid in sessions:
            conn.execute(
                "INSERT OR IGNORE INTO metric_excluded VALUES(?,?)", (str(UUID(sid)), reason)
            )


def record_hook(
    memory: Memory,
    data: dict,
    mode: str,
    result: dict,
    refs: list[str],
    elapsed_ms: int,
    transient: bool,
) -> None:
    """Record an actual accepted hook invocation without saving prompts or response text."""
    event = data["hook_event_name"]
    sid = str(UUID(data["session_id"]))
    turn = str(UUID(data["turn_id"])) if data.get("turn_id") else None
    audience = str(UUID(data["agent_id"])) if data.get("agent_id") else "main"
    context = result.get("hookSpecificOutput", {}).get("additionalContext", "")
    # Store fingerprints and categories only. Never store context text.
    sources = [
        {
            "id": hashlib.sha256(
                (ref if ref.startswith("shared-") else memory.project + "/" + ref).encode()
            ).hexdigest(),
            "kind": ref.split("-", 1)[0],
        }
        for ref in set(refs)
    ]
    with memory.access(True) as conn:
        ensure(conn)
        stored = None
        if event in ("Stop", "SubagentStop"):
            stored = int(
                bool(
                    conn.execute(
                        "SELECT 1 FROM auto_result WHERE project=? "
                        "AND session=? AND turn=? AND agent=?",
                        (memory.project, sid, turn, audience),
                    ).fetchone()
                )
            )
        conn.execute(
            "INSERT INTO metric_hook VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                memory.project,
                uuid4().hex,
                sid,
                turn,
                audience,
                event,
                mode,
                now_ms(),
                max(0, elapsed_ms),
                len(context),
                json.dumps(sources, sort_keys=True),
                stored,
                int(transient),
            ),
        )


def timestamp(value: Any) -> int | None:
    if type(value) in (int, float) and value > 0:
        return int(value * 1000 if value < 10_000_000_000 else value)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return int(stamp.timestamp() * 1000) if stamp.tzinfo else None
        except (ValueError, OverflowError):
            return None
    return None


def integer(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def token_values(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    vals = {key: integer(raw.get(key)) for key in FIELDS}
    input_count = vals["input_tokens"]
    cached_count = vals["cached_input_tokens"]
    output_count = vals["output_tokens"]
    if (
        input_count is None
        or cached_count is None
        or output_count is None
        or vals["total_tokens"] is None
    ):
        return None
    if cached_count > input_count:
        return None
    reasoning_count = vals["reasoning_output_tokens"]
    if reasoning_count is not None and reasoning_count > output_count:
        return None
    return vals


def delta(before: dict | None, after: dict | None) -> list[int | None]:
    if before is None or after is None:
        return [None] * len(FIELDS)
    vals = [
        after[k] - before[k] if after[k] is not None and before[k] is not None else None
        for k in FIELDS
    ]
    if any(v is not None and v < 0 for v in vals):
        return [None] * len(FIELDS)
    if vals[0] is None or vals[1] is None or vals[1] > vals[0]:
        return [None] * len(FIELDS)
    return vals


def new_parser(full: bool) -> dict:
    return {
        "last": dict.fromkeys(FIELDS, 0) if full else None,
        "active": None,
        "meta": {},
        "fresh_fork": False,
        "full": full,
    }


def parse_line(parser: dict, row: dict, session: str, root_session: str) -> dict | None:
    """One native event. Parser state holds only IDs, counts and bounded tool identifiers."""
    kind = row.get("type")
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return None
    typ = payload.get("type")
    active = parser["active"]
    if kind == "session_meta" and payload.get("forked_from_id"):
        parser["last"] = None
        if parser.get("full") and payload.get("id") == session and session != root_session:
            parser["fresh_fork"] = True
        return None
    if kind == "turn_context":
        turn = payload.get("turn_id")
        if isinstance(turn, str):
            meta = {
                "model": str(payload.get("model") or "")[:80],
                "effort": str(payload.get("effort") or "")[:32],
            }
            if active and active["turn"] == turn:
                active.update(meta)
            else:
                parser["meta"] = {turn: meta}
        return None
    if kind == "response_item" and typ in ("function_call", "custom_tool_call", "local_shell_call"):
        if active:
            call = payload.get("call_id") or payload.get("id")
            if isinstance(call, str) and len(active["tools"]) < 10000:
                digest = hashlib.sha256(call.encode()).hexdigest()[:24]
                if digest not in active["tools"]:
                    active["tools"].append(digest)
        return None
    if kind != "event_msg":
        return None
    if typ in ("task_started", "turn_started"):
        turn = payload.get("turn_id")
        if not isinstance(turn, str) or (active and active["turn"] == turn):
            return None
        if active:
            parser["last"] = None
        root_turn = payload.get("root_turn_id") or turn
        meta = parser["meta"].pop(turn, {})
        parser["active"] = {
            "turn": turn,
            "root_turn": root_turn,
            "before": parser["last"],
            "last": None,
            "regression": False,
            "tools": [],
            "start": timestamp(payload.get("started_at")) or timestamp(row.get("timestamp")),
            "model": meta.get("model"),
            "effort": meta.get("effort"),
        }
        return None
    if typ == "token_count":
        info = payload.get("info") or {}
        val = token_values(info.get("total_token_usage"))
        if val:
            previous = parser["last"]
            if active:
                # A fresh spawned agent can replay an aborted parent turn before
                # its own first request. The native total matching the last
                # request proves the child's counters started at zero.
                if (
                    parser.get("fresh_fork")
                    and active["turn"] != active["root_turn"]
                    and active["last"] is None
                ):
                    last_usage = token_values(info.get("last_token_usage"))
                    if last_usage and all(last_usage[k] == val[k] for k in FIELDS[:4]):
                        active["before"] = previous = dict.fromkeys(FIELDS, 0)
                    parser["fresh_fork"] = False
                if previous is not None and any(
                    val[k] is not None and previous[k] is not None and val[k] < previous[k]
                    for k in FIELDS[:4]
                ):
                    active["regression"] = True
                active["last"] = val
            parser["last"] = val
        return None
    if typ not in ("task_complete", "turn_completed", "turn_aborted", "task_aborted"):
        return None
    if not active or payload.get("turn_id") != active["turn"]:
        return None
    parser["active"] = None
    if active["last"] is None:
        # The following cumulative snapshot would otherwise charge an unknown
        # portion of the finished turn to its successor.
        parser["last"] = None
    ended = timestamp(payload.get("completed_at")) or timestamp(row.get("timestamp"))
    if ended is None:
        return None
    values: list[int | None]
    if active["regression"]:
        values = [None] * len(FIELDS)
    else:
        values = delta(active["before"], active["last"])
    # Never label an estimate from an incomplete turn as measured usage.
    return {
        "session": session,
        "turn": active["turn"],
        "root_session": root_session,
        "root_turn": payload.get("root_turn_id") or active["root_turn"],
        "model": active["model"],
        "effort": active["effort"],
        "status": "completed" if typ in ("task_complete", "turn_completed") else "aborted",
        "started_ms": active["start"],
        "ended_ms": ended,
        "duration_ms": integer(payload.get("duration_ms")),
        "first_token_ms": integer(payload.get("time_to_first_token_ms")),
        "input_tokens": values[0],
        "cached_tokens": values[1],
        "output_tokens": values[2],
        "total_tokens": values[3],
        "reasoning_tokens": values[4],
        "cache_write_tokens": values[5],
        "tools": len(active["tools"]),
    }


def file_boundary(stream: Any, offset: int) -> str:
    position = stream.tell()
    stream.seek(max(0, offset - 128))
    result = hashlib.sha256(stream.read(min(128, offset))).hexdigest()
    stream.seek(position)
    return result


def ingest(
    memory: Memory, session: str, root_session: str, path: Path, cutoff: int
) -> tuple[int, int, int]:
    """Read only complete appended lines. Persist cursor and rows in a single transaction."""
    stat = path.stat()
    file_id = f"{stat.st_dev}:{stat.st_ino}:{hashlib.sha256(str(path).encode()).hexdigest()}"
    with memory.access() as conn:
        old = conn.execute(
            "SELECT * FROM metric_cursor WHERE project=? AND session=?", (memory.project, session)
        ).fetchone()
    turns = []
    with path.open("rb") as stream:
        # Archiving moves a rollout to a different path without changing its
        # native file identity. A nonzero inode plus the verified boundary
        # lets the existing cursor follow that move safely.
        same_file = old and (
            old["file_id"] == file_id
            or (stat.st_ino != 0 and old["file_id"].split(":", 2)[:2] == file_id.split(":", 2)[:2])
        )
        reset = (
            not old
            or not same_file
            or old["offset"] > stat.st_size
            or old["root_session"] != root_session
        )
        if old and not reset:
            reset = file_boundary(stream, old["offset"]) != old["boundary"]
        if reset:
            start = max(0, stat.st_size - TAIL)
            stream.seek(start)
            if start:
                stream.readline(MAX_LINE)
                while stream.tell() < stat.st_size:
                    previous = stream.tell()
                    stream.seek(previous - 1)
                    if stream.read(1) == b"\n":
                        break
                    stream.readline(MAX_LINE)
            parser = new_parser(not start and old is None)
            truncated = int(start > 0 or old is not None)
            skipped = 0
        else:
            if old["offset"] == stat.st_size and old["mtime_ns"] == stat.st_mtime_ns:
                return 0, old["truncated"], old["skipped"]
            stream.seek(old["offset"])
            parser = json.loads(old["parser_json"])
            truncated = old["truncated"]
            skipped = old["skipped"]
        offset = stream.tell()
        while offset < stat.st_size:
            begin = stream.tell()
            raw = stream.readline(min(MAX_LINE + 1, stat.st_size - begin))
            if not raw:
                break
            if not raw.endswith(b"\n") and len(raw) > MAX_LINE:
                while stream.tell() < stat.st_size and not raw.endswith(b"\n"):
                    raw = stream.readline(min(MAX_LINE + 1, stat.st_size - stream.tell()))
                    if not raw:
                        break
                if not raw.endswith(b"\n"):
                    stream.seek(begin)
                    break
                skipped += 1
                offset = stream.tell()
                continue
            if not raw.endswith(b"\n"):
                stream.seek(begin)
                break
            offset = stream.tell()
            try:
                item = json.loads(raw)
                if not isinstance(item, dict):
                    continue
                turn = parse_line(parser, item, session, root_session)
                if turn and turn["ended_ms"] >= cutoff:
                    turns.append(turn)
            except (ValueError, TypeError, AttributeError, OverflowError):
                skipped += 1
        boundary = file_boundary(stream, offset)
    with memory.access(True) as conn:
        ensure(conn)
        current = conn.execute(
            "SELECT offset,boundary,file_id,root_session,mtime_ns FROM metric_cursor "
            "WHERE project=? AND session=?",
            (memory.project, session),
        ).fetchone()
        expected = (
            tuple(old[k] for k in ("offset", "boundary", "file_id", "root_session", "mtime_ns"))
            if old
            else None
        )
        if (tuple(current) if current else None) != expected:
            return 0, truncated, skipped
        # A changed or truncated rollout can be reparsed, but preserve already
        # recorded earlier completed turns when tailing a large replacement.
        if old and old["root_session"] != root_session:
            conn.execute(
                "DELETE FROM metric_turn WHERE project=? AND session=?", (memory.project, session)
            )
        for row in turns:
            fields = ["project", *row]
            marks = ",".join("?" for _ in fields)
            conn.execute(
                f"INSERT OR REPLACE INTO metric_turn({','.join(fields)}) VALUES({marks})",
                (memory.project, *row.values()),
            )
        conn.execute(
            "INSERT OR REPLACE INTO metric_cursor VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                memory.project,
                session,
                root_session,
                file_id,
                offset,
                boundary,
                stat.st_mtime_ns,
                json.dumps(parser),
                truncated,
                skipped,
            ),
        )
    return len(turns), truncated, skipped


async def collect(
    db: Path, state: Path, executable: Path, verified_owners: set[str] | None = None
) -> list[dict]:
    """Verify current account/project using the same app-server as agent memory."""
    initialize(db)
    with connection(db) as conn:
        scopes = list(conn.execute("SELECT id,root,account FROM scope"))
        cutoff = conn.execute("SELECT backfill_ms FROM metric_settings").fetchone()[0]
        excluded = {r[0] for r in conn.execute("SELECT session FROM metric_excluded")}
    with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        metadata = {
            r["id"]: dict(r)
            for r in conn.execute(
                "SELECT id,cwd,project_id,source,creator_account_id,created_at,updated_at,"
                "rollout_path,memory_mode FROM threads"
            )
        }
        edges = list(
            conn.execute("SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges")
        )
    if not scopes:
        return []
    config = CodexDiscovery(executable, Path(scopes[0]["root"]).parent, {})
    allowed: dict[str, tuple[Memory, set[str], bool]] = {}
    async with codex_session(config, timeout=180) as rpc:
        account = await identity(rpc)
        if any(scope["account"] != account for scope in scopes):
            raise PermissionError("Current account differs from enrollment")
        projects = await catalog(rpc, config)
        for scope in scopes:
            root = Path(scope["root"])
            matches = [p for p in projects if root in p.roots]
            if len(matches) != 1 or matches[0].id != scope["id"] or len(matches[0].roots) != 1:
                raise PermissionError("Changed project registration")
            memory = Memory(db, root)
            if memory.account != account or memory.account != scope["account"]:
                raise PermissionError("Changed binding")
            children = not any(
                p.id != memory.project and r.is_relative_to(root) for p in projects for r in p.roots
            )
            ids: set[str] = set()
            filters = [{"cwd": str(root)}]
            if children:
                filters.append({"projectId": memory.project})
            for archived in (False, True):
                for filt in filters:
                    options = {
                        "limit": 100,
                        **filt,
                        "archived": archived,
                        "currentAccountOnly": True,
                        "sourceKinds": ["cli", "vscode", "exec", "appServer"],
                    }
                    async for t in pages(rpc, "thread/list", options):
                        sid = t.get("id")
                        if not isinstance(sid, str) or sid in excluded or sid not in metadata:
                            continue
                        if t.get("source") == "exec":
                            t = dict(t, source="cli")
                        row = metadata[sid]
                        if (
                            eligible(t, memory, archived, allow_child=children)
                            and row["memory_mode"] == "enabled"
                            and row["project_id"] in (None, memory.project)
                            and in_root(
                                Path(row["cwd"]),
                                root,
                                child=children and row["project_id"] == memory.project,
                            )
                        ):
                            ids.add(sid)
            allowed[memory.project] = (memory, ids, children)
        if await identity(rpc) != account:
            raise PermissionError("Account changed during collection")
    if verified_owners is not None:
        # Only root IDs already admitted by the account-filtered app-server.
        for _, parents, _ in allowed.values():
            for sid in parents:
                owner = metadata[sid]["creator_account_id"]
                if owner:
                    verified_owners.add(owner)
        if len(verified_owners) != 1:
            raise PermissionError("Unverified native report owner")
    # Each child has its own counters, but belongs to its verified root thread.
    output = []
    for memory, parents, children in allowed.values():
        mapping = {sid: sid for sid in parents}
        unverified: dict[str, str] = {}
        changed = True
        while changed:
            changed = False
            for parent, child in edges:
                if parent not in mapping or child in mapping or child in excluded:
                    continue
                if child not in metadata:
                    unverified[child] = mapping[parent]
                    continue
                p, c = metadata[parent], metadata[child]
                if (
                    p["creator_account_id"]
                    and p["creator_account_id"] == c["creator_account_id"]
                    and c["project_id"] in (None, memory.project)
                    and c["memory_mode"] == "enabled"
                    and in_root(
                        Path(c["cwd"]),
                        memory.root,
                        child=children and c["project_id"] == memory.project,
                    )
                ):
                    mapping[child] = mapping[parent]
                    changed = True
                else:
                    unverified[child] = mapping[parent]
        processed = truncated = skipped = 0
        missing = len(unverified)
        members = []
        for child, parent in unverified.items():
            item = metadata.get(child, {})
            members.append(
                (
                    memory.project,
                    child,
                    parent,
                    timestamp(item.get("created_at")),
                    timestamp(item.get("updated_at")),
                    0,
                    0,
                    None,
                )
            )
        # The authorized native session directories are fixed, not arbitrary paths from rollout text.
        directories = (state.parent / "sessions", state.parent / "archived_sessions")
        for sid, parent in mapping.items():
            item = metadata[sid]
            if item["updated_at"] and item["updated_at"] * 1000 < cutoff:
                continue
            available = False
            partial = 0
            active_root = None
            try:
                path = Path(item["rollout_path"]).resolve(strict=True)
                if path.suffix != ".jsonl" or not any(
                    in_root(path.parent, r, child=True) for r in directories if r.exists()
                ):
                    raise ValueError("Unrecognized native rollout")
                count, partial, noise = ingest(memory, sid, parent, path, cutoff)
                processed += count
                truncated += partial
                skipped += noise
                with memory.access() as conn:
                    cur = conn.execute(
                        "SELECT parser_json,offset FROM metric_cursor WHERE project=? AND session=?",
                        (memory.project, sid),
                    ).fetchone()
                    own_turn = (
                        conn.execute(
                            "SELECT 1 FROM metric_turn WHERE project=? AND session=? "
                            "AND turn<>root_turn LIMIT 1",
                            (memory.project, sid),
                        ).fetchone()
                        if parent != sid
                        else None
                    )
                if cur:
                    active = json.loads(cur["parser_json"]).get("active")
                    active_root = active.get("root_turn") if active else None
                    available = cur["offset"] == path.stat().st_size and (
                        parent == sid or own_turn is not None or active is not None
                    )
                if not available:
                    missing += 1
            except (OSError, ValueError, TypeError, sqlite3.Error):
                missing += 1
            members.append(
                (
                    memory.project,
                    sid,
                    parent,
                    timestamp(item.get("created_at")),
                    timestamp(item.get("updated_at")),
                    int(available),
                    partial,
                    active_root,
                )
            )
        report = {
            "project": memory.root.name,
            "eligible": len(mapping),
            "processed": processed,
            "missing": missing,
            "truncated": truncated,
            "skipped": skipped,
        }
        with memory.access(True) as conn:
            # Respect removed or disabled threads on later collections. A new
            # hook whose metadata is not yet persisted is left untouched.
            known = set(mapping)
            for table in ("metric_turn", "metric_cursor", "metric_member"):
                for row in conn.execute(
                    f"SELECT DISTINCT session FROM {table} WHERE project=?", (memory.project,)
                ).fetchall():
                    if row["session"] not in known:
                        conn.execute(
                            f"DELETE FROM {table} WHERE project=? AND session=?",
                            (memory.project, row["session"]),
                        )
            for row in conn.execute(
                "SELECT DISTINCT session FROM metric_hook WHERE project=?", (memory.project,)
            ).fetchall():
                if row["session"] in metadata and row["session"] not in parents:
                    conn.execute(
                        "DELETE FROM metric_hook WHERE project=? AND session=?",
                        (memory.project, row["session"]),
                    )
            conn.executemany(
                "INSERT OR REPLACE INTO metric_member VALUES(?,?,?,?,?,?,?,?)", members
            )
            conn.execute(
                "INSERT OR REPLACE INTO metric_collection VALUES(?,?,?,?,?,?,?)",
                (memory.project, now_ms(), len(mapping), processed, missing, truncated, skipped),
            )
        output.append(report)
    if len(output) != len(scopes):
        raise PermissionError("Some enrolled projects could not be verified")
    return output
