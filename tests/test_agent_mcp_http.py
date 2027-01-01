import asyncio
import json
import os
import sqlite3
import ssl
import subprocess
import sys
import threading
from contextlib import asynccontextmanager, closing, suppress
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from second_brain import agent_mcp, agent_sync
from second_brain import agent_mcp_http as http
from second_brain.agent_memory import Memory, bind
from second_brain.codex_projects import CodexProject, codex_session
from tools.prepare_memory_mcp import certificate

INIT = {"method": "initialize", "id": 0, "params": {"protocolVersion": "2025-11-25"}}
READY = {"method": "notifications/initialized"}
LIST = {"method": "tools/list", "id": 1}
GET = {"ref": "note-rule", "revision": 1}
WRITE = {**GET, "task": "audit", "base": 0, "text": "Review the rule"}


def call(rid, args=GET):
    name = "memory_checkpoint" if "task" in args else "memory_get"
    return {"method": "tools/call", "id": rid, "params": {"name": name, "arguments": args}}


def frame(message):
    return json.dumps({"jsonrpc": "2.0", **message}).encode()


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    db, state, executable = (tmp_path / name for name in ("memo", "state", "codex"))
    executable.touch()
    cert, key, config = (tmp_path / name for name in ("cert", "key", "config"))
    public, private = certificate()
    cert.write_bytes(public)
    key.write_bytes(private)
    entries, headers, projects, threads = [], {}, [], []
    with closing(sqlite3.connect(state)) as c, c:
        c.execute("CREATE TABLE threads(id,cwd,project_id,memory_mode)")
        for name in ("red", "blue"):
            root = tmp_path / name
            root.mkdir()
            (root / "rule.md").write_text("A rule", encoding="utf8")
            bind(db, name, root, "account")
            memory = Memory(db, root)
            memory.curate("rule", "decision", f"Decision for {name}", "rule.md#1-1")
            bearer = uuid4().hex + uuid4().hex
            entries.append({"root": str(root), "db": str(db), "state": str(state),
                            "codex": str(executable), "project": name, "account": memory.account,
                            "grant": memory.grant, "token": bearer, "write": name == "red"})
            headers[name] = {"authorization": f"Bearer {bearer}", "host": "127.0.0.1:9212",
                             "content-type": "application/json",
                             "accept": "application/json, text/event-stream"}
            projects.append(CodexProject(name, name, roots=(root,)))
            for _ in range(2):
                tid = str(uuid4())
                threads.append({"id": tid, "cwd": str(root), "projectId": name, "source": "vscode"})
                c.execute("INSERT INTO threads VALUES(?,?,?,'enabled')", (tid, str(root), name))
    config.write_text(json.dumps({"port": 9212, "cert": str(cert), "key": str(key),
                                  "bindings": entries}), encoding="utf8")
    port, tls, bindings = http.load(config)
    service = http.Service(port, bindings)
    fake = SimpleNamespace(account="account", projects=projects, starts=0, checks=0,
                           gate=None, entered=None, fail=False, open=0, peak=0, uses={})

    @asynccontextmanager
    async def session(*_, **kwargs):
        fake.starts += 1
        fake.open += 1
        fake.peak = max(fake.peak, fake.open)

        async def rpc(method, params, _):
            if method == "thread/turns/list":
                return {"data": []}
            assert method == "thread/list" and params["currentAccountOnly"]
            return {"data": threads}

        try:
            yield rpc
        finally:
            fake.open -= 1

    async def account(rpc):
        fake.checks += 1
        fake.uses[rpc] = fake.uses.get(rpc, 0) + 1
        if fake.gate:
            fake.entered.set()
            await fake.gate.wait()
        if fake.fail:
            raise OSError("Private child error")
        return fake.account

    async def catalog(*_):
        return fake.projects

    monkeypatch.setattr(agent_mcp, "codex_session", session)
    monkeypatch.setattr(http, "codex_session", session)
    monkeypatch.setattr(agent_mcp, "identity", account)
    monkeypatch.setattr(agent_mcp, "catalog", catalog)
    monkeypatch.setenv("CODEX_THREAD_ID", threads[0]["id"])
    yield SimpleNamespace(service=service, fake=fake, headers=headers, threads=threads,
                          config=config, entries=entries, state=state, tls=tls, cert=cert)
    for pool in service.pools:
        pool.expire(close=True)


