"""Explicitly published, source-checked engineering practices for enrolled projects."""
import time
from pathlib import Path

from second_brain.agent_memory import KINDS, Memory, checked, digest

DDL = """CREATE TABLE IF NOT EXISTS portable_practice(
    project TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE,
    ref TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(project,ref))"""


def publish(memory: Memory, ref: str, revision: int, body: str) -> None:
    """An operator reviews portability independently of the original project fact."""
    body = checked(body)
    with memory.access(True) as conn:
        source = memory._row(conn, ref)
        if (not source or source["kind"] not in KINDS or source["rev"] != revision
                or not memory._valid(conn, source, int(time.time()))):
            raise ValueError("Current checked note required")
        conn.execute(DDL)
        conn.execute("INSERT OR REPLACE INTO portable_practice VALUES(?,?,?,?)",
                     (memory.project, ref, revision, body))


def practices(memory: Memory, allowed: dict[str, Path]) -> list[dict]:
    """Return approved summaries only, never a neighboring project's raw history."""
    with memory.access() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='portable_practice'").fetchone():
            return []
        records = list(conn.execute(
            """SELECT p.project,p.ref,p.revision,p.body,s.root,s.account FROM portable_practice p
               JOIN scope s ON p.project=s.id WHERE p.project!=?""", (memory.project,)))
    result = []
    for row in records:
        root = Path(row["root"])
        if allowed.get(row["project"]) != root or row["account"] != memory.account:
            continue
        try:
            source = Memory(memory.db, root)
            if source.project != row["project"] or source.account != memory.account:
                continue
            note = source.get(row["ref"], row["revision"])
        except (ValueError, OSError):
            continue
        if note:
            ref = "shared-"+digest(row["project"]+"/"+row["ref"])[:20]
            result.append({"ref": ref, "revision": digest(row["body"]+str(row["revision"])),
                           "body": row["body"]+" | Origin: "+root.name+" / "+note["evidence"]})
    return result
