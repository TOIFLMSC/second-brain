import asyncio
import json
import logging
import os
import subprocess
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.local_process import local_environment
from second_brain.db import CodexProjectLink, Owner, Project, ProjectSnapshot

logger = logging.getLogger(__name__)
POLL_SECONDS = 300
MAX_MANIFEST_BYTES = 256_000
CODEX_ENV = {
    "APPDATA", "CODEX_HOME", "HOME", "HOMEDRIVE", "HOMEPATH", "LANG", "LOCALAPPDATA",
    "PATH", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "WINDIR",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
}


@dataclass(frozen=True)
class CodexDiscovery:
    executable: Path
    root: Path
    bindings: Mapping[str, UUID]

    @classmethod
    def from_env(cls) -> "CodexDiscovery | None":
        exe = os.environ.get("SECOND_BRAIN_CODEX_EXECUTABLE")
        root = os.environ.get("SECOND_BRAIN_CODEX_PROJECT_ROOT")
        bindings_file = os.environ.get("SECOND_BRAIN_CODEX_BINDINGS_FILE")
        if exe is None and root is None and bindings_file is None:
            return None
        if not exe or not root or not Path(exe).is_absolute() or not Path(root).is_absolute():
            raise ValueError("Codex discovery requires an absolute executable and project root")
        executable = Path(exe).resolve(strict=True)
        project_root = Path(root).resolve(strict=True)
        if not executable.is_file() or not project_root.is_dir() or project_root == project_root.parent:
            raise ValueError("Invalid Codex executable or project root")
        bindings = json.loads(Path(bindings_file).read_text(encoding="utf-8")) if bindings_file else {}
        if not isinstance(bindings, dict) or any(
            not isinstance(value, str) for value in bindings.values()
        ):
            raise TypeError("Codex project bindings must be a JSON object with UUID strings")
        return cls(executable, project_root, {key: UUID(value) for key, value in bindings.items()})


