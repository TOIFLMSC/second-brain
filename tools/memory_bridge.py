"""Private stdio adapter. Launch with pythonw.exe -I -B -S and an absolute --config."""
import http.client
import json
import os
import queue
import re
import socket
import ssl
import sys
import threading
from functools import partial
from time import monotonic

HOST = "127.0.0.1"
MAX_BODY = 256 * 1024
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
CALL_TIMEOUT = 120
IO_TIMEOUT = 5
FAILURES = (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError, KeyError)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def parse(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise TypeError
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    return value


def read_file(path):
    if (not os.path.isabs(path) or (os.name == "nt" and not os.path.splitdrive(path)[0])
            or not os.path.isfile(path)):
        raise ValueError
    with open(path, "rb") as file:
        data = file.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ValueError
    return data


def valid_id(value):
    return (type(value) is int and abs(value) < 2**53
            or isinstance(value, str) and 0 < len(value) <= 256)


def safe_to_repeat(frame):
    if frame["method"] in ("tools/list", "ping"):
        return True
    return (frame["method"] == "tools/call"
            and frame.get("params", {}).get("name") in ("memory_get", "memory_search"))


def failure(frame):
    if "id" in frame:
        return {"jsonrpc": "2.0", "id": frame["id"], "error": {
            "code": -32000, "message": "Memory request failed. Check service and session."}}


class Call:
    """The reader or deadline may interrupt a blocked TLS read on the worker."""

    def __init__(self, frame):
        self.frame = frame
        self.deadline = monotonic() + CALL_TIMEOUT
        self.lock = threading.Lock()
        self.socket = None
        self.notify = None
        self.notification = None
        self.cancelled = self.timed_out = False

    def interrupt(self, timeout=False):
        with self.lock:
            if timeout:
                self.timed_out = True
            else:
                self.cancelled = True
            if self.socket is not None:
                # On Windows shutdown alone may not wake an SSL read in select().
                if self.notify is not None and self.notification is None:
                    self.notification = threading.Thread(target=self.notify, daemon=True)
                    self.notification.start()
                try:
                    self.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def attach(self, sock, notify=None):
        with self.lock:
            if self.cancelled or self.timed_out:
                raise OSError
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                self.timed_out = True
                raise TimeoutError
            sock.settimeout(remaining)
            self.socket = sock
            self.notify = notify

    def detach(self):
        with self.lock:
            self.socket = None
            self.notify = None


class Bridge:
    def __init__(self, path):
        cfg = parse(read_file(path))
        if (cfg.keys() != {"root", "port", "cert", "token", "write"}
                or type(cfg["write"]) is not bool or type(cfg["port"]) is not int
                or not 1024 <= cfg["port"] <= 65535
                or not re.fullmatch("[0-9a-f]{64}", cfg["token"])
                or not os.path.isabs(cfg["root"])
                or (os.name == "nt" and not os.path.splitdrive(cfg["root"])[0])
                or not os.path.samefile(cfg["root"], ".")):
            raise ValueError
        self.port = cfg["port"]
        self.headers = {"Authorization": "Bearer " + cfg["token"],
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json", "Connection": "close"}
        tid = os.environ.get("CODEX_THREAD_ID")
        if tid:
            if not re.fullmatch("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", tid):
                raise ValueError
            self.headers["X-Second-Brain-Thread"] = tid

        pem = read_file(cfg["cert"]).decode("ascii").strip()
        if not re.fullmatch(r"-----BEGIN CERTIFICATE-----[a-zA-Z0-9+/=\s]+"
                            r"-----END CERTIFICATE-----", pem):
            raise ValueError
        self.pin = ssl.PEM_cert_to_DER_cert(pem)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.hostname_checks_common_name = False
        self.tls.load_verify_locations(cadata=pem)
        self.session = self.version = self.initialize = self.initialized = None

    def send(self, frame, call=None):
        # HTTPSConnection uses neither environment proxies nor redirects.
        conn = http.client.HTTPSConnection(HOST, self.port, context=self.tls, timeout=IO_TIMEOUT)
        headers = self.headers.copy()
        if self.session:
            headers.update({"Mcp-Session-Id": self.session, "MCP-Protocol-Version": self.version})
        try:
            conn.connect()
            sock = conn.sock
            if sock.getpeercert(binary_form=True) != self.pin:
                raise ValueError
            cert = sock.getpeercert()
            if not cert or cert["issuer"] != cert["subject"]:
                raise ValueError
            body = json.dumps(frame, ensure_ascii=False).encode() if frame is not None else None
            if body and len(body) > MAX_BODY:
                raise ValueError
            if call is not None:
                notify = None
                if self.session and "id" in frame:
                    notify = partial(self.notify_cancel, frame["id"])
                call.attach(sock, notify)
            conn.request("POST" if frame is not None else "DELETE", "/mcp", body, headers)
            with conn.getresponse() as response:
                if response.status == 404 and self.session:
                    if frame is None or frame["method"] != "notifications/cancelled":
                        self.session = None
                    return None
                if frame is None or "id" not in frame:
                    if response.status != (204 if frame is None else 202):
                        raise ValueError
                    return None
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise ValueError
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY or response.length:
                    raise ValueError
                reply = parse(raw)
                if (reply.get("jsonrpc") != "2.0" or not valid_id(reply.get("id"))
                        or reply["id"] != frame["id"] or ("result" in reply) == ("error" in reply)):
                    raise ValueError
                if frame["method"] == "initialize" and "result" in reply:
                    ids = response.headers.get_all("Mcp-Session-Id", [])
                    version = reply["result"]["protocolVersion"]
                    if (len(ids) != 1 or not re.fullmatch(r"[!-~]+", ids[0])
                            or version not in VERSIONS):
                        raise ValueError
                    self.session = ids[0]
                    if self.version and self.version != version:
                        raise ValueError
                    self.version = version
                return reply
        except TimeoutError:
            if call is not None:
                call.interrupt(timeout=True)
            raise
        finally:
            if call is not None:
                call.detach()
            conn.close()

    def notify_cancel(self, rid):
        try:
            self.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                       "params": {"requestId": rid}})
        except FAILURES:
            pass

    def close(self):
        if self.session:
            try:
                self.send(None)
            except FAILURES:
                pass
            self.session = None

    def reconnect(self, call):
        self.send(self.initialize, call)
        if not self.session:
            raise ValueError
        self.send(self.initialized, call)
        if not self.session:
            raise ValueError

    def dispatch(self, call):
        frame = call.frame
        if frame["method"] == "initialize":
            if self.initialize:
                raise ValueError
            reply = self.send(frame, call)
            if self.session:
                self.initialize = frame
            return reply
        if frame["method"] == "notifications/initialized":
            if not self.initialize or self.initialized:
                raise ValueError
            self.initialized = frame
            return self.send(frame, call)
        if not self.initialized and not (frame["method"] == "ping" and self.session):
            raise ValueError
        if not self.session:
            self.reconnect(call)
        reply = self.send(frame, call)
        if reply is None and safe_to_repeat(frame):
            self.reconnect(call)
            reply = self.send(frame, call)
        if reply is None:
            raise ValueError
        return reply

    def handle(self, call):
        frame = call.frame
        remaining = call.deadline - monotonic()
        if remaining <= 0:
            call.timed_out = True
            return failure(frame)
        timer = threading.Timer(remaining, call.interrupt, kwargs={"timeout": True})
        timer.daemon = True
        timer.start()
        try:
            reply = self.dispatch(call)
            if call.cancelled:
                raise OSError
            if call.timed_out or monotonic() >= call.deadline:
                call.timed_out = True
                raise TimeoutError
            return reply
        except FAILURES:
            if call.notification is not None:
                call.notification.join(IO_TIMEOUT)
            self.close()
            return failure(frame)
        finally:
            timer.cancel()


