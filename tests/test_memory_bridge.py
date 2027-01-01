import json
import os
import socket
import ssl
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import memory_bridge as bridge
from tools.prepare_memory_mcp import certificate

SCRIPT = Path(bridge.__file__).resolve()
THREAD = "a1234567-89ab-4567-9876-abcdef012345"
INIT = {"method": "initialize", "id": 0, "params": {"protocolVersion": "2025-11-25"}}
READY = {"method": "notifications/initialized"}
PING = {"method": "ping", "id": 1}
GET = {"method": "tools/call", "id": "чтение", "params": {
    "name": "memory_get", "arguments": {"ref": "note-rule", "revision": 1}}}
WRITE = {"method": "tools/call", "id": 2, "params": {
    "name": "memory_checkpoint", "arguments": {"task": "demo", "text": "Проверка",
                                                "revision": 1, "base": 0, "ref": "note-rule"}}}
VERSION = "2025-06-18"
DEMO_BEARER = "ab" * 32


def encode(frame):
    return json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False).encode() + b"\n"


@pytest.fixture
def local(tmp_path):
    cert, key = tmp_path / "cert", tmp_path / "key"
    public, private = certificate()
    cert.write_bytes(public)
    key.write_bytes(private)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    state = SimpleNamespace(events=[], session=None, config=tmp_path / "client.json",
                            thread=THREAD, results=[], ready_status=202, started=threading.Event(),
                            cancelled=threading.Event(), cancel_id=2, errors=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_DELETE(self):
            self.do_POST()

        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            frame = json.loads(data) if data else {}
            method = frame.get("method", "DELETE")
            expected = {
                "Host": f"127.0.0.1:{self.server.server_port}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer " + DEMO_BEARER,
                "X-Second-Brain-Thread": state.thread,
                "Origin": None,
                "Mcp-Session-Id": None if method == "initialize" else state.session,
                "MCP-Protocol-Version": None if method == "initialize" else VERSION,
            }
            if (self.path != "/mcp" or any(self.headers.get(k) != v for k, v in expected.items())
                    or DEMO_BEARER.encode() in data
                    or (method == "DELETE") != (self.command == "DELETE")):
                state.errors.append("wrong endpoint, headers or body")
                self.send_error(403)
                return
            state.events.append(method)
            result = {"text": "готово"}
            status, content = 200, b""
            if method == "initialize":
                if frame != {"jsonrpc": "2.0", **INIT}:
                    state.errors.append("changed initialize")
                state.session = f"secret-session-{len(state.events)}"
                result = {"protocolVersion": VERSION, "capabilities": {"tools": {}}}
            elif method == "DELETE":
                state.session = None
                status = 204
            elif method == "notifications/initialized":
                if frame != {"jsonrpc": "2.0", **READY}:
                    state.errors.append("changed initialized notification")
                status = state.ready_status
                state.ready_status = 202
            elif method == "notifications/cancelled":
                if frame["params"]["requestId"] != state.cancel_id:
                    state.errors.append("wrong cancellation ID")
                state.cancelled.set()
                status = 202
            elif state.results:
                status = state.results.pop(0)
                if status == "block":
                    state.started.set()
                    state.cancelled.wait(5)
                    return
                if status == "partial":
                    status, content = 200, b"{"
                elif status != 200:
                    content = DEMO_BEARER.encode()
            if status == 200 and not content:
                content = json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": result},
                                     indent=2).encode()
            self.send_response(status)
            if method == "initialize":
                self.send_header("Mcp-Session-Id", state.session)
            if status == 307:
                self.send_header("Location", "/redirect")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content) + (content == b"{")))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        state.cfg = {"root": str(tmp_path), "cert": str(cert), "port": server.server_port,
                     "token": DEMO_BEARER, "write": True}
        state.config.write_text(json.dumps(state.cfg), encoding="utf8")
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield state
        finally:
            state.cancelled.set()
            server.shutdown()
            worker.join()
            assert not state.errors


