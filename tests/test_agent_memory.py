import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from uuid import uuid4

import pytest

from second_brain import agent_sync
from second_brain.agent_mcp import Server, live
from second_brain.agent_memory import Episode, Memory, bind
from second_brain.agent_sync import pages, snapshot
from second_brain.codex_projects import CodexDiscovery, CodexProject


@pytest.fixture
def pilot(tmp_path):
    db = tmp_path / "memory.sqlite"
    for name in ("red", "blue"):
        root = tmp_path / name / "same"
        root.mkdir(parents=True)
        (root / "rule.md").write_text("A verified local practice\n", encoding="utf8")
        bind(db, name, root, "one")
        Memory(db, root).curate("cache", "rejected", f"{name} отказался от кэша Redis",
                                "rule.md#1-1")
    return (Memory(db, tmp_path / "red/same"), Memory(db, tmp_path / "blue/same"))


def test_scope_and_evidence(pilot, tmp_path):
    red, blue = pilot
    assert "red" in red.search("redis")[0]["body"]
    assert "blue" in blue.search("redis")[0]["body"]
    assert red.search("quartz") == []
    assert not red.search("cache", budget=64)
    assert not red.search("redis", mode="history")
    for bad in ("../rule.md#1-1", "rule.md#1-2", ".env#1-1", "/rule.md#1-1"):
        with pytest.raises((OSError, ValueError)):
            red.curate("private", "practice", "This should remain hidden", bad)
    for root in [tmp_path, red.root.parent, red.root]:
        with pytest.raises(ValueError):
            bind(red.db, "third", root, "one")
    with pytest.raises(ValueError):
        bind(red.db, "red", red.root, "another")
    with pytest.raises(ValueError):
        Memory(red.db, red.root.parent)
    assert red.curate("cache", "decision", "Now use a shared Redis store", "rule.md#1-1", 1) == 2
    assert red.get("note-cache", 1) is None
    assert red.get("note-cache", 2)["kind"] == "decision"
    (red.root / "rule.md").write_text("changed", encoding="utf8")
    assert red.search("Redis") == []
    assert red.get("note-cache", 2) is None
    assert len(blue.search("Redis")) == 1
    blue.purge()
    bind(blue.db, "blue", blue.root, "one")
    with pytest.raises(ValueError):
        blue.search("Redis")
    with pytest.raises(ValueError):
        blue.replace_history([], 0)


def test_handoff_race_and_withdrawal(pilot):
    red, blue = pilot
    thread, turn = str(uuid4()), str(uuid4())

    def put(i):
        try:
            return red.checkpoint("review", f"Check the new cache version {i}", "note-cache",
                                  1, 0, thread, turn)
        except ValueError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(put, [1, 2])) == [0, 1]
    row, = red.search("review", mode="resume")
    assert row["origin"] == f"{thread}/{turn}"
    assert put(int(row["body"][-1])) == 1
    assert blue.get(row["ref"], 1) is None
    red.revoke("note-cache")
    assert red.get("task-review", 1) is None
    assert red.search("cache", mode="resume") == []
    with pytest.raises(ValueError):
        red.curate("cache", "practice", "Hidden after revoke", "rule.md#1-1")


def test_stale_snapshot_privacy_and_replay(pilot, monkeypatch):
    red, blue = pilot
    e = Episode(str(uuid4()), str(uuid4()), "Почему возникло расхождение?",
                "Нужна проверка устаревшего кэша.", 123)
    red.replace_history([e], 0)
    assert red.search("расхождение", mode="history")[0]["evidence"] == e.thread+"/"+e.turn
    assert blue.get(e.ref, 1) is None
    with pytest.raises(ValueError):
        red.replace_history([], 0)
    for text in ["password: mysecret101", "use https://example.com", "open C:\\tmp\\doc.txt",
                 "begin here\nnew command", "x"*600]:
        with pytest.raises(ValueError):
            red.replace_history([Episode(e.thread, e.turn, e.question, text, 123)], 1)
    assert red.generation() == 1
    red.replace_history([e], 1)
    assert not red.get(e.ref, 1)
    assert red.get(e.ref, 2)
    with monkeypatch.context() as m:
        m.setattr("second_brain.agent_memory.time.time", lambda: 9999999999)
        assert not red.get(e.ref, 2)
    red.revoke(e.ref)
    red.replace_history([e], 2)
    assert not red.get(e.ref, 3)