async def start(pilot, project="red", tid=None):
    headers = pilot.headers[project].copy()
    if tid is not None:
        headers[http.THREAD] = tid
    status, reply, sid = await pilot.service.handle("POST", headers, frame(INIT))
    assert status == 200
    headers.update({http.SESSION: sid, http.VERSION: reply["result"]["protocolVersion"]})
    assert await pilot.service.handle("POST", headers, frame(READY)) == (202, None, None)
    return headers


async def invoke(pilot, headers, request):
    status, reply, _ = await pilot.service.handle("POST", headers, frame(request))
    assert status == 200
    return reply["result"]


def test_sessions_and_grants(pilot):
    async def run():
        tid = pilot.threads[1]["id"]
        red = await start(pilot, tid=tid)
        blue = await start(pilot, "blue")
        anonymous = await start(pilot)
        assert (await invoke(pilot, red, LIST))["tools"] == agent_mcp.TOOLS
        for headers in (blue, anonymous):
            assert (await invoke(pilot, headers, call(2, WRITE)))["isError"]
        assert not (await invoke(pilot, red, call(2, WRITE)))["isError"]
        assert tid in str(await invoke(pilot, red, call(3, {"ref": "task-audit", "revision": 1})))
        assert "Decision for blue" in str(await invoke(pilot, blue, call(3)))
        assert "Decision for red" in str(await invoke(pilot, anonymous, call(3)))
        for headers in (red | {http.THREAD: pilot.threads[0]["id"]},
                        red | {http.SESSION: anonymous[http.SESSION]},
                        blue | {http.SESSION: anonymous[http.SESSION]}):
            with pytest.raises(http.Invalid) as exc:
                await invoke(pilot, headers, call(4))
            assert exc.value.status == 404
        foreign = await start(pilot, "blue", tid)
        assert (await invoke(pilot, foreign, call(4)))["isError"]
        with closing(sqlite3.connect(pilot.state)) as c, c:
            c.execute("UPDATE threads SET memory_mode='disabled' WHERE id=?", (tid,))
        assert (await invoke(pilot, red, call(4)))["isError"]
        denied = await invoke(pilot, anonymous, call(4, {"ref": "task-audit", "revision": 1}))
        assert denied["content"][0]["text"] == "null"
        memory = pilot.service.sessions[red[http.SESSION]].binding.memory
        memory.purge()
        bind(memory.db, memory.project, memory.root, memory.account)
        assert (await invoke(pilot, anonymous, call(5)))["isError"]
        with pytest.raises(ValueError):
            http.load(pilot.config)

    asyncio.run(run())


def test_read_only_binding_checks_thread_consent(pilot):
    async def run():
        tid = pilot.threads[2]["id"]
        blue = await start(pilot, "blue", tid)
        assert not (await invoke(pilot, blue, call(1)))["isError"]
        assert (await invoke(pilot, blue, call(2, WRITE)))["isError"]
        with closing(sqlite3.connect(pilot.state)) as c, c:
            c.execute("UPDATE threads SET memory_mode='disabled' WHERE id=?", (tid,))
        assert (await invoke(pilot, blue, call(3)))["isError"]
        assert (await invoke(pilot, blue, call(4, WRITE)))["isError"]
        memory = pilot.service.sessions[blue[http.SESSION]].binding.memory
        assert memory.get("task-audit", 1) is None
        with pytest.raises(http.Invalid):
            await invoke(pilot, pilot.headers["blue"] | {http.SESSION: blue[http.SESSION]}, call(5))

    asyncio.run(run())


