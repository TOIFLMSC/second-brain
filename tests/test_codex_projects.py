import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from test_access import bind, client_for

from second_brain import codex_projects
from second_brain.codex_projects import (
    CodexDiscovery,
    CodexProject,
    read_codex_projects,
    registered_projects,
    sync_projects,
)
from second_brain.db import CodexProjectLink


@pytest.fixture
def codex_workspace(database_url):
    engine = create_engine(database_url, hide_parameters=True)
    try:
        with client_for(database_url) as client:
            yield client, bind(client), engine
    finally:
        engine.dispose()


def test_codex_import_keeps_confirmed_passport(codex_workspace):
    client, headers, engine = codex_workspace
    passport = {
        "name": "Workspace planner",
        "question": "Which planning step is worth automating?",
        "goal": "Finish a manual pilot.",
        "constraints": ["Keep the existing workflow for this pilot."],
    }
    response = client.post("/projects", json=passport, headers=headers)
    assert response.status_code == 201
    project_id = UUID(response.json()["id"])
    assert client.post(f"/projects/{project_id}/confirm", headers=headers).status_code == 201
    before = client.get("/projects").json()
    codex_id = str(uuid4())
    with Session(engine) as db:
        first = sync_projects(
            db, [CodexProject(codex_id, "Planner", "First description.")], {codex_id: project_id}
        )
    with Session(engine) as db:
        repeat = sync_projects(
            db, [CodexProject(codex_id, "Renamed planner", "Changed description.")], {}
        )
        link = db.scalars(select(CodexProjectLink)).one()
        assert (link.codex_id, link.project_id) == (codex_id, project_id)
    assert (first.created, first.linked) == (0, 1)
    assert (repeat.created, repeat.linked) == (0, 0)
    assert client.get("/projects").json() == before

    updated = passport | {"goal": "Finish the second pilot."}
    assert client.put(f"/projects/{project_id}", json=updated, headers=headers).status_code == 200
    assert client.post(f"/projects/{project_id}/archive", headers=headers).status_code == 200
    archived = client.get("/projects").json()
    with Session(engine) as db:
        assert sync_projects(db, [CodexProject(codex_id, "Current title")], {}).created == 0
    assert client.get("/projects").json() == archived


def test_codex_import_keeps_draft_when_project_disappears(codex_workspace):
    client, _, engine = codex_workspace
    candidate = CodexProject(str(uuid4()), "Recipe cards", "Catalog trial recipes.")
    with Session(engine) as db:
        first = sync_projects(db, [candidate], {})
    assert first.created == 1
    [draft] = client.get("/projects").json()
    assert draft["name"] == candidate.name
    assert draft["goal"] == candidate.description
    assert draft["confirmed_revision"] is None
    assert draft["archived_at"] is None

    with Session(engine) as db:
        repeat = sync_projects(db, [], {})
    assert (repeat.created, repeat.linked) == (0, 0)
    assert client.get("/projects").json() == [draft]


def test_codex_import_rolls_back_invalid_binding(codex_workspace):
    client, _, engine = codex_workspace
    new_project = CodexProject(str(uuid4()), "Recipe cards")
    invalid = CodexProject(str(uuid4()), "Prototype planner")
    with Session(engine) as db, pytest.raises(ValueError):
        sync_projects(db, [new_project, invalid], {invalid.id: uuid4()})

    assert client.get("/projects").json() == []
    with Session(engine) as db:
        assert db.scalars(select(CodexProjectLink)).all() == []


def test_parallel_codex_import_creates_one_draft(codex_workspace):
    client, _, engine = codex_workspace
    project = CodexProject(str(uuid4()), "One workspace")
    start = Barrier(2, timeout=10)

    def run():
        with Session(engine) as db:
            start.wait()
            return sync_projects(db, [project], {})

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        assert sorted(future.result(timeout=15).created for future in futures) == [0, 1]

    [draft] = client.get("/projects").json()
    with Session(engine) as db:
        link = db.scalars(select(CodexProjectLink)).one()
        assert (link.codex_id, str(link.project_id)) == (project.id, draft["id"])


def test_codex_catalog_only_reads_an_in_scope_manifest(tmp_path, monkeypatch):
    root = tmp_path / "work"
    inside = root / "prototype"
    outside = tmp_path / "other"
    inside.mkdir(parents=True)
    outside.mkdir()
    (inside / "pyproject.toml").write_text(
        '[project]\ndescription = "Compare maps for a prototype."\n', encoding="utf-8"
    )
    (outside / "package.json").write_text('{"description": "Unrelated"}', encoding="utf-8")
    resolve = Path.resolve

    def scoped_resolve(path, *args, **kwargs):
        assert not path.is_relative_to(outside), "The outside folder must be rejected before resolution"
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", scoped_resolve)

    assert registered_projects([
        {
            "id": "inside", "name": "  Map prototype  ", "roots": [{"path": str(inside)}],
            "preview": "An unrelated chat about a budget.",
        },
        {"id": "outside", "name": "Other", "roots": [{"path": str(outside)}]},
        {"id": "escape", "name": "Escape", "roots": [{"path": str(root / ".." / outside.name)}]},
        {"id": "parent", "name": "Work", "roots": [{"path": str(root)}]},
    ], root.resolve()) == [CodexProject("inside", "Map prototype", "Compare maps for a prototype.")]