@dataclass(frozen=True)
class CodexProject:
    id: str
    name: str
    description: str | None = None
    roots: tuple[Path, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class SyncResult:
    created: int = 0
    linked: int = 0
    deferred: int = 0


def project_description(folder: Path) -> str | None:
    for filename in ("pyproject.toml", "package.json"):
        try:
            path = folder / filename
            if path.is_symlink() or not path.is_file() or path.resolve(strict=True) != path:
                continue
            with path.open("rb") as file:
                body = file.read(MAX_MANIFEST_BYTES + 1)
            if len(body) > MAX_MANIFEST_BYTES:
                continue
            manifest = (
                tomllib.loads(body.decode("utf-8")).get("project")
                if filename == "pyproject.toml" else json.loads(body)
            )
        except (OSError, RuntimeError, ValueError):
            continue
        description = manifest.get("description") if isinstance(manifest, dict) else None
        if isinstance(description, str) and description.strip() and "\0" not in description:
            return " ".join(description.split())[:500]
    return None


def registered_projects(entries: list[Any], root: Path) -> list[CodexProject]:
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Invalid Codex project record")
        project_id, name, roots = entry.get("id"), entry.get("name"), entry.get("roots")
        if (
            not isinstance(project_id, str) or not 1 <= len(project_id) <= 128 or "\0" in project_id
            or not isinstance(name, str) or not name.strip() or "\0" in name
            or not isinstance(roots, list)
        ):
            raise ValueError("Invalid Codex project metadata")
        folders = []
        for item in roots:
            raw_path = item.get("path") if isinstance(item, dict) else None
            if not isinstance(raw_path, str):
                continue
            path = Path(raw_path)
            if not path.is_absolute() or path == root or not path.is_relative_to(root):
                continue
            relative = path.relative_to(root)
            if ".." in relative.parts:
                continue
            try:
                ancestors = (root / entry for entry in reversed((relative, *relative.parents[:-1])))
                if any(entry.is_symlink() or entry.is_junction() for entry in ancestors):
                    continue
                folder = path.resolve(strict=True)
                if folder != root and folder.is_relative_to(root) and folder.is_dir():
                    folders.append(folder)
            except (OSError, RuntimeError, ValueError):
                continue
        if folders:
            description = project_description(folders[0]) if len(folders) == 1 else None
            found.append(CodexProject(project_id, name.strip()[:160], description, tuple(folders)))
    return found


Request = Callable[[str, dict[str, Any], int], Awaitable[dict[str, Any]]]


class Connection:
    """Sequential JSON-RPC. Never interpret a server request as a response."""

    def __init__(self, stdin: asyncio.StreamWriter, stdout: asyncio.StreamReader):
        self.stdin, self.stdout = stdin, stdout
        self.events: list[dict[str, Any]] = []
        self.collect = False
        self.usage_events: dict[tuple[str, str], dict] = {}

    async def send(self, frame: dict[str, Any]) -> None:
        self.stdin.write((json.dumps({"jsonrpc": "2.0", **frame}) + "\n").encode())
        await self.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        line = await self.stdout.readline()
        if not line:
            raise OSError("Codex App Server closed the connection")
        reply = json.loads(line)
        if not isinstance(reply, dict):
            raise TypeError("Invalid Codex App Server reply")
        if self.collect and reply.get("method") == "thread/tokenUsage/updated":
            params = reply.get("params")
            if isinstance(params, dict) and isinstance(params.get("threadId"), str) and isinstance(params.get("turnId"), str):
                self.usage_events[(params["threadId"], params["turnId"])] = params
        return reply

    async def reject(self, frame: dict[str, Any]) -> None:
        await self.send({"id": frame["id"], "error": {"code": -32601, "message": "Unsupported request"}})

    async def __call__(self, method: str, params: dict[str, Any], request_id: int) -> dict[str, Any]:
        await self.send({"id": request_id, "method": method, "params": params})
        while True:
            reply = await self.receive()
            if "method" in reply:
                if "id" in reply:
                    await self.reject(reply)
                elif self.collect and reply["method"] in {"item/completed", "turn/completed"}:
                    if len(self.events) >= 64:
                        raise ValueError("Too many pending Codex events")
                    self.events.append(reply)
                continue
            if reply.get("id") != request_id:
                continue
            result = reply.get("result")
            if isinstance(result, dict):
                return result
            raise ValueError(f"Codex App Server did not accept {method}")


@asynccontextmanager
async def codex_session(config: CodexDiscovery, timeout: int = 15) -> AsyncIterator[Connection]:
    process = await asyncio.create_subprocess_exec(
        config.executable, "app-server",
        cwd=config.executable.parent,
        env=local_environment(*CODEX_ENV),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=1_048_576,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout

    request = Connection(stdin, stdout)
    try:
        async with asyncio.timeout(timeout):
            await request("initialize", {
                "clientInfo": {"name": "second-brain", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            }, 1)
            stdin.write(b'{"jsonrpc":"2.0","method":"initialized","params":{}}\n')
            yield request
    finally:
        stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=1)


async def catalog(request: Request, config: CodexDiscovery) -> list[CodexProject]:
    cursor = None
    entries: list[Any] = []
    for page in range(40):
        params: dict[str, Any] = {"limit": 50}
        if cursor is not None:
            params["cursor"] = cursor
        result = await request("project/list", params, page + 2)
        records, cursor = result.get("data"), result.get("nextCursor")
        if not isinstance(records, list) or not (cursor is None or isinstance(cursor, str)):
            raise ValueError("Invalid Codex project page")
        entries.extend(records)
        if cursor is None:
            return await asyncio.to_thread(registered_projects, entries, config.root)
    raise ValueError("Codex project pagination did not complete")


async def read_codex_projects(config: CodexDiscovery) -> list[CodexProject]:
    async with codex_session(config) as request:
        return await catalog(request, config)


def activate(db: Session, project: Project) -> None:
    project.archived_at = None
    if project.confirmed_revision is None:
        db.add(ProjectSnapshot(workspace_id=project.workspace_id, project_id=project.id, revision=1,
                               name=project.name, question=project.question, goal=project.goal,
                               constraints=project.constraints, confirmed_at=datetime.now(UTC)))
        project.confirmed_revision = 1
        project.draft_dirty = False


def sync_projects(
    db: Session, projects: list[CodexProject], bindings: Mapping[str, UUID], *, activate_new: bool = False
) -> SyncResult:
    with db.begin():
        workspace_id = db.scalar(select(Owner.workspace_id))
        if workspace_id is None:
            return SyncResult()

        return apply_projects(db, workspace_id, projects, bindings, activate_new=activate_new)


def apply_projects(db: Session, workspace_id: UUID, projects: list[CodexProject],
                   bindings: Mapping[str, UUID], *, activate_new: bool, selected: bool = False) -> SyncResult:
    # Protect the passport and its external identity as a single transaction.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key), 1)"), {"key": str(workspace_id)})
    passports = {
        p.id: p for p in db.scalars(select(Project).where(Project.workspace_id == workspace_id))
    }
    links = {
        link.codex_id: link.project_id for link in db.scalars(
            select(CodexProjectLink).where(CodexProjectLink.workspace_id == workspace_id)
        )
    }
    existing_names = {p.name.casefold() for p in passports.values()}
    created = linked = deferred = 0
    for project in projects:
        target = bindings.get(project.id)
        if project.id in links:
            if target is not None and target != links[project.id]:
                raise ValueError("Codex project is already linked to a different passport")
            if selected:
                existing = db.get_one(Project, (workspace_id, links[project.id]),
                                      with_for_update=True, populate_existing=True)
                activate(db, existing)
            continue
        if target is not None:
            if target not in passports:
                raise ValueError("Codex binding references an unknown passport")
            if selected:
                activate(db, db.get_one(Project, (workspace_id, target), with_for_update=True, populate_existing=True))
            linked += 1
        elif not selected and project.name.casefold() in existing_names:
            deferred += 1
            continue
        else:
            target = uuid4()
            new = Project(
                workspace_id=workspace_id, id=target, name=project.name,
                question="Какую задачу проекта сейчас важнее всего решить?",
                goal=project.description, constraints=[],
            )
            db.add(new)
            db.flush()
            if activate_new:
                activate(db, new)
            existing_names.add(project.name.casefold())
            created += 1
        db.add(CodexProjectLink(
            workspace_id=workspace_id, codex_id=project.id, project_id=target,
        ))
        links[project.id] = target
    return SyncResult(created, linked, deferred)


async def watch_projects(
    config: CodexDiscovery, factory: sessionmaker[Session], stop: asyncio.Event, *, activate_new: bool = True
) -> None:
    def update(projects: list[CodexProject]) -> SyncResult:
        with factory() as db:
            return sync_projects(db, projects, config.bindings, activate_new=activate_new)

    while not stop.is_set():
        try:
            projects = await read_codex_projects(config)
            result = await asyncio.to_thread(update, projects)
            logger.info("Codex projects: %s fetched, %s created, %s linked, %s need a binding",
                        len(projects), result.created, result.linked, result.deferred)
        except (OSError, TimeoutError, ValueError, TypeError, SQLAlchemyError, NotImplementedError) as error:
            logger.warning("Codex project discovery paused until its next pass (%s)", type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except TimeoutError:
            continue