@pytest.mark.parametrize("skew", [False, True])
def test_batch_rechecks_permissions_and_recovers(pilot, monkeypatch, skew):
    async def run():
        red, blue = await start(pilot), await start(pilot, "blue")
        fake = pilot.fake
        identity = agent_mcp.identity
        release = asyncio.Event()

        async def stagger(rpc):
            account = await identity(rpc)
            if fake.checks == 1:
                await release.wait()
            elif fake.checks == 10:
                release.set()
            return account

        if skew:
            monkeypatch.setattr(agent_mcp, "identity", stagger)
        results = await asyncio.wait_for(asyncio.gather(*(invoke(pilot, h, call(i))
            for i, h in enumerate([red, blue] * 5, start=1))), 5)
        assert fake.peak == 2 and fake.checks == 10
        assert all(1 <= n <= http.MAX_PIPE_CALLS for n in fake.uses.values())
        if skew:
            # The first worker is held while the other handles eight calls and opens a new pipe.
            assert sorted(fake.uses.values()) == [1, 1, 8]
        assert all(("blue" if i % 2 else "red") in str(result) for i, result in enumerate(results))
        starts = fake.starts

        async def switch_account(rpc):
            account = await identity(rpc)
            fake.account = "changed"
            return account

        monkeypatch.setattr(agent_mcp, "identity", switch_account)
        first, second = await asyncio.gather(invoke(pilot, red, call(11)),
                                             invoke(pilot, red, call(12)))
        assert not first["isError"] and second["isError"]
        assert fake.starts == starts + 1 and fake.checks == 12
        monkeypatch.setattr(agent_mcp, "identity", identity)
        fake.account = "account"
        fake.projects = fake.projects[1:]
        assert (await invoke(pilot, red, call(13)))["isError"]
        fake.fail = True
        assert (await invoke(pilot, blue, call(14)))["isError"]
        fake.fail = False
        assert not (await invoke(pilot, blue, call(15)))["isError"]
        assert fake.open == 0

    asyncio.run(run())


