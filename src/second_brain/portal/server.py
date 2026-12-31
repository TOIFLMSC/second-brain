"""An explicit HTTP surface with no mounted local API or shared sessions."""

import asyncio
import hmac
import ipaddress
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Event
from typing import TYPE_CHECKING, Protocol, cast

from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from .protection import (
    LOCK,
    TRUST,
    Challenge,
    Code,
    Limited,
    Password,
    Pin,
    Stale,
    Store,
    Trust,
    digest,
)
from .reader import READ_TIMEOUT, Page, Reader, Section

if TYPE_CHECKING:
    from .full import FullClient

COOKIE = "__Host-sb-web"
ATTEMPT = "__Host-sb-attempt"
MAX_FLOWS = 64
MAX_INITIAL_PER_SOURCE = 8
ASSETS = {
    "/": ("index.html", "text/html"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/portal.js": ("portal.js", "text/javascript"),
    "/portal.css": ("portal.css", "text/css"),
}
READ = {"/read/inbox", "/read/projects", "/read/decisions"}
POST = READ | {
    "/workspace",
    "/access/step", "/access/sleep", "/access/resume", "/access/check",
    "/access/active", "/access/lock", "/access/devices", "/access/revoke", "/access/logout",
}
SECURITY = {
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class Source(Protocol):
    def read(self, section: Section) -> Page: ...


def prepare_response(page: Page, workspace: bool = False) -> JSONResponse:
    # Serialize under the journal guard, release it before handing data to ASGI.
    with page.guard_epoch(page.epoch):
        page.check_expiry()
        response = JSONResponse(page.records if workspace else {"records": page.records})
        if page.valid_until:
            response.headers["X-Second-Brain-Access-Until"] = page.valid_until.isoformat()
        page.check_expiry()
        return response


class Revoke(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target: str


@dataclass
class Flow:
    challenge: Challenge
    window_digest: str
    csrf_digest: str
    cookie_digest: str
    browser_digest: str
    address: str
    until: float
    started: bool = False
    failures: int = 0


@dataclass
class Window:
    trust: Trust
    csrf_digest: str
    until: float
    asleep: bool = False
    pending: set[asyncio.Task] = field(default_factory=set)
    cancelled: Event = field(default_factory=Event)
    api_token: str = ""
    epoch: int = 0


def cookie(response: Response, token: str, age: int = TRUST) -> Response:
    response.set_cookie(
        COOKIE, token, max_age=age, secure=True, httponly=True, samesite="strict", path="/"
    )
    return response


def browser(agent: str) -> str:
    for name in ("iPad", "iPhone", "Android", "Windows", "Macintosh", "Linux"):
        if name in agent:
            return name
    return "Браузер"


class Portal:
    def __init__(
        self, store: Store, source: Source | None, host: str, source_header: str,
        monotonic: Callable[[], float] = time.monotonic,
        *, assets: Path | None = None,
        writer: Reader | None = None,
        full: "FullClient | None" = None,
    ):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,63}", host):
            raise ValueError("Invalid public hostname")
        if not re.fullmatch(r"x-[a-z0-9-]+", source_header) or source_header in {
            "x-window", "x-flow", "x-csrf-token", "x-forwarded-for", "x-forwarded-host",
        }:
            raise ValueError("Invalid source header")
        self.store = store
        self.source = source
        self.host = host
        self.source_header = source_header
        self.monotonic = monotonic
        self.windows: dict[str, Window] = {}
        self.flows: dict[str, Flow] = {}
        self.control = asyncio.Lock()
        self.read_limit = BoundedSemaphore(4)
        self.writer = writer
        self.full = full
        self.assets = {
            "/" + name: (assets / name).read_bytes()
            for name in ("workspace.js", "workspace.css")
        } if assets else {}
        if full:
            self.assets = full.assets

    def read_source(self, section: Section) -> Page:
        # Cancellation of the HTTP task cannot release a running thread's slot.
        if not self.read_limit.acquire(blocking=False):
            raise RuntimeError("Read capacity reached")
        try:
            assert self.source is not None
            return self.source.read(section)
        finally:
            self.read_limit.release()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            for key in list(self.windows):
                self.drop(key)
            self.flows.clear()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        try:
            response = await self.dispatch(request)
        except Limited as exc:
            response = JSONResponse(
                {"retry": exc.seconds}, status_code=429, headers={"Retry-After": str(exc.seconds)}
            )
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        except (ValidationError, ValueError, UnicodeError, ClientDisconnect):
            response = Response(status_code=400)
        except Exception:  # noqa: BLE001 - never emit backend exception text to the client or logs
            response = Response(status_code=503)
        response.headers.update(SECURITY)
        if self.full:
            response.headers["Content-Security-Policy"] += "; media-src 'self'; worker-src 'self'"
        await response(scope, receive, send)

    async def dispatch(self, request: Request) -> Response:
        headers = request.headers
        path = request.scope["path"]
        origin = "https://" + self.host
        document = bool(self.assets) and request.method == "GET" and (
            path == "/" or re.fullmatch(r"/ideas/[0-9a-fA-F-]{36}", path)
        )
        if (
            headers.getlist("host") != [self.host]
            or headers.getlist("origin") not in ([], [origin])
            or (
                headers.getlist("sec-fetch-site") not in ([], ["same-origin"])
                and not (
                    request.method == "GET" and (path == "/" or document) and "origin" not in headers
                    and headers.getlist("sec-fetch-site") in (
                        ["none"], ["same-site"], ["cross-site"],
                    )
                )
            )
            or "authorization" in headers
            or "transfer-encoding" in headers
            or (request.scope["query_string"] and not document)
            or len(request.scope["query_string"]) > 4096
            or request.scope.get("raw_path", path.encode()) != path.encode()
            or request.scope.get("root_path")
            or any(len(headers.getlist(h)) > 1 for h in (
                "cookie", "x-window", "x-flow", "x-csrf-token", "content-length", "content-type",
            ))
        ):
            return Response(status_code=403)
        addresses = headers.getlist(self.source_header)
        if len(addresses) != 1 or "%" in addresses[0]:
            return Response(status_code=403)
        try:
            address = str(ipaddress.ip_address(addresses[0]))
        except ValueError:
            return Response(status_code=403)
        if document:
            path = "/"
        if self.full and path in READ:
            return Response(status_code=404)
        if request.method == "GET" and path in self.assets:
            return Response(self.assets[path], media_type=(
                "text/css" if path.endswith(".css") else "text/javascript"
            ))
        if request.method == "GET" and path in ASSETS:
            filename, media_type = ASSETS[path]
            asset = (Path(__file__).parent / "web" / filename).read_bytes()
            return Response(asset, media_type=media_type)
        cookie_value = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie_value):
            cookie_value = ""
        browser_id = request.cookies.get(ATTEMPT, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser_id):
            browser_id = ""
        if request.method == "GET" and path == "/access/state":
            async with self.control:
                self.expire()
                self.reserve_flow(address)
                browser_id = browser_id or secrets.token_urlsafe(32)
                challenge = await asyncio.to_thread(self.store.challenge, cookie_value)
                csrf = self.store.csrf(cookie_value, secrets.token_hex(16))
                tab_key = secrets.token_urlsafe(32)
                flow = secrets.token_urlsafe(32)
                self.flows[digest(flow)] = Flow(
                    challenge, digest(tab_key), digest(csrf), digest(cookie_value),
                    digest(browser_id), address, self.monotonic() + LOCK,
                )
                response = JSONResponse({
                    "mode": challenge.mode, "step": challenge.step, "csrf": csrf,
                    "window": tab_key, "flow": flow,
                })
                response.set_cookie(
                    ATTEMPT, browser_id, max_age=LOCK, secure=True, httponly=True,
                    samesite="strict", path="/",
                )
                return response
        if request.method != "POST" or path not in POST:
            return Response(status_code=404)
        if path == "/workspace" and not self.assets:
            return Response(status_code=404)
        csrf = headers.get("x-csrf-token", "")
        if (
            headers.getlist("origin") != [origin]
            or headers.get("content-type") != "application/json"
            or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}", csrf)
            or not hmac.compare_digest(csrf, self.store.csrf(cookie_value, csrf[:32]))
        ):
            return Response(status_code=403)
        size = headers.get("content-length", "")
        limit = 320000 if path == "/workspace" and (self.writer or self.full) else 4096
        if not re.fullmatch("[0-9]{1,6}", size) or int(size) > limit:
            return Response(status_code=413)
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > int(size):
                return Response(status_code=413)
            data.extend(part)
        if len(data) != int(size):
            return Response(status_code=400)
        if path == "/access/step":
            if self.control.locked():
                raise Limited(1)
            async with self.control:
                return await self.advance(request, cookie_value, browser_id, csrf, address, data)
        target = ""
        if path == "/access/revoke":
            target = Revoke.model_validate_json(data).target
            if not re.fullmatch(r"others|[0-9a-f]{24}", target):
                return Response(status_code=400)
        elif path != "/workspace" and json.loads(data) != {}:
            return Response(status_code=400)
        action = None
        if path == "/workspace" and not self.full:
            from .actions import Action
            payload = json.loads(data)
            if (isinstance(payload, dict) and payload.get("method") in ("POST", "PUT")
                    and payload.get("path") != "/brief/feedback/preview"):
                if self.writer is None or not isinstance(self.source, Reader):
                    return Response(status_code=403 if payload.get("code") else 400)
                action = Action.model_validate_json(data)
            elif len(data) > 4096:
                return Response(status_code=413)
        key = digest(headers.get("x-window", ""))
        async with self.control:
            self.expire()
            if path == "/access/logout":
                # Cookie-bound CSRF was checked above. Only this device can be revoked.
                if not cookie_value:
                    return Response(status_code=401)
                await asyncio.to_thread(self.store.logout, cookie_value)
                for other, entry in list(self.windows.items()):
                    if entry.trust.token_digest == digest(cookie_value):
                        self.drop(other)
                return cookie(JSONResponse({"loggedOut": True}), "", 0)
            window = self.windows.get(key)
            if (
                not window or window.trust.token_digest != digest(cookie_value)
                or window.csrf_digest != digest(csrf)
            ):
                return Response(status_code=401)
            if path == "/access/lock":
                self.drop(key)
                return JSONResponse({})
            if target == window.trust.device:
                return Response(status_code=400)
            if window.asleep and path != "/access/resume":
                return Response(status_code=401)
            if path == "/access/resume" and not window.asleep:
                return Response(status_code=401)
            active = path == "/access/active"
            listing = path in ("/access/devices", "/access/revoke")
            rows = await asyncio.to_thread(
                self.store.authorize, window.trust, active=active, listing=listing, revoke=target
            )
            if rows is None or self.monotonic() >= window.until:
                self.drop(key)
                return Response(status_code=401)
            if self.full and not await asyncio.to_thread(self.full.authorized, window):
                self.drop(key)
                return Response(status_code=401)
            if action is not None:
                from .actions import execute
                assert self.writer is not None and isinstance(self.source, Reader)
                if not await asyncio.to_thread(self.store.confirm_action, window.trust, address, action.code):
                    return Response(status_code=403)
            if target:
                for other, entry in list(self.windows.items()):
                    if entry.trust.device == target or (
                        target == "others" and entry.trust.device != window.trust.device
                    ):
                        self.drop(other)
            if listing:
                return JSONResponse({"devices": rows})
            if path == "/access/sleep":
                window.asleep = True
                self.cancel(window)
            if path == "/access/resume":
                window.asleep = False
                window.cancelled = Event()
            if active or path in ("/access/sleep", "/access/resume"):
                window.until = self.monotonic() + LOCK
            if path not in READ and path != "/workspace":
                response = JSONResponse({})
                return cookie(response, cookie_value) if active else response
            task = asyncio.current_task()
            assert task is not None
            window.pending.add(task)
        try:
            stop_at = time.monotonic() + READ_TIMEOUT
            if self.full:
                lifetime = window.cancelled

                def current_window() -> bool:
                    return (
                        self.windows.get(key) is window and not window.asleep
                        and not lifetime.is_set() and self.monotonic() < window.until
                        and self.store.authorize(window.trust) is not None
                        and not lifetime.is_set() and self.monotonic() < window.until
                    )

                return await self.full.call(self.store, window, current_window, address, csrf, data)
            if action is not None:
                assert self.writer is not None and isinstance(self.source, Reader)
                cancelled = window.cancelled
                abandoned = Event()

                def current() -> bool:
                    return (
                        not abandoned.is_set() and not cancelled.is_set() and self.monotonic() < window.until
                        and self.store.authorize(window.trust) is not None and not cancelled.is_set()
                    )

                try:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(execute, self.source, self.writer, action, current), READ_TIMEOUT
                    )
                except (TimeoutError, asyncio.CancelledError):
                    abandoned.set()
                    raise
                async with self.control:
                    if self.windows.get(key) is not window or not await asyncio.to_thread(current):
                        return Response(status_code=401)
                    return JSONResponse(result)
            if path == "/workspace":
                from .workspace import workspace_read
                assert self.source is not None
                page = await asyncio.wait_for(
                    asyncio.to_thread(workspace_read, self.source, data, self.read_limit), READ_TIMEOUT
                )
            else:
                page = await asyncio.wait_for(
                    asyncio.to_thread(self.read_source, cast(Section, path[6:])), READ_TIMEOUT
                )
            async with self.control:
                if (
                    self.windows.get(key) is not window or window.asleep
                    or await asyncio.to_thread(self.store.authorize, window.trust) is None
                    or self.monotonic() >= window.until
                ):
                    return Response(status_code=401)
                response = await asyncio.to_thread(prepare_response, page, path == "/workspace")
                if time.monotonic() >= stop_at:
                    return Response(status_code=503)
                page.check_expiry()
                if self.monotonic() >= window.until:
                    self.drop(key)
                    return Response(status_code=401)
                return response
        except asyncio.CancelledError:
            return Response(status_code=401)
        finally:
            window.pending.discard(task)

    def reserve_flow(self, address: str) -> None:
        initial = {key: flow for key, flow in self.flows.items() if not flow.started}
        local = [key for key, flow in initial.items() if flow.address == address]
        if len(local) >= MAX_INITIAL_PER_SOURCE:
            del self.flows[local[0]]
        elif len(self.flows) >= MAX_FLOWS:
            if not initial:
                raise Limited(5)
            del self.flows[next(iter(initial))]

    async def advance(
        self, request: Request, cookie_value: str, browser_id: str, csrf: str,
        address: str, data: bytearray,
    ) -> Response:
        self.expire()
        key = digest(request.headers.get("x-flow", ""))
        flow = self.flows.get(key)
        if not flow:
            return Response(status_code=409)
        if (
            flow.window_digest != digest(request.headers.get("x-window", ""))
            or flow.csrf_digest != digest(csrf)
            or flow.cookie_digest != digest(cookie_value)
            or flow.browser_digest != digest(browser_id)
        ):
            return Response(status_code=403)
        formats: dict[str, type[Password | Code | Pin]] = {
            "password": Password, "code": Code, "pin": Pin,
        }
        credentials = formats[flow.challenge.step].model_validate_json(data)
        del self.flows[key]
        try:
            result = await asyncio.to_thread(
                self.store.advance, cookie_value, flow.challenge, credentials, address,
                browser(request.headers.get("user-agent", "")),
                expired=lambda: self.monotonic() >= flow.until,
            )
        except Limited:
            self.flows[key] = flow
            raise
        except Stale:
            return Response(status_code=409)
        if result is None:
            flow.failures += 1
            if flow.failures >= 5:
                return Response(status_code=409)
            self.flows[key] = flow
            return Response(status_code=401)
        if isinstance(result, Challenge):
            next_flow = secrets.token_urlsafe(32)
            flow.started = True
            flow.challenge = result
            self.flows[digest(next_flow)] = flow
            return JSONResponse({"step": result.step, "flow": next_flow})
        trust, cookie_value = result
        window = secrets.token_urlsafe(32)
        csrf = self.store.csrf(cookie_value, secrets.token_hex(16))
        while len(self.windows) >= 32:
            self.drop(next(iter(self.windows)))
        entry = Window(trust, digest(csrf), self.monotonic() + LOCK)
        if self.full:
            entry.api_token, entry.epoch = await asyncio.to_thread(self.full.issue)
        self.windows[digest(window)] = entry
        result_data = {"window": window, "csrf": csrf}
        if self.full:
            result_data["workspace"] = "full"
        elif self.assets:
            result_data["workspace"] = "enabled"
        if self.writer:
            result_data["actions"] = "enabled"
        return cookie(JSONResponse(result_data), cookie_value)

    def cancel(self, window: Window) -> None:
        window.cancelled.set()
        for task in tuple(window.pending):
            if task is not asyncio.current_task():
                task.get_loop().call_soon_threadsafe(task.cancel)

    def drop(self, key: str) -> None:
        window = self.windows.pop(key)
        self.cancel(window)
        if self.full:
            self.full.release(window.api_token)

    def expire(self) -> None:
        now = self.monotonic()
        self.flows = {key: flow for key, flow in self.flows.items() if now < flow.until}
        for key, window in list(self.windows.items()):
            if self.monotonic() >= window.until:
                self.drop(key)