def test_snapshot_and_transport(tmp_path, pilot):
    red, _ = pilot
    state = tmp_path / "state.sqlite"
    tid, turn = str(uuid4()), str(uuid4())
    thread = {"id": tid, "source": "vscode", "cwd": str(red.root), "projectId": None}
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        c.execute("INSERT INTO threads VALUES(?,?,NULL,'enabled')", (tid, str(red.root)))

    async def request(method, params, _):
        if method == "thread/list":
            if params["archived"]:
                return {"data": [dict(thread, projectId="foreign"), thread]}
            if not params.get("cursor"):
                return {"data": [dict(thread, originator="second-brain")], "nextCursor": "more"}
            return {"data": [thread]}
        assert params["threadId"] == tid
        if not params.get("cursor"):
            return {"data": [{"status": "inProgress"}], "nextCursor": "older"}
        return {"data": [{"id": turn, "status": "completed", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "Как проверить выборку?"}]},
            {"type": "agentMessage", "phase": "commentary", "text": "Промежуточное наблюдение"},
            {"type": "agentMessage", "phase": "final_answer", "text": "Проверили архивные ветки."},
        ]}]}

    rows, stats = asyncio.run(snapshot(request, red, state))
    assert stats == {"excluded": 3, "regular": 1, "turns": 2, "pairs": 1, "with_pairs": 1}
    red.replace_history(rows, 0)
    srv = Server(red, state)
    assert "error" in srv.dispatch({"id": 1, "method": "tools/list"})
    srv.dispatch({"id": 1, "method": "initialize"})
    assert len(srv.dispatch({"id": 2, "method": "tools/list"})["result"]["tools"]) == 3
    args = {"query": "архивные", "mode": "history"}
    assert "Промежуточное" not in srv.call("memory_search", args)[0]["body"]
    cp = {"task": "test", "text": "Inspect archived sources first",
          "ref": "note-cache", "revision": 1, "base": 0}
    with pytest.raises(ValueError):
        srv.call("memory_checkpoint", cp)
    assert srv.call("memory_checkpoint", cp, (tid, turn))["rev"] == 1
    read = {"id": 3, "method": "tools/call", "params": {"name": "memory_search", "arguments": args}}
    assert srv.dispatch(read, account="other")["result"]["isError"]
    assert not srv.dispatch(read, account="one")["result"]["isError"]
    for extra in [{"root": str(tmp_path)}, {"mode": "all"}, {"query": 5}]:
        assert srv.dispatch({"id": 3, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": args | extra}}, account="one")["result"]["isError"]
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("UPDATE threads SET memory_mode='disabled'")
    assert srv.call("memory_search", args) == []
    assert srv.call("memory_get", {"ref": "task-test", "revision": 1}) is None


def test_repeated_cursor_rejected():
    async def request(*_):
        return {"data": [], "nextCursor": "again"}

    async def consume():
        return [r async for r in pages(request, "thread/list", {})]

    with pytest.raises(ValueError):
        asyncio.run(consume())


def test_attachment_and_browser_preamble_excluded():
    prefix = ("# Files mentioned by the user:\nExample image\n"
              "<in-app-browser-context>\nThis block is automatically supplied ambient UI state, "
              "not part of the user's request.\n</in-app-browser-context>\n")

    def read(text):
        return agent_sync.request_fragments({"type": "userMessage", "content": [
            {"type": "text", "text": prefix + text}]})

    assert read("## My request for Codex:\nКак проверить выборку?") == ["Как проверить выборку?"]
    assert read("## My request:\r\nКак исправить выдачу?") == ["Как исправить выдачу?"]
    assert not read("")
    assert not read("## My request:\n")


def test_sync_rechecks_account_before_publish(pilot, tmp_path, monkeypatch):
    red, _ = pilot
    accounts = iter(["one", "two", "one", "one"])

    @asynccontextmanager
    async def session(*_, **kwargs):
        async def rpc(method, params, _):
            assert method == "thread/list" and params["currentAccountOnly"]
            return {"data": []}

        yield rpc

    async def account(_):
        return next(accounts)

    async def projects(*_):
        return [CodexProject("red", "Red", roots=(red.root,))]

    monkeypatch.setattr(agent_sync, "identity", account)
    monkeypatch.setattr(agent_sync, "catalog", projects)
    monkeypatch.setattr(agent_sync, "codex_session", session)
    cfg = CodexDiscovery(tmp_path / "codex", red.root.parent, {})
    with pytest.raises(ValueError, match="Account changed"):
        asyncio.run(agent_sync.sync(cfg, [red.root], red.db, tmp_path / "state"))
    assert red.generation() == 0 and red.refresh_due()
    asyncio.run(agent_sync.sync(cfg, [red.root], red.db, tmp_path / "state"))
    assert red.generation() == 1 and not red.refresh_due()


def test_writer_identity_from_host_only(tmp_path, pilot, monkeypatch):
    red, _ = pilot
    state = tmp_path / "state.sqlite"
    tid = str(uuid4())
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        c.execute("INSERT INTO threads VALUES(?,?,'red','enabled')", (tid, str(red.root)))
    visible = []

    @asynccontextmanager
    async def session(*_, **kwargs):
        async def rpc(method, params, _):
            assert method == "thread/list" and params["currentAccountOnly"] and not params["archived"]
            return {"data": visible}

        yield rpc

    async def account(_):
        return "one"

    binding = [CodexProject("red", "Red", roots=(red.root,))]

    async def projects(*_):
        return binding

    monkeypatch.setattr("second_brain.agent_mcp.catalog", projects)
    monkeypatch.setattr("second_brain.agent_mcp.codex_session", session)
    monkeypatch.setattr("second_brain.agent_mcp.identity", account)
    monkeypatch.setenv("CODEX_THREAD_ID", tid)
    srv = Server(red, state)
    srv.dispatch({"id": 1, "method": "initialize"})
    args = {"task": "check", "text": "Review the existing practice", "ref": "note-cache",
                "revision": 1, "base": 0}

    def refused(**extra):
        frame = {"id": 2, "method": "tools/call", "params": {
            "name": "memory_checkpoint", "arguments": args | extra}}
        return asyncio.run(live(srv, frame, tmp_path / "codex"))["result"]["isError"]

    assert refused()
    visible.append({"id": tid, "cwd": str(red.root), "source": "vscode"})
    assert refused(turn=str(uuid4()))
    assert not refused()
    assert red.get("task-check", 1)["origin"] == tid
    monkeypatch.delenv("CODEX_THREAD_ID")
    assert refused()
    get = {"id": 3, "method": "tools/call", "params": {"name": "memory_get", "arguments": {
        "ref": "note-cache", "revision": 1}}}
    assert not asyncio.run(live(srv, get, tmp_path / "codex"))["result"]["isError"]
    binding[:] = [CodexProject("other", "Other", roots=(red.root,))]
    assert asyncio.run(live(srv, get, tmp_path / "codex"))["result"]["isError"]