def launch(local, thread=THREAD):
    exe = Path(sys._base_executable)
    if os.name == "nt":
        exe = exe.with_name("pythonw.exe")
    env = {"CODEX_THREAD_ID": thread, "HTTPS_PROXY": "http://127.0.0.1:1"}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    return subprocess.Popen(
        [exe, "-I", "-B", "-S", SCRIPT, "--config", local.config],
        cwd=local.cfg["root"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def exchange(process, frame):
    process.stdin.write(encode(frame) if isinstance(frame, dict) else frame)
    process.stdin.flush()
    line = process.stdout.readline()
    assert line and DEMO_BEARER.encode() not in line and b"secret-session" not in line
    return json.loads(line)


@contextmanager
def pipes(local, thread=THREAD):
    with launch(local, thread) as process:
        deadline = threading.Timer(15, process.kill)
        deadline.start()
        try:
            assert exchange(process, INIT)["result"]["protocolVersion"] == VERSION
            process.stdin.write(encode(READY))
            process.stdin.flush()
            yield process
            process.stdin.close()
            assert process.wait(timeout=8) == 0
            assert process.stderr.read() == process.stdout.read() == b""
        finally:
            deadline.cancel()
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize(("write", "thread"), [(True, THREAD), (True, ""), (False, THREAD)])
def test_stdio(local, write, thread):
    local.cfg["write"] = write
    local.thread = thread or None
    local.config.write_text(json.dumps(local.cfg), encoding="utf8")
    with pipes(local, thread) as process:
        for data in (b"invalid\n", b"x" * (bridge.MAX_BODY + 1) + b"\n"):
            assert exchange(process, data)["error"]["code"] == -32700
        args = {**GET["params"]["arguments"], "root": "other", "thread": "fake", "account": "fake"}
        spoof = {**GET, "params": {**GET["params"], "arguments": args}}
        assert exchange(process, spoof)["id"] == GET["id"]
        assert exchange(process, PING)["result"]["text"] == "готово"
    assert local.events == ["initialize", "notifications/initialized", "tools/call", "ping", "DELETE"]


def test_expired_session_and_uncertain_write(local):
    local.results = [404, 200, 404, "partial", 200]
    with pipes(local) as process:
        assert "result" in exchange(process, GET)
        assert "error" in exchange(process, WRITE)
        assert "error" in exchange(process, {**WRITE, "id": 3})
        assert "result" in exchange(process, PING)
    start = ["initialize", "notifications/initialized"]
    assert local.events == (start + ["tools/call"] + start + ["tools/call", "tools/call"]
                            + start + ["tools/call", "DELETE"] + start + ["ping", "DELETE"])


def test_read_only_context_rejection_is_not_retried(local):
    local.cfg["write"] = False
    local.config.write_text(json.dumps(local.cfg), encoding="utf8")
    local.results = [403]
    args = {**GET["params"]["arguments"], "thread": "fake", "account": "other", "root": "other"}
    spoof = {**GET, "params": {**GET["params"], "arguments": args}}
    with pipes(local) as process:
        assert "error" in exchange(process, spoof)
    # The fixture also verifies the original thread header on all four requests.
    assert local.events == ["initialize", "notifications/initialized", "tools/call", "DELETE"]


@pytest.mark.parametrize("status", [404, 503])
def test_failed_initialized_notification(local, status):
    local.ready_status = status
    with pipes(local) as process:
        assert "result" in exchange(process, GET)
    start = ["initialize", "notifications/initialized"]
    cleanup = ["DELETE"] if status == 503 else []
    assert local.events == start + cleanup + start + ["tools/call", "DELETE"]


def test_interrupt_closed_socket():
    call = bridge.Call(WRITE)
    with socket.socket() as sock:
        call.attach(sock)
    call.interrupt()
    assert call.cancelled
    with pytest.raises(OSError):
        call.attach(sock)


@pytest.mark.parametrize("stop", ["cancel", "eof"])
def test_interrupt(local, stop):
    local.results = ["block"]
    with pipes(local) as process:
        process.stdin.write(encode(WRITE))
        process.stdin.flush()
        assert local.started.wait(3)
        if stop == "cancel":
            process.stdin.write(encode({"method": "notifications/cancelled",
                                        "params": {"requestId": WRITE["id"]}}))
            assert exchange(process, PING)["id"] == PING["id"]
        else:
            process.stdin.close()
    assert local.cancelled.is_set()
    assert local.events[:5] == ["initialize", "notifications/initialized", "tools/call",
                                "notifications/cancelled", "DELETE"]


def test_deadline(local, monkeypatch):
    monkeypatch.chdir(local.cfg["root"])
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    client = bridge.Bridge(str(local.config))
    for frame in (INIT, READY):
        client.handle(bridge.Call({"jsonrpc": "2.0", **frame}))
    monkeypatch.setattr(bridge, "CALL_TIMEOUT", 0.2)
    local.results = ["block"]
    assert "error" in client.handle(bridge.Call({"jsonrpc": "2.0", **WRITE}))
    assert local.cancelled.is_set()
    assert local.events[-2:] == ["notifications/cancelled", "DELETE"]
    assert "result" in client.handle(bridge.Call({"jsonrpc": "2.0", **PING}))
    client.close()
    assert local.events.count("tools/call") == 1


def test_deadline_includes_queue_wait(local, monkeypatch):
    monkeypatch.chdir(local.cfg["root"])
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD)
    client = bridge.Bridge(str(local.config))
    for frame in (INIT, READY):
        client.handle(bridge.Call({"jsonrpc": "2.0", **frame}))
    monkeypatch.setattr(bridge, "CALL_TIMEOUT", 0.25)
    now = 0.0
    monkeypatch.setattr(bridge, "monotonic", lambda: now)
    local.cancel_id = PING["id"]
    calls = [bridge.Call({"jsonrpc": "2.0", **frame}) for frame in (GET, PING, WRITE)]
    send = client.send

    def slow_read(frame, call=None):
        nonlocal now
        reply = send(frame, call)
        now += 0.17
        return reply

    monkeypatch.setattr(client, "send", slow_read)
    assert "result" in client.handle(calls[0])
    assert "error" in client.handle(calls[1])
    assert "error" in client.handle(calls[2])
    assert calls[2].timed_out
    client.close()
    assert local.events == ["initialize", "notifications/initialized", "tools/call", "ping", "DELETE"]


@pytest.mark.parametrize("stop", ["cancel", "eof"])
def test_interrupt_with_full_queue(local, stop):
    local.results = ["block"]
    with pipes(local) as process:
        process.stdin.write(encode(WRITE))
        process.stdin.flush()
        assert local.started.wait(3)
        for rid in range(100, 140):
            process.stdin.write(encode({**PING, "id": rid}))
        if stop == "cancel":
            process.stdin.write(encode({"method": "notifications/cancelled",
                                        "params": {"requestId": WRITE["id"]}}))
            process.stdin.flush()
        else:
            process.stdin.close()
        assert local.cancelled.wait(2)
        if stop == "cancel":
            replies = [json.loads(process.stdout.readline()) for _ in range(40)]
            assert sorted(reply["id"] for reply in replies) == list(range(100, 140))
            assert any("error" in reply for reply in replies)
        else:
            assert all("error" in json.loads(line) for line in process.stdout)
            assert process.wait(timeout=3) == 0
    assert local.events.count("tools/call") == 1
    assert "notifications/cancelled" in local.events


def test_refuses_invalid_config(local, tmp_path):
    for cfg in ({"write": 1}, {"port": True}, {"port": 65536}, {"cert": "cert"},
                {"token": DEMO_BEARER.upper()}, {"root": str(tmp_path.parent)}, {"root": "."},
                {"account": "unauthorized"}):
        local.config.write_text(json.dumps({**local.cfg, **cfg}), encoding="utf8")
        with launch(local) as process:
            assert process.communicate(timeout=5) == (b"", b"")
            assert process.returncode == 2
    local.config.write_text(json.dumps(local.cfg), encoding="utf8")
    with launch(local, THREAD.upper()) as process:
        assert process.communicate(timeout=5) == (b"", b"")
        assert process.returncode == 2
    assert not local.events


def test_pin_and_redirect(local):
    local.results = [307, 500]
    with pipes(local) as process:
        assert "error" in exchange(process, PING)
        assert "error" in exchange(process, WRITE)
    assert local.events.count("tools/call") == 1
    local.events.clear()
    Path(local.cfg["cert"]).write_bytes(certificate()[0])
    with launch(local) as process:
        assert "error" in exchange(process, INIT)
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        assert process.stderr.read() == b""
    assert not local.events