def read_frame(stream):
    raw = stream.readline(MAX_BODY + 2)
    if not raw:
        return None
    if len(raw) == MAX_BODY + 2 and not raw.endswith(b"\n"):
        while raw and not raw.endswith(b"\n"):
            raw = stream.readline(MAX_BODY + 2)
        return {}
    raw = raw.rstrip(b"\r\n")
    try:
        frame = parse(raw)
        if (len(raw) > MAX_BODY or frame.get("jsonrpc") != "2.0"
                or not isinstance(frame.get("method"), str) or not frame["method"]
                or not isinstance(frame.get("params", {}), dict)
                or ("id" in frame and not valid_id(frame["id"]))):
            return {}
        return frame
    except FAILURES:
        return {}


def read_requests(stream, pending, active, lock, slots):
    try:
        while (frame := read_frame(stream)) is not None:
            if frame and "id" not in frame:
                if frame["method"] == "notifications/cancelled":
                    rid = frame.get("params", {}).get("requestId")
                    with lock:
                        if valid_id(rid) and rid in active:
                            active[rid].interrupt()
                    continue
                if frame["method"] != "notifications/initialized":
                    continue
            call = Call(frame)
            with lock:
                if "id" in frame and frame["id"] in active:
                    continue
                if slots.acquire(blocking=False):
                    if "id" in frame and frame["method"] != "initialize":
                        active[frame["id"]] = call
                    pending.put_nowait(call)
                elif "id" in frame:
                    # Only queue the error, never write to a potentially blocked pipe here.
                    pending.put_nowait({"jsonrpc": "2.0", "id": frame["id"], "error": {
                        "code": -32000, "message": "Memory request queue is full."}})
    except queue.Full:
        # Even the reserve for error replies is exhausted. Stop accepting work.
        return
    finally:
        with lock:
            for call in active.values():
                call.interrupt()
        pending.put(None)


def serve(bridge, stream, output):
    slots = threading.BoundedSemaphore(32)
    pending: queue.Queue[Call | dict | None] = queue.Queue(maxsize=64)
    active: dict[int | str, Call] = {}
    lock = threading.Lock()
    reader = threading.Thread(target=read_requests, args=(stream, pending, active, lock, slots),
                              daemon=True)
    reader.start()
    try:
        while (item := pending.get()) is not None:
            if isinstance(item, dict):
                reply = item
            else:
                slots.release()
                if item.cancelled:
                    reply = None
                elif not item.frame:
                    reply = {"jsonrpc": "2.0", "id": None, "error": {
                        "code": -32700, "message": "Invalid JSON-RPC"}}
                else:
                    reply = bridge.handle(item)
                with lock:
                    if "id" in item.frame and item.frame["method"] != "initialize":
                        active.pop(item.frame["id"])
                    if item.cancelled or reply is None:
                        continue
            output.write(json.dumps(reply).encode() + b"\n")
            output.flush()
    finally:
        bridge.close()


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--config" or not sys.stdin or not sys.stdout:
        return 2
    try:
        bridge = Bridge(sys.argv[2])
    except FAILURES:
        return 2
    try:
        serve(bridge, sys.stdin.buffer, sys.stdout.buffer)
    except FAILURES:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