def test_history_does_not_stall_30_clients(pilot, monkeypatch):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def snapshot(*_):
            entered.set()
            await release.wait()
            return [], {}

        monkeypatch.setattr(agent_mcp, "snapshot", snapshot)
        red = await start(pilot)
        history = {"id": 1, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": {"mode": "history", "query": "audit"}}}
        task = asyncio.create_task(invoke(pilot, red, history))
        await asyncio.wait_for(entered.wait(), 2)
        clients = [await start(pilot, "blue") for _ in range(30)]
        results = await asyncio.wait_for(asyncio.gather(
            *(invoke(pilot, h, call(1)) for h in clients)), 5)
        assert all("Decision for blue" in str(r) for r in results)
        assert pilot.fake.peak == 3 and pilot.fake.open == 1
        assert pilot.fake.checks == 31 and max(pilot.fake.uses.values()) == http.MAX_PIPE_CALLS
        release.set()
        assert not (await task)["isError"]
        assert pilot.fake.open == 0

    asyncio.run(run())


def test_history_checks_consent_off_event_loop(pilot, monkeypatch):
    async def run():
        loop = asyncio.get_running_loop()
        gates = [threading.Event(), threading.Event()]
        entered = [asyncio.Event(), asyncio.Event()]
        permitted = agent_sync.permitted
        calls = []

        def slow_consent(*args, **kwargs):
            index = len(calls)
            calls.append(threading.get_ident())
            loop.call_soon_threadsafe(entered[index].set)
            assert gates[index].wait(1)
            return permitted(*args, **kwargs)

        # The real snapshot performs one check before reading turns and one before publishing.
        pilot.threads[:] = pilot.threads[:1]
        monkeypatch.setattr(agent_sync, "permitted", slow_consent)
        red = await start(pilot)
        blue = await start(pilot, "blue")
        history = {"id": 1, "method": "tools/call", "params": {
            "name": "memory_search", "arguments": {"mode": "history", "query": "audit"}}}
        task = asyncio.create_task(invoke(pilot, red, history))
        try:
            for index, gate in enumerate(gates):
                await asyncio.wait_for(entered[index].wait(), 2)
                assert calls[index] != threading.get_ident()
                assert await invoke(pilot, blue, {"method": "ping", "id": index+1}) == {}
                gate.set()
            assert not (await task)["isError"]
        finally:
            for gate in gates:
                gate.set()
            await task

    asyncio.run(run())


def test_two_workers_cancel_only_target_jobs(pilot):
    async def run():
        red = await start(pilot)
        fake = pilot.fake
        fake.gate, fake.entered = asyncio.Event(), asyncio.Event()
        tasks = [asyncio.create_task(invoke(pilot, red, call(i))) for i in range(1, 7)]
        try:
            async with asyncio.timeout(2):
                while fake.open < 2:
                    await asyncio.sleep(0)
            assert fake.checks == 2
            for rid in (1, 6):
                cancel = {"method": "notifications/cancelled", "params": {"requestId": rid}}
                assert await pilot.service.handle("POST", red, frame(cancel)) == (202, None, None)
                assert (await tasks[rid - 1])["isError"]
            assert not tasks[1].done()
        finally:
            fake.gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks[1:5]), 2)
        assert all(not result["isError"] for result in results)
        assert fake.checks == 5 and fake.open == pilot.service.calls == 0
        assert all(not batch.pending and not batch.workers for batch in pilot.service.batches.values())

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user lock")
def test_instance_lock_is_exclusive_and_survives_crash(pilot, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    child = """
import os
from second_brain.agent_mcp_http import AlreadyRunning, instance_lock
try:
    with instance_lock():
        os._exit(17)
except AlreadyRunning:
    os._exit(19)
"""

    def spawn():
        return subprocess.run(
            [Path(sys.executable).with_name("pythonw.exe"), "-I", "-B", "-c", child],
            env={"LOCALAPPDATA": str(tmp_path), "SystemRoot": os.environ["SystemRoot"]},
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=False,
        ).returncode

    with http.instance_lock():
        assert spawn() == 19
        with pytest.raises(http.AlreadyRunning), http.instance_lock():
            pass
        config = json.loads(pilot.config.read_bytes())
        config["port"] += 1
        alternate = tmp_path / "alternate.json"
        alternate.write_text(json.dumps(config), encoding="utf8")
        monkeypatch.setattr(sys, "argv", ["mcp", "--config", str(alternate)])
        with pytest.raises(SystemExit, match="already running"):
            http.main()
    assert spawn() == 17
    with http.instance_lock():
        assert (tmp_path / "SecondBrain" / "agent-mcp-http.lock").is_file()


def test_session_expires_without_new_traffic(pilot, monkeypatch):
    async def run():
        monkeypatch.setattr(http, "SESSION_TTL", 0.01)
        await start(pilot)
        timer = asyncio.create_task(pilot.service.maintain())
        try:
            async with asyncio.timeout(1):
                while pilot.service.sessions:
                    await asyncio.sleep(0.01)
        finally:
            timer.cancel()
            with suppress(asyncio.CancelledError):
                await timer

    asyncio.run(run())


def test_pool_reuse_and_file_replacement(pilot):
    memory = next(iter(pilot.service.bindings.values())).memory
    with memory.access() as first:
        assert first.in_transaction
    with memory.access() as second:
        assert first is second
    assert not first.in_transaction
    replacement = memory.db.with_name("replacement")
    bind(replacement, memory.project, memory.root, memory.account)
    try:
        replacement.replace(memory.db)
    except PermissionError:
        # Windows can prevent replacement while SQLite owns an open handle.
        memory.pool.expire(close=True)
        replacement.replace(memory.db)
    with pytest.raises(ValueError, match="Revoked scope"):
        memory.get(**GET)
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")


@pytest.mark.parametrize("stop", ["delete", "session_timeout"])
def test_cancel_before_commit_rolls_back(pilot, monkeypatch, stop):
    async def run():
        tid = pilot.threads[0]["id"]
        headers = await start(pilot, tid=tid)
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = Memory._put

        def pause(*args, **kwargs):
            revision = original(*args, **kwargs)
            entered.set()
            assert release.wait(3)
            return revision

        def checkpoint(*args, **kwargs):
            try:
                return original_checkpoint(*args, **kwargs)
            finally:
                finished.set()

        original_checkpoint = Memory.checkpoint
        monkeypatch.setattr(Memory, "_put", pause)
        monkeypatch.setattr(Memory, "checkpoint", checkpoint)
        if stop == "session_timeout":
            # Simulate a pipe that expires earlier than the request deadline.
            monkeypatch.setattr(http, "codex_session", synthetic_pipe(pilot, monkeypatch, 0.4))
        request = asyncio.create_task(invoke(pilot, headers, call(1, WRITE)))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            if stop == "delete":
                assert await pilot.service.handle("DELETE", headers, b"") == (204, None, None)
            assert (await asyncio.wait_for(request, 2))["isError"]
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        memory = next(iter(pilot.service.bindings.values())).memory
        assert memory.get("task-audit", 1) is None

    asyncio.run(run())


def synthetic_pipe(pilot, monkeypatch, forced_timeout=None):
    """Use codex_session's real timeout, replacing only its subprocess and streams."""
    class Pipe:
        def write(self, raw):
            self.frame = json.loads(raw)

        async def drain(self):
            pass

        async def readline(self):
            result = {"data": pilot.threads} if self.frame["method"] == "thread/list" else {}
            return frame({"id": self.frame["id"], "result": result})

        def close(self):
            pass

    async def spawn(*_, **kwargs):
        pipe = Pipe()
        pilot.fake.starts += 1
        return SimpleNamespace(stdin=pipe, stdout=pipe, wait=pipe.drain)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    def session(config, timeout):
        return codex_session(config, timeout=forced_timeout or timeout)

    return session


def test_batch_timeout_per_call(pilot, monkeypatch):
    async def run():
        headers = await start(pilot, tid=pilot.threads[0]["id"])
        monkeypatch.setattr(http, "CALL_TIMEOUT", 1)
        monkeypatch.setattr(http, "codex_session", synthetic_pipe(pilot, monkeypatch))
        identity = agent_mcp.identity
        started = asyncio.Event()

        async def slow_first(rpc):
            if not started.is_set():
                started.set()
                await asyncio.sleep(0.6)
            return await identity(rpc)

        original = Memory._put

        def slow_commit(*args, **kwargs):
            revision = original(*args, **kwargs)
            threading.Event().wait(0.5)
            return revision

        monkeypatch.setattr(agent_mcp, "identity", slow_first)
        monkeypatch.setattr(Memory, "_put", slow_commit)
        first = asyncio.create_task(invoke(pilot, headers, call(1)))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.4)
        second = await invoke(pilot, headers, call(2, WRITE))
        assert not (await first)["isError"]
        assert not second["isError"] and pilot.fake.starts == 1
        memory = pilot.service.sessions[headers[http.SESSION]].binding.memory
        assert memory.get("task-audit", 1)["origin"] == pilot.threads[0]["id"]

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["cancel", "delete", "timeout"])
def test_interruption_is_session_local(pilot, operation, monkeypatch):
    async def run():
        red = await start(pilot, tid=pilot.threads[0]["id"])
        blue = await start(pilot, "blue")
        fake = pilot.fake
        fake.gate, fake.entered = asyncio.Event(), asyncio.Event()
        if operation == "timeout":
            monkeypatch.setattr(http, "CALL_TIMEOUT", 0.05)
        active = asyncio.create_task(invoke(pilot, red, call(1, WRITE)))
        await fake.entered.wait()
        cancel = {"method": "notifications/cancelled", "params": {"requestId": 1}}
        assert await pilot.service.handle("POST", blue, frame(cancel)) == (202, None, None)
        assert not active.done()
        if operation == "cancel":
            assert await pilot.service.handle("POST", red, frame(cancel)) == (202, None, None)
        if operation == "delete":
            assert await pilot.service.handle("DELETE", red, b"") == (204, None, None)
        assert (await asyncio.wait_for(active, 2))["isError"]
        fake.gate.set()
        assert not (await invoke(pilot, blue, call(1)))["isError"]
        assert fake.open == pilot.service.calls == 0
        assert Memory(pilot.state.parent / "memo", pilot.state.parent / "red").get(
            "task-audit", 1) is None

    asyncio.run(run())