def test_codex_import_waits_for_explicit_binding_for_same_name(codex_workspace):
    client, headers, engine = codex_workspace
    response = client.post(
        "/projects", json={"name": "Workshop", "question": "What tools are available?"},
        headers=headers,
    )
    assert response.status_code == 201
    with Session(engine) as db:
        result = sync_projects(db, [CodexProject("other", "workshop")], {})
        assert result.deferred == 1
        assert db.scalars(select(CodexProjectLink)).all() == []
    assert client.get("/projects").json() == [response.json()]


def test_codex_import_defers_duplicate_names_in_one_pass(codex_workspace):
    client, _, engine = codex_workspace
    with Session(engine) as db:
        result = sync_projects(db, [CodexProject("first", "Lab"), CodexProject("second", "Lab")], {})
    assert (result.created, result.deferred) == (1, 1)
    assert len(client.get("/projects").json()) == 1


def test_codex_rpc_pages_are_local_and_exclude_application_secrets(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    called = []

    class Process:
        def __init__(self):
            self.stdin = self
            self.stdout = asyncio.StreamReader()

        def write(self, data):
            request = json.loads(data)
            method = request["method"]
            called.append(method)
            if method == "initialized":
                return
            result = {}
            if method == "project/list":
                following = request["params"].get("cursor") == "next"
                folder = second if following else first
                result = {
                    "data": [{"id": folder.name, "name": folder.name, "roots": [{"path": str(folder)}]}],
                    "nextCursor": None if following else "next",
                }
            self.stdout.feed_data((json.dumps({"id": request["id"], "result": result}) + "\n").encode())

        async def drain(self):
            pass

        def close(self):
            self.stdout.feed_eof()

        async def wait(self):
            return 0

    async def open_process(executable, command, *, env, **kwargs):
        assert executable == Path("codex-fixture")
        assert command == "app-server"
        assert "CODEX_HOME" in env
        assert "OPENAI_API_KEY" not in env
        assert "SECOND_BRAIN_DATABASE_URL" not in env
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", open_process)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("SECOND_BRAIN_DATABASE_URL", "synthetic")
    config = CodexDiscovery(Path("codex-fixture"), tmp_path.resolve(), {})
    assert asyncio.run(read_codex_projects(config)) == [
        CodexProject("first", "first"), CodexProject("second", "second"),
    ]
    assert called == ["initialize", "initialized", "project/list", "project/list"]


def test_codex_monitor_discovers_a_project_on_the_next_pass(codex_workspace, monkeypatch):
    client, _, engine = codex_workspace

    async def run_monitor():
        stop = asyncio.Event()
        passes = 0

        async def read(_):
            nonlocal passes
            passes += 1
            if passes == 3:
                stop.set()
            return [] if passes == 1 else [CodexProject("added-later", "Garden planner")]

        monkeypatch.setattr(codex_projects, "POLL_SECONDS", 0.01)
        monkeypatch.setattr(codex_projects, "read_codex_projects", read)
        config = CodexDiscovery(Path("codex-fixture"), Path("synthetic"), {})
        await asyncio.wait_for(
            codex_projects.watch_projects(config, sessionmaker(engine), stop), timeout=5
        )
        assert passes == 3

    asyncio.run(run_monitor())
    [draft] = client.get("/projects").json()
    assert draft["name"] == "Garden planner"
    assert draft["confirmed_revision"] == 1


def test_codex_discovery_rejects_non_string_bindings(tmp_path, monkeypatch):
    executable = tmp_path / "codex-fixture"
    executable.touch()
    bindings = tmp_path / "bindings.json"
    bindings.write_text('{"codex-id": 123}', encoding="utf-8")
    monkeypatch.setenv("SECOND_BRAIN_CODEX_EXECUTABLE", str(executable))
    monkeypatch.setenv("SECOND_BRAIN_CODEX_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("SECOND_BRAIN_CODEX_BINDINGS_FILE", str(bindings))
    with pytest.raises(TypeError, match="UUID strings"):
        CodexDiscovery.from_env()


def test_manage_selection_and_poll_without_resurrection(codex_workspace, monkeypatch):
    client, headers, engine = codex_workspace
    data = [CodexProject("a", "Printer"), CodexProject("b", "Plotter")]
    config = CodexDiscovery(Path("codex-fixture"), Path("synthetic"), {})

    async def available(_):
        return data

    monkeypatch.setattr(codex_projects, "read_codex_projects", available)
    monkeypatch.setattr(client.app.state, "settings", replace(
        client.app.state.settings, codex_discovery=config))
    catalog = client.get("/projects/codex").json()
    assert [i["id"] for i in catalog["items"]] == ["a", "b"]
    assert client.post("/projects/codex", headers=headers, json={"ids": ["a", "missing"]}).status_code == 409
    assert not client.get("/projects").json()
    with Session(engine) as db:
        codex_projects.sync_projects(db, data[:1], {}, activate_new=True)
    [project] = client.get("/projects").json()
    assert project["confirmed_revision"] == 1
    pid = project["id"]
    client.post(f"/projects/{pid}/archive", headers=headers).raise_for_status()
    with Session(engine) as db:
        codex_projects.sync_projects(db, data[:1], {}, activate_new=True)
    assert client.get("/projects").json()[0]["archived_at"]
    assert client.get("/projects/codex").json()["items"][0]["state"] == "excluded"
    assert client.post("/projects/codex", json={"ids": ["a"]}).status_code == 403
    client.post("/projects/codex", headers=headers, json={"ids": ["a", "b"]}).raise_for_status()
    rows = client.get("/projects").json()
    assert len(rows) == 2 and all(r["confirmed_revision"] == 1 and not r["archived_at"] for r in rows)
    assert pid in {r["id"] for r in rows}
    assert all(i["state"] == "active" for i in client.get("/projects/codex").json()["items"])
