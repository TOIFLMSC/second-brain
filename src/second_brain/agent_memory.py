"""Local, explicitly scoped agent memory. Never grants access by project name or by query."""
import hashlib
import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from second_brain.project_materials import shareable
from second_brain.project_research import safe_excerpt

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS scope(
 id TEXT PRIMARY KEY, root TEXT UNIQUE NOT NULL, account TEXT NOT NULL,
 generation INTEGER NOT NULL DEFAULT 0, synced INTEGER NOT NULL DEFAULT 0,
 scan_started INTEGER NOT NULL DEFAULT 0,
 grant_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memo(
 project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
 ref TEXT NOT NULL, rev INTEGER NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
 evidence TEXT NOT NULL, fingerprint TEXT NOT NULL, observed INTEGER NOT NULL,
 PRIMARY KEY(project,ref)
);
CREATE TABLE IF NOT EXISTS withdrawn(
 project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
 ref TEXT NOT NULL, PRIMARY KEY(project,ref)
);
"""
KEY = re.compile(r"[a-z][a-z0-9_-]{0,60}")
KINDS = {"practice", "decision", "rejected", "deferred", "architecture", "experiment"}
# History is a time-bounded snapshot. A short checkpoint is explicitly agent-authored.
MAX_AGE = {"episode": 86400, "handoff": 604800}
EXCLUDE = re.compile(r"(?i)(?:[\w.-]+@[\w.-]+|(?:https?|file)://|(?:^|\s)[A-Za-z]:[\\/]|"
                     r"(?:^|\s)(?:[~\\/]|\.{1,2}/)|\b(?:password|token|api_key|пароль)\s*[:=])")


def checked(value: str) -> str:
    if not (isinstance(value, str) and safe_excerpt(value) and shareable(value)
            and not EXCLUDE.search(value)):
        raise ValueError("Private, invalid or oversized excerpt")
    return value


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def terms(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[\w]+", text.casefold().replace("ё", "е"))
            if len(w) >= 3 and w not in {
                "как", "для", "или", "про", "что", "при", "без", "какой", "какие", "это",
                "когда", "где", "его", "она", "the", "and", "with", "for", "чтобы", "уже",
            }}


def canonical(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not path.is_absolute() or path != resolved or not resolved.is_dir() or resolved == resolved.parent:
        raise ValueError("Expected a canonical project directory")
    return resolved


def fingerprint(root: Path, locator: str) -> str:
    name, span = locator.rsplit("#", 1)
    rel = Path(name)
    if (rel.is_absolute() or rel.drive or ":" in name or any(s.startswith(".") for s in rel.parts)
            or rel.suffix not in {".py", ".md", ".ts", ".tsx", ".js", ".rs", ".go"}):
        raise ValueError("Invalid source")
    path = root / rel
    if path.resolve(strict=True) != path or not path.is_relative_to(root) or path.stat().st_size > 2_000_000:
        raise ValueError("Invalid source root or size")
    start, end = map(int, span.split("-"))
    lines = path.read_text(encoding="utf-8").splitlines()
    if not 1 <= start <= end <= len(lines):
        raise ValueError("Invalid source lines")
    return digest("\n".join(lines[start-1:end]))


@dataclass(frozen=True)
class Episode:
    thread: str
    turn: str
    question: str
    outcome: str
    observed: int

    @property
    def ref(self) -> str:
        return "turn-" + digest(f"{UUID(self.thread)}/{UUID(self.turn)}")[:24]


@contextmanager
def connection(db: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(open_connection(db, create=create)) as conn, conn:
        yield conn


def open_connection(db: Path, *, create: bool = False, shared: bool = False) -> sqlite3.Connection:
    uri = db.absolute().as_uri() + ("?mode=rwc" if create else "?mode=rw")
    conn = sqlite3.connect(uri, uri=True, timeout=5, check_same_thread=not shared)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        if create:
            conn.executescript(SCHEMA)
        return conn
    except BaseException:
        conn.close()
        raise


class ConnectionPool:
    """One idle connection per memory database. Never share a live transaction."""

    def __init__(self, db: Path):
        self.db = db
        self.lock = threading.Lock()
        self.idle: tuple[sqlite3.Connection, tuple[int, int, int], float] | None = None

    def identity(self) -> tuple[int, int, int]:
        stat = self.db.stat()
        return stat.st_dev, stat.st_ino, stat.st_birthtime_ns if hasattr(stat, "st_birthtime_ns") else 0

    def expire(self, *, close: bool = False) -> None:
        with self.lock:
            if self.idle and (close or time.monotonic() >= self.idle[2]):
                self.idle[0].close()
                self.idle = None

    @contextmanager
    def checkout(self) -> Iterator[sqlite3.Connection]:
        identity = self.identity()
        with self.lock:
            idle, self.idle = self.idle, None
        if idle and (idle[1] != identity or idle[2] <= time.monotonic()):
            idle[0].close()
            idle = None
        conn = idle[0] if idle else open_connection(self.db, shared=True)
        try:
            with conn:
                if self.identity() != identity:
                    raise ValueError("Changed database")
                yield conn
                if self.identity() != identity:
                    raise ValueError("Changed database")
        except BaseException:
            conn.close()
            raise
        with self.lock:
            if self.idle is None and identity[1]:
                self.idle = conn, identity, time.monotonic() + 30
            else:
                conn.close()


def bind(db: Path, project: str, root: Path, account: str) -> None:
    """Operator-only. Changing an identity requires an explicit purge first."""
    canonical(root)
    if not project or not account:
        raise ValueError("Missing binding")
    with connection(db, create=True) as c:
        c.execute("BEGIN IMMEDIATE")
        if "grant_id" not in {r["name"] for r in c.execute("PRAGMA table_info(scope)")}:
            c.execute("ALTER TABLE scope ADD COLUMN grant_id TEXT")
            c.execute("UPDATE scope SET grant_id=hex(randomblob(16))")
        for r in c.execute("SELECT * FROM scope"):
            other = Path(r["root"])
            if (project, root, account) == (r["id"], other, r["account"]):
                return
            if (project == r["id"] or root.is_relative_to(other) or other.is_relative_to(root)
                    or account != r["account"]):
                raise ValueError("Ambiguous binding")
        c.execute("INSERT INTO scope(id,root,account,grant_id) VALUES(?,?,?,?)",
                  (project, str(root), account, uuid4().hex))


class Memory:
    def __init__(self, db: Path, root: Path, *, pool: ConnectionPool | None = None):
        if pool is not None and pool.db != db:
            raise ValueError("Wrong database pool")
        self.pool = pool
        self.db, self.root = db, canonical(root)
        with connection(db) as c:
            row = c.execute("SELECT * FROM scope WHERE root=?", (str(root),)).fetchone()
            if not row:
                raise ValueError("Unregistered root")
            self.project, self.account, self.grant = row["id"], row["account"], row["grant_id"]

    @contextmanager
    def access(self, write: bool = False, *,
               before_commit: Callable[[], None] | None = None) -> Iterator[sqlite3.Connection]:
        canonical(self.root)
        with (self.pool.checkout() if self.pool else connection(self.db)) as c:
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not c.execute("SELECT 1 FROM scope WHERE id=? AND root=? AND account=? AND grant_id=?",
                             (self.project, str(self.root), self.account, self.grant)).fetchone():
                raise ValueError("Revoked scope")
            yield c
            if before_commit:
                before_commit()

    def purge(self) -> None:
        with self.access(True) as c:
            c.execute("DELETE FROM scope WHERE id=?", (self.project,))

    def revoke(self, ref: str) -> None:
        with self.access(True) as c:
            c.execute("INSERT OR IGNORE INTO withdrawn VALUES(?,?)", (self.project, ref))
            c.execute("DELETE FROM memo WHERE project=? AND ref=?", (self.project, ref))

    def _row(self, c: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM memo WHERE project=? AND ref=?",
                         (self.project, ref)).fetchone()

    def _put(self, c: sqlite3.Connection, ref: str, kind: str, body: str, evidence: str,
             stamp: str, base: int) -> int:
        if c.execute("SELECT 1 FROM withdrawn WHERE project=? AND ref=?",
                     (self.project, ref)).fetchone():
            raise ValueError("Revoked")
        old = self._row(c, ref)
        expired = old and kind == "handoff" and not self._valid(c, old, int(time.time()))
        if old is not None and expired and base == 0:
            base = old["rev"]
        if old and not expired and (kind, body, evidence, stamp) == tuple(old[k] for k in (
                "kind", "body", "evidence", "fingerprint")):
            return int(old["rev"])
        if (old["rev"] if old else 0) != base:
            raise ValueError("Revision conflict, reread before retrying")
        c.execute("INSERT OR REPLACE INTO memo VALUES(?,?,?,?,?,?,?,?)",
                  (self.project, ref, base+1, kind, body, evidence, stamp, int(time.time())))
        return base+1

    def curate(self, key: str, kind: str, body: str, source: str, base: int = 0) -> int:
        """Only local operators can promote or replace a decision."""
        if kind not in KINDS or not KEY.fullmatch(key):
            raise ValueError("Invalid note")
        with self.access(True) as c:
            return self._put(c, "note-"+key, kind, checked(body), source,
                             fingerprint(self.root, source), base)

    def generation(self) -> int:
        with self.access() as c:
            return int(c.execute("SELECT generation FROM scope WHERE id=?",
                                 (self.project,)).fetchone()[0])

    def refresh_due(self, seconds: int = 3600) -> bool:
        with self.access() as c:
            synced = c.execute("SELECT synced FROM scope WHERE id=?", (self.project,)).fetchone()[0]
            return not 0 <= time.time() - synced < seconds

    def replace_history(self, episodes: list[Episode], base: int, *, began: int | None = None,
                        before_commit: Callable[[], None] | None = None) -> None:
        """Commit only a complete, account-checked snapshot. Do not resurrect a withdrawal."""
        with self.access(True, before_commit=before_commit) as c:
            now = int(time.time())
            if "scan_started" not in {row["name"] for row in c.execute("PRAGMA table_info(scope)")}:
                c.execute("ALTER TABLE scope ADD COLUMN scan_started INTEGER NOT NULL DEFAULT 0")
            if not c.execute("UPDATE scope SET generation=generation+1,synced=?,scan_started=? "
                             "WHERE id=? AND generation=?",
                             (now, min(began, now) if began is not None else now,
                              self.project, base)).rowcount:
                raise ValueError("Stale sync")
            c.execute("DELETE FROM memo WHERE project=? AND kind='episode'", (self.project,))
            imported = ("imported" in {row["name"] for row in c.execute("PRAGMA table_info(auto_result)")})
            for e in episodes:
                body = checked(e.question) + " — " + checked(e.outcome)
                if c.execute("SELECT 1 FROM withdrawn WHERE project=? AND ref=?",
                             (self.project, e.ref)).fetchone():
                    continue
                c.execute("INSERT INTO memo VALUES(?,?,?,?,?,?,?,?)",
                          (self.project, e.ref, base+1, "episode", body,
                           f"{UUID(e.thread)}/{UUID(e.turn)}", "", e.observed))
                if imported:
                    c.execute("UPDATE auto_result SET imported=1 WHERE project=? AND session=? "
                              "AND turn=? AND agent='main'", (self.project, e.thread, e.turn))

    def _valid(self, c: sqlite3.Connection, r: sqlite3.Row, now: int) -> bool:
        if r["kind"] == "episode":
            synced = c.execute("SELECT synced FROM scope WHERE id=?", (self.project,)).fetchone()[0]
            return 0 <= now - synced <= MAX_AGE["episode"]
        if r["kind"] == "handoff":
            target = self._row(c, r["evidence"])
            return bool(target and target["kind"] in KINDS
                        and str(target["rev"]) == r["fingerprint"]
                        and 0 <= now-r["observed"] <= MAX_AGE["handoff"]
                        and self._valid(c, target, now))
        try:
            return fingerprint(self.root, r["evidence"]) == r["fingerprint"]
        except (ValueError, RuntimeError, OSError):
            return False

    def checkpoint(self, task: str, text: str, ref: str, revision: int, base: int,
                   thread: str, turn: str | None, *,
                   before_commit: Callable[[], None] | None = None) -> int:
        if not KEY.fullmatch(task) or not ref.startswith("note-"):
            raise ValueError("Invalid task or evidence")
        provenance = str(UUID(thread)) + (f"/{UUID(turn)}" if turn is not None else "")
        with self.access(True, before_commit=before_commit) as c:
            target = self._row(c, ref)
            if (not target or target["rev"] != revision
                    or not self._valid(c, target, int(time.time()))):
                raise ValueError("Unavailable evidence")
            return self._put(c, "task-"+task, "handoff", checked(text)+" | "+provenance,
                             ref, str(revision), base)

    @staticmethod
    def _view(r: sqlite3.Row) -> dict:
        record = {k: r[k] for k in ("ref", "rev", "kind", "body", "evidence", "observed")}
        if r["kind"] == "handoff":
            record["body"], record["origin"] = record["body"].rsplit(" | ", 1)
        return record

    def get(self, ref: str, revision: int) -> dict | None:
        with self.access() as c:
            row = self._row(c, ref)
            if row and row["rev"] == revision and self._valid(c, row, int(time.time())):
                return self._view(row)
        return None

    def search(self, query: str, *, mode: str = "current", limit: int = 4,
               budget: int = 2200, allowed: Callable[[dict], bool] | None = None) -> list[dict]:
        if (mode not in {"current", "history", "resume"} or not 1 <= limit <= 8
                or not 64 <= budget <= 6000 or not 1 <= len(query.strip()) <= 300):
            raise ValueError("Invalid search bounds")
        words = terms(query)
        now = int(time.time())
        with self.access() as c:
            condition = {"current": "kind NOT IN ('episode','handoff')",
                         "history": "kind='episode'", "resume": "kind='handoff'"}[mode]
            rows = c.execute(f"SELECT * FROM memo WHERE project=? AND {condition}",
                             (self.project,))
            hits = []
            for row in rows:
                overlap = words & terms(row["body"]+" "+row["ref"].replace("-", " "))
                exact = mode == "resume" and row["ref"] == "task-"+query
                if (exact or overlap) and self._valid(c, row, now):
                    hits.append((int(exact), len(overlap), row["observed"], row["ref"], row))
            result: list[dict] = []
            for *_, row in sorted(hits, reverse=True):
                candidate = self._view(row)
                if allowed and not allowed(candidate):
                    continue
                if len(json.dumps(result+[candidate], ensure_ascii=False)) <= budget:
                    result.append(candidate)
                if len(result) >= limit:
                    break
            return result