def test_https_and_request_boundaries(pilot, capsys):
    async def run():
        with http.listener(0) as sock:
            port = sock.getsockname()[1]
            with pytest.raises(OSError), http.listener(port):
                pass
            assert sock.getsockname()[0] == "127.0.0.1"
            pilot.service.host = f"127.0.0.1:{port}"
            server = asyncio.create_task(http.serve(sock, pilot.tls, pilot.service))
            tls = ssl.create_default_context(cafile=str(pilot.cert))
            headers = pilot.headers["red"] | {"host": pilot.service.host}
            try:
                _, plain = await asyncio.open_connection(http.HOST, port)
                plain.write(b"GET /mcp HTTP/1.1\r\n\r\n")
                plain.close()
                await plain.wait_closed()
                async with httpx.AsyncClient(verify=tls, trust_env=False, headers=headers,
                                             base_url=f"https://{pilot.service.host}") as client:
                    assert (await client.get("/mcp")).status_code == 405
                    assert (await client.post("/mcp", headers={"origin": "null"})).status_code == 403
                    assert (await client.post("/mcp", headers={"host": "elsewhere"})).status_code == 403
                    assert (await client.post("/mcp", headers={"authorization": "bad"})).status_code == 401
                    assert (await client.post("/mcp?test")).status_code == 404
                    assert (await client.post("/mcp", content=b"[]")).status_code == 400
                    assert (await client.post("/mcp", content=b"x" * (http.MAX_BODY+1))).status_code == 413
                    init = await client.post("/mcp", content=frame(INIT))
                    assert init.status_code == 200
                    client.headers[http.SESSION] = init.headers[http.SESSION]
                    client.headers[http.VERSION] = "2025-11-25"
                    assert (await client.post("/mcp", content=frame(LIST))).status_code == 400
                    ready = await client.post("/mcp", content=frame(READY))
                    assert ready.status_code == 202 and not ready.content
                    assert (await client.post("/mcp", content=frame(LIST))).status_code == 200
                    assert (await client.post("/mcp", content=frame(LIST))).status_code == 400
                    result = await client.post("/mcp", content=frame(call(2)))
                    assert result.json()["result"]["isError"] is False
                    assert (await client.delete("/mcp")).status_code == 204
                    assert (await client.post("/mcp", content=frame(LIST))).status_code == 404
                for name in ("Authorization", "Content-Length", "Host", "X-Second-Brain-Thread"):
                    reader, writer = await asyncio.open_connection(http.HOST, port, ssl=tls)
                    writer.write((f"POST /mcp HTTP/1.1\r\n{name}: 0\r\n"
                                  f"{name.lower()}: 0\r\n\r\n").encode())
                    assert b"400" in await reader.readline()
                    writer.close()
                    await writer.wait_closed()
            finally:
                server.cancel()
                with suppress(asyncio.CancelledError):
                    await server

    asyncio.run(run())
    assert pilot.entries[0]["token"] not in str(capsys.readouterr())
