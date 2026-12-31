"""Read only thread identity and memory consent from the local Codex state."""
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from second_brain.codex_turns import MARKER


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
                      *, allow_child: bool = False, require_binding: bool = False) -> bool | None:
    """Resolve only the selected ID. None means metadata has not been persisted yet."""
    with closing(sqlite3.connect(state.as_uri()+"?mode=ro", uri=True)) as db:
        row = db.execute("SELECT cwd, project_id, memory_mode FROM threads WHERE id=?",
                         (thread,)).fetchone()
    if not row:
        return None
    if row[2] != "enabled" or row[1] not in (None, project) or (require_binding and row[1] != project):
        return False
    return isinstance(row[0], str) and in_root(Path(row[0]), root, child=allow_child and row[1] == project)


@dataclass(frozen=True)
class ResearchConsent:
    tid: str
    location: Path
    identifier: str
    require_binding: bool

    def allowed(self) -> bool:
        try:
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            return thread_permission(
                home / "state_5.sqlite", self.tid, self.location, self.identifier,
                require_binding=self.require_binding,
            ) is True
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            # Missing, unreadable or incompatible metadata cannot authorize a turn read.
            return False


def research_thread(
    thread: dict, root: Path, identifier: str, *, require_binding: bool = False,
) -> ResearchConsent | None:
    """An exact root may have legacy unbound threads. Archives and worktrees require a binding."""
    if (thread.get("ephemeral") or thread.get("source") not in ("cli", "vscode", "appServer")
            or thread.get("projectId") not in (None, identifier)
            or (require_binding and thread.get("projectId") != identifier)
            or thread.get("threadSource") == MARKER or thread.get("originator") == "second-brain"
            or str(thread.get("name", "")).startswith("SB · ")
            or not isinstance(thread.get("id"), str) or not isinstance(thread.get("cwd"), str)
            or Path(thread["cwd"]) != root):
        return None
    try:
        tid = str(UUID(thread["id"]))
    except ValueError:
        return None
    consent = ResearchConsent(tid, root, identifier, require_binding)
    return consent if consent.allowed() else None
