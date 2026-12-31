"""Coalesced local history refresh triggered by ordinary memory use."""
import argparse
import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from second_brain.agent_memory import Memory
from second_brain.agent_sync import identity, snapshot
from second_brain.codex_projects import CodexDiscovery, catalog, codex_session

DDL = """CREATE TABLE IF NOT EXISTS auto_refresh(
    project TEXT PRIMARY KEY REFERENCES scope(id) ON DELETE CASCADE,
    claim TEXT NOT NULL, started INTEGER NOT NULL, status TEXT NOT NULL)"""


def claim(memory: Memory) -> str | None:
    if not memory.refresh_due():
        return None
    now = int(time.time())
    with memory.access(True) as conn:
        conn.execute(DDL)
        row = conn.execute("SELECT started,status FROM auto_refresh WHERE project=?",
                           (memory.project,)).fetchone()
        if row and now-row["started"] < (660 if row["status"] == "running" else 300):
            return None
        claim_id = uuid4().hex
        conn.execute("INSERT OR REPLACE INTO auto_refresh VALUES(?,?,?,'running')",
                     (memory.project, claim_id, now))
        return claim_id


def finish(memory: Memory, token: str, status: str) -> None:
    with memory.access(True) as conn:
        conn.execute("UPDATE auto_refresh SET status=?, started=? WHERE project=? AND claim=?",
                     (status, int(time.time()), memory.project, token))


def launch(memory: Memory, state: Path, executable: Path) -> None:
    claim_id = claim(memory)
    if claim_id is None:
        return
    # A detached Windows venv launcher can start another console interpreter.
    # Use the windowless entry point from the same environment for both stages.
    python = Path(sys.executable)
    if os.name == "nt" and python.name.lower() == "python.exe":
        windowless = python.with_name("pythonw.exe")
        if windowless.is_file():
            python = windowless
    args = [str(python), "-I", "-B", "-m", "second_brain.agent_refresh",
            "--db", str(memory.db), "--root", str(memory.root), "--state", str(state),
            "--codex", str(executable), "--grant", memory.grant, "--claim", claim_id]
    try:
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                         | getattr(subprocess, "DETACHED_PROCESS", 0))
    except OSError:
        finish(memory, claim_id, "failed")


async def refresh(memory: Memory, state: Path, executable: Path, token: str) -> None:
    status = "failed"
    try:
        config = CodexDiscovery(executable, memory.root.parent, {})
        async with codex_session(config, timeout=600) as rpc:
            if await identity(rpc) != memory.account:
                return
            projects = await catalog(rpc, config)
            chosen, = [p for p in projects if memory.root in p.roots]
            if chosen.id != memory.project or len(chosen.roots) != 1:
                return
            generation = memory.generation()
            began = int(time.time())
            children = not any(p.id != chosen.id and r.is_relative_to(memory.root)
                               for p in projects for r in p.roots)
            rows, _ = await snapshot(rpc, memory, state, include_project_children=children)
            if await identity(rpc) == memory.account:
                memory.replace_history(rows, generation, began=began)
                status = "complete"
    finally:
        finish(memory, token, status)


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("db", "root", "state", "codex"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--grant", required=True)
    parser.add_argument("--claim", required=True)
    args = parser.parse_args()
    memory = Memory(args.db, args.root)
    if memory.grant != args.grant:
        return
    with memory.access() as conn:
        if not conn.execute("SELECT 1 FROM auto_refresh WHERE project=? AND claim=? "
                            "AND status='running'", (memory.project, args.claim)).fetchone():
            return
    asyncio.run(refresh(memory, args.state, args.codex, args.claim))


if __name__ == "__main__":
    main()
