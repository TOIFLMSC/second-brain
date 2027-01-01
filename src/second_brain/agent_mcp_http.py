"""Private, loopback-only Streamable HTTP transport for the project memory tools."""
import argparse
import asyncio
import json
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any
from uuid import UUID

import h11

from second_brain.agent_mcp import Server, live, needs_history
from second_brain.agent_memory import ConnectionPool, Memory
from second_brain.codex_projects import CodexDiscovery, codex_session

HOST = "127.0.0.1"
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_BODY = 256 * 1024
MAX_HEADERS = 16 * 1024
MAX_CONNECTIONS = 64
MAX_SESSIONS = 256
MAX_CALLS = 32
MAX_SESSION_CALLS = 8
MAX_PIPE_CALLS = 8
SESSION_TTL = 1800
CALL_TIMEOUT = 110
IO_TIMEOUT = 5
THREAD = "x-second-brain-thread"
SESSION = "mcp-session-id"
VERSION = "mcp-protocol-version"
type RequestId = str | int


def unique(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def parse(raw: bytes) -> dict:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise TypeError("Object required")
    # Reject non-finite numbers and escaped lone surrogates before dispatch.
    json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    return value


def absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.exists() or path != path.resolve(strict=True):
        raise ValueError("Expected an absolute canonical path")
    return path


@dataclass(frozen=True)
class Binding:
    memory: Memory
    state: Path
    executable: Path
    write: bool


def load(path: Path) -> tuple[int, ssl.SSLContext, dict[str, Binding]]:
    config = parse(absolute(str(path)).read_bytes())
    if config.keys() != {"port", "cert", "key", "bindings"}:
        raise ValueError("Invalid configuration")
    port = config["port"]
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Invalid port")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(absolute(config["cert"]), absolute(config["key"]))
    entries = config["bindings"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Missing bindings")
    bindings: dict[str, Binding] = {}
    pools: dict[Path, ConnectionPool] = {}
    for item in entries:
        if not isinstance(item, dict) or item.keys() != {
                "root", "db", "state", "codex", "project", "account", "grant", "token", "write"}:
            raise ValueError("Invalid binding")
        bearer = item["token"]
        if not re.fullmatch("[0-9a-f]{64}", bearer) or bearer in bindings:
            raise ValueError("Invalid token")
        state, executable = absolute(item["state"]), absolute(item["codex"])
        if not state.is_file() or not executable.is_file() or type(item["write"]) is not bool:
            raise ValueError("Invalid binding")
        db = absolute(item["db"])
        memory = Memory(db, absolute(item["root"]), pool=pools.setdefault(db, ConnectionPool(db)))
        if (memory.project, memory.account, memory.grant) != (
                item["project"], item["account"], item["grant"]):
            raise ValueError("Changed binding")
        bindings[bearer] = Binding(memory, state, executable, item["write"])
    return port, tls, bindings


@dataclass
class Job:
    server: Server
    frame: dict
    tid: str | None
    done: asyncio.Future[dict | None]
    deadline: float
    stopped: threading.Event = field(default_factory=threading.Event)
    worker: asyncio.Task | None = None

    def check(self) -> None:
        if self.stopped.is_set() or time.monotonic() >= self.deadline:
            raise ValueError("Cancelled")


class Batch:
    """Share each Codex pipe sequentially. Every job performs its own live authorization."""

    def __init__(self, executable: Path, limit: int):
        self.executable = executable
        self.limit = limit
        self.pending: deque[Job] = deque()
        self.workers: set[asyncio.Task] = set()

    def start(self) -> None:
        if self.pending and (not self.workers or len(self.pending) >= 4
                             and len(self.workers) < self.limit):
            self.workers.add(asyncio.create_task(self.run()))

    async def submit(self, server: Server, frame: dict, tid: str | None) -> dict | None:
        job = Job(server, frame, tid, asyncio.get_running_loop().create_future(),
                  time.monotonic() + CALL_TIMEOUT)
        self.pending.append(job)
        self.start()
        try:
            return await job.done
        except asyncio.CancelledError:
            job.stopped.set()
            if job.worker:
                job.worker.cancel()
            elif job in self.pending:
                self.pending.remove(job)
            raise

    async def run(self) -> None:
        worker = asyncio.current_task()
        assert worker is not None
        try:
            while self.pending:
                job = self.pending.popleft()
                job.worker = worker
                config = CodexDiscovery(self.executable, job.server.memory.root.parent, {})
                try:
                    # The outer timeout bounds the pipe. Each call has its own deadline,
                    # including time spent in the queue, enforced by handle and Job.check.
                    async with codex_session(config, timeout=MAX_PIPE_CALLS * CALL_TIMEOUT) as rpc:
                        for index in range(MAX_PIPE_CALLS):
                            if not job.done.cancelled():
                                try:
                                    result = await live(job.server, job.frame, self.executable,
                                                        tid=job.tid, rpc=rpc, check=job.check)
                                except BaseException:
                                    # A cancelled to_thread can still be inside a SQLite transaction.
                                    job.stopped.set()
                                    raise
                                if not job.done.done():
                                    job.done.set_result(result)
                            job.worker = None
                            if index == MAX_PIPE_CALLS - 1 or not self.pending:
                                break
                            job = self.pending.popleft()
                            job.worker = worker
                except Exception:  # noqa: BLE001 - never forward child errors or tool data
                    # A failed exchange may leave unread replies. Discard the whole pipe.
                    job.stopped.set()
                    if not job.done.done():
                        job.done.set_result(job.server.dispatch(job.frame))
                finally:
                    job.worker = None
        finally:
            self.workers.remove(worker)
            self.start()


@dataclass
class Session:
    binding: Binding
    tid: str | None
    server: Server
    version: str
    initialized: bool = False
    touched: float = field(default_factory=time.monotonic)
    seen: set[RequestId] = field(default_factory=set)
    active: dict[RequestId, asyncio.Task] = field(default_factory=dict)

    def close(self) -> None:
        for task in self.active.values():
            task.cancel()


class Invalid(Exception):
    def __init__(self, status: int = 400):
        self.status = status


def request_id(value: Any) -> RequestId:
    if type(value) is int and abs(value) <= 2**53 - 1:
        return value
    if isinstance(value, str) and 0 < len(value) <= 256:
        return value
    raise Invalid()


class Service:
    def __init__(self, port: int, bindings: dict[str, Binding]):
        self.host = f"{HOST}:{port}"
        self.bindings = bindings
        self.sessions: dict[str, Session] = {}
        self.batches = {(b.executable, history): Batch(b.executable, 1 if history else 2)
                        for b in bindings.values() for history in (True, False)}
        self.pools = {b.memory.pool for b in bindings.values() if b.memory.pool}
        self.calls = 0

    def expire(self) -> None:
        now = time.monotonic()
        for sid, session in list(self.sessions.items()):
            if not session.active and now - session.touched >= SESSION_TTL:
                del self.sessions[sid]

    async def maintain(self) -> None:
        while True:
            await asyncio.sleep(min(15, SESSION_TTL))
            self.expire()
            for pool in self.pools:
                pool.expire()

    def authorize(self, headers: dict[str, str]) -> tuple[Binding, str | None]:
        if headers.get("host") != self.host or "origin" in headers:
            raise Invalid(403)
        auth = headers.get("authorization", "")
        if not re.fullmatch("Bearer [0-9a-f]{64}", auth):
            raise Invalid(401)
        binding = self.bindings.get(auth[7:])
        if not binding:
            raise Invalid(401)
        tid = headers.get(THREAD)
        if tid is not None and str(UUID(tid)) != tid:
            raise Invalid(403)
        return binding, tid

    async def handle(self, method: str, headers: dict[str, str], body: bytes
                     ) -> tuple[int, dict | None, str | None]:
        binding, tid = self.authorize(headers)
        if method not in ("POST", "DELETE"):
            raise Invalid(405)
        self.expire()
        sid = headers.get(SESSION)
        session = self.sessions.get(sid or "")
        if sid is not None and (not session or session.binding is not binding or session.tid != tid):
            raise Invalid(404)
        version = headers.get(VERSION)
        if version is not None and (version not in VERSIONS or session and session.version != version):
            raise Invalid()
        if method == "DELETE":
            if not session or not sid or body:
                raise Invalid()
            del self.sessions[sid]
            session.close()
            return 204, None, None
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise Invalid(415)
        accept = {part.split(";")[0].strip().lower() for part in headers.get("accept", "").split(",")}
        if not {"application/json", "text/event-stream"} <= accept and "*/*" not in accept:
            raise Invalid(406)
        frame = parse(body)
        method = frame.get("method", "")
        params = frame.get("params", {})
        if (frame.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method
                or not isinstance(params, dict) or frame.keys() - {"jsonrpc", "method", "params", "id"}):
            raise Invalid()
        if method == "initialize":
            if session or not isinstance(params.get("protocolVersion"), str):
                raise Invalid()
            if len(self.sessions) >= MAX_SESSIONS:
                raise Invalid(503)
            rid = request_id(frame.get("id"))
            requested = params["protocolVersion"]
            negotiated = requested if requested in VERSIONS else "2025-06-18"
            if version and version != negotiated:
                raise Invalid()
            server = Server(binding.memory, binding.state)
            frame["params"]["protocolVersion"] = negotiated
            sid = secrets.token_hex(32)
            self.sessions[sid] = Session(binding, tid, server, negotiated, seen={rid})
            return 200, server.dispatch(frame), sid
        if not session:
            raise Invalid()
        session.touched = time.monotonic()
        if "id" not in frame:
            if method == "notifications/initialized" and not session.initialized:
                session.initialized = True
            elif method == "notifications/cancelled":
                task = session.active.get(request_id(params.get("requestId")))
                if task:
                    task.cancel()
            elif not method.startswith("notifications/"):
                raise Invalid()
            return 202, None, None
        rid = request_id(frame["id"])
        if rid in session.seen or not session.initialized and method != "ping":
            raise Invalid()
        if len(session.seen) >= 4096:
            del self.sessions[sid or ""]
            session.close()
            raise Invalid(404)
        session.seen.add(rid)
        if method != "tools/call":
            return 200, session.server.dispatch(frame), None
        try:
            name, args = params["name"], params["arguments"]
            session.server.validate(name, args)
        except (KeyError, TypeError, ValueError):
            return 200, session.server.dispatch(frame), None
        if name == "memory_checkpoint" and (not binding.write or tid is None):
            return 200, session.server.dispatch(frame), None
        if self.calls >= MAX_CALLS or len(session.active) >= MAX_SESSION_CALLS:
            raise Invalid(429)
        batch = self.batches[binding.executable, needs_history(name, args)]
        task = asyncio.create_task(batch.submit(session.server, frame, tid))
        self.calls += 1
        session.active[rid] = task
        try:
            return 200, await asyncio.wait_for(task, CALL_TIMEOUT), None
        except (TimeoutError, asyncio.CancelledError):
            return 200, session.server.dispatch(frame), None
        finally:
            session.touched = time.monotonic()
            self.calls -= 1
            del session.active[rid]


async def read_request(reader: asyncio.StreamReader) -> tuple[str, dict[str, str], bytes]:
    # h11 normally merges identical Content-Length values. Reject all duplicates first.
    raw = await reader.readuntil(b"\r\n\r\n")
    if len(raw) > MAX_HEADERS:
        raise Invalid(431)
    lines = raw[:-4].split(b"\r\n")
    if any(b"\n" in line or b"\r" in line for line in lines):
        raise Invalid()
    names = [line.partition(b":")[0].lower() for line in lines[1:]]
    if len(names) != len(set(names)) or any(line.startswith((b" ", b"\t")) for line in lines):
        raise Invalid()
    conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEADERS)
    conn.receive_data(raw)
    request = conn.next_event()
    if not isinstance(request, h11.Request) or request.http_version != b"1.1":
        raise Invalid()
    if request.target != b"/mcp":
        raise Invalid(404)
    headers = {k.decode("ascii"): v.decode("ascii") for k, v in request.headers}
    if {"expect", "content-encoding", "transfer-encoding"} & headers.keys():
        raise Invalid()
    length = int(headers.get("content-length", "0"))
    if length > MAX_BODY:
        raise Invalid(413)
    return request.method.decode("ascii"), headers, await reader.readexactly(length)


def response(status: int, payload: dict | None = None, sid: str | None = None) -> bytes:
    body = json.dumps(payload, allow_nan=False).encode() if payload is not None else b""
    headers = [f"HTTP/1.1 {status} {HTTPStatus(status).phrase}", "Connection: close",
               "Cache-Control: no-store", f"Content-Length: {len(body)}"]
    if sid:
        headers.append(f"MCP-Session-Id: {sid}")
    if body:
        headers.append("Content-Type: application/json")
    if status == 405:
        headers.append("Allow: POST, DELETE")
    if status == 401:
        headers.append("WWW-Authenticate: Bearer")
    return ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body


async def connection(sock: socket.socket, tls: ssl.SSLContext, service: Service) -> None:
    """One request per connection. Never emit client input in diagnostics."""
    reader = asyncio.StreamReader(limit=MAX_HEADERS)
    protocol = asyncio.StreamReaderProtocol(reader)
    loop = asyncio.get_running_loop()
    try:
        transport, _ = await loop.connect_accepted_socket(
            lambda: protocol, sock, ssl=tls, ssl_handshake_timeout=IO_TIMEOUT,
            ssl_shutdown_timeout=1)
    except (OSError, ValueError, TimeoutError):
        sock.close()
        return
    writer = asyncio.StreamWriter(transport, protocol, reader, loop)
    try:
        try:
            async with asyncio.timeout(IO_TIMEOUT):
                request = await read_request(reader)
            data = response(*await service.handle(*request))
        except Invalid as exc:
            data = response(exc.status)
        except (TypeError, ValueError, RecursionError, h11.ProtocolError, asyncio.IncompleteReadError):
            data = response(400)
        except asyncio.LimitOverrunError:
            data = response(431)
        except TimeoutError:
            data = response(408)
        except Exception:  # noqa: BLE001 - HTTP boundary, no request or exception details in logs
            data = response(500)
        writer.write(data)
        await asyncio.wait_for(writer.drain(), IO_TIMEOUT)
    except (OSError, TimeoutError):
        pass
    finally:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), 2)


def listener(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((HOST, port))
        sock.listen(MAX_CONNECTIONS)
        sock.setblocking(False)
        return sock
    except BaseException:
        sock.close()
        raise


class AlreadyRunning(Exception):
    pass


@contextmanager
def instance_lock() -> Iterator[None]:
    """OS-owned lock survives a port/config change and releases on process exit."""
    if sys.platform != "win32":
        yield
        return
    import msvcrt

    local = Path(os.environ["LOCALAPPDATA"])
    if not local.is_absolute() or not local.is_dir():
        raise ValueError("Invalid local application directory")
    directory = local / "SecondBrain"
    directory.mkdir(exist_ok=True)
    with (directory / "agent-mcp-http.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError as exc:
            raise AlreadyRunning() from exc
        yield


async def serve(sock: socket.socket, tls: ssl.SSLContext, service: Service) -> None:
    # Bound connections before the TLS handshake, including clients that never send data.
    slots = asyncio.Semaphore(MAX_CONNECTIONS)
    loop = asyncio.get_running_loop()
    async def guarded(client: socket.socket) -> None:
        try:
            await connection(client, tls, service)
        except Exception:  # noqa: BLE001 - isolate failed handshakes and transports
            client.close()
        finally:
            slots.release()

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(service.maintain())
            while True:
                await slots.acquire()
                client, _ = await loop.sock_accept(sock)
                group.create_task(guarded(client))
    finally:
        for pool in service.pools:
            pool.expire(close=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        with instance_lock():
            port, tls, bindings = load(args.config)
            with listener(port) as sock:
                asyncio.run(serve(sock, tls, Service(port, bindings)))
    except AlreadyRunning:
        raise SystemExit("Memory MCP already running for this Windows user") from None
    except Exception:  # noqa: BLE001 - prevent config and credential disclosure on startup
        raise SystemExit("Memory MCP startup failed") from None


if __name__ == "__main__":
    main()
