"""Run the original client against the local app, behind a verified window."""
import asyncio
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from second_brain.auth import (
    COOKIE,
    active_owner_session,
    csrf_for,
    digest,
    issue_session,
    lock_owner_session,
)
from second_brain.db import Owner, OwnerSession
from second_brain.revoke import checked_journal

from .profile import RemoteOwner
from .protection import Store
from .server import Window

ID = r"[a-f0-9-]{36}"
DAY = r"\d{4}-\d{2}-\d{2}"
ROUTES = (
    ("GET", "/session", ""),
    ("GET", "/projects/codex", ""),
    ("POST", "/projects/codex", ""),
    ("GET", "/projects", ""),
    ("POST", "/projects", ""),
    ("PUT", f"/projects/{ID}", ""),
    ("POST", f"/projects/{ID}/(?:confirm|archive|restore)", ""),
    ("GET", "/inbox", "project_id limit cursor"),
    ("GET", "/telegram-batches", "project_id"),
    ("GET", f"/telegram-batches/{ID}/{ID}", "version"),
    ("GET", f"/telegram-batches/{ID}/{ID}/history", "limit"),
    ("GET", f"/telegram-batches/{ID}/{ID}/analysis(?:/status)?", "version"),
    ("GET", f"/telegram-batches/{ID}/operations/{ID}", ""),
    ("POST", f"/telegram-batches/{ID}/(?:sync|preview|operations)", ""),
    ("POST", f"/telegram-batches/{ID}/{ID}/(?:analysis|handoff)", ""),
    ("GET", f"/inbox/captures/{ID}", ""),
    ("POST", "/inbox/captures", ""),
    ("POST", f"/inbox/captures/{ID}/retry", ""),
    ("GET", f"/api/ideas/{ID}", "version"),
    ("GET", f"/evidence/{ID}/{ID}", "as_of"),
    ("GET", "/decisions", "q date as_of"),
    ("GET", f"/decisions/{ID}", ""),
    ("POST", "/decisions", ""),
    ("POST", "/handoffs", ""),
    ("GET", "/owner/telegram/connection", ""),
    ("POST", "/owner/telegram/qr-login", ""),
    ("GET", f"/owner/telegram/qr-login/{ID}", ""),
    ("POST", f"/owner/telegram/qr-login/{ID}/password", ""),
    ("DELETE", f"/owner/telegram/qr-login/{ID}", ""),
    ("GET", "/owner/telegram/delivery-status", ""),
    ("GET", "/owner/telegram/card-code", "code"),
    ("POST", "/owner/telegram/connection(?:/confirm)?", ""),
    ("DELETE", "/owner/telegram/connection", ""),
    ("POST", "/sources/check", ""),
    ("POST", "/sources", ""),
    ("POST", f"/sources/{ID}/(?:settings|recheck|coverage|revoke)", ""),
    ("POST", "/rss/sources(?:/check)?", ""),
    ("POST", f"/rss/sources/{ID}/poll", ""),
    ("POST", "/sources/catalog(?:/topics|/registrations)?", ""),
    ("GET", f"/sources/catalog/registrations/{ID}", ""),
    ("POST", f"/sources/catalog/private-history/{ID}", ""),
    ("GET", f"/telegram-topic-watch/{ID}", ""),
    ("POST", f"/telegram-topic-watch/{ID}/[0-9]+/review", ""),
    ("GET", "/sources", ""),
    ("GET", f"/sources/{ID}(?:/preview)?", ""),
    ("GET", f"/rss/sources(?:/{ID})?", ""),
    ("POST", f"/(?:rss/)?sources/{ID}/pause", ""),
    ("GET", "/research", "id project state kind q page kanban"),
    ("GET", "/research/usage", "source anchor page"),
    ("GET", "/research/settings", ""),
    ("POST", "/research/settings", ""),
    ("POST", f"/research/{ID}/decision", ""),
    ("GET", f"/research/{ID}/media", "source asset thumbnail"),
    ("POST", "/brief/links", ""),
    ("GET", "/brief", "day timezone project_id source_id limit cursor selected_as_of event_id idea_id version"),
    ("GET", f"/brief/comparisons/{DAY}(?:/window|/observations)?", ""),
    ("GET", f"/brief/comparisons/report/{DAY}", "start"),
    ("POST", f"/brief/comparisons/{DAY}(?:/window|/vote|/observations)?", ""),
    ("GET", "/brief/feedback", "limit before"),
    ("GET", f"/brief/feedback/{ID}", ""),
    ("POST", "/brief/feedback/preview", ""),
    ("POST", "/brief/feedback(?:/undo)?", ""),
    ("GET", "/brief/schedule", "preview_time"),
    ("GET", f"/brief/schedule/actions/{ID}", ""),
    ("POST", "/brief/schedule/actions", ""),
    ("GET", f"/brief/grouping/{ID}", "project_id"),
    ("GET", f"/brief/grouping/receipts/{ID}", ""),
    ("GET", "/brief/grouping/receipts/history", "limit before"),
    ("POST", "/brief/grouping/preview", ""),
    ("POST", "/brief/grouping(?:/undo)?", ""),
)

READ_POST = {
    "/brief/feedback/preview", "/brief/grouping/preview", "/handoffs", "/sources/check",
    "/rss/sources/check", "/sources/catalog", "/sources/catalog/topics",
}
ERRORS = {
    "project_archived", "passport_unconfirmed", "stale_passport", "stale_proposal", "stale_evidence",
    "stale_draft", "capture_not_retryable", "manual_source_unavailable",
    "telegram_session_missing", "telegram_session_invalid", "telegram_session_unavailable",
    "telegram_reader_unavailable", "telegram_reader_connecting", "telegram_rate_limited",
    "telegram_qr_password_invalid", "telegram_qr_session_exists", "telegram_qr_in_progress",
    "telegram_qr_user_required", "telegram_qr_attempt_unavailable", "telegram_catalog_unavailable",
    "registration_scope_unavailable", "private_topic_required", "registration_receipt_unavailable",
    "analysis_not_started", "stale_batch", "insufficient_evidence",
}


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    method: str
    path: str = Field(max_length=4096)
    body: dict | None = None
    code: str = Field(default="", max_length=6)
    byte_range: str = Field(default="", max_length=96)

    def permitted(self) -> bool:
        url = urlsplit(self.path)
        if (url.netloc or url.scheme or url.fragment or not self.path.startswith("/")
                or self.path != url.geturl() or not self.path.isascii()
                or any(ord(c) < 33 for c in self.path)):
            return False
        fields = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
        keys = {k for k, _ in fields}
        if len(fields) != len(keys) or (self.method == "GET" and (self.body is not None or self.code)):
            return False
        for method, path, query in ROUTES:
            if self.method == method and re.fullmatch(path, url.path) and keys <= set(query.split()):
                return not self.byte_range or (
                    url.path.endswith("/media") and "asset" in keys
                    and re.fullmatch(r"bytes=\d+-\d*", self.byte_range) is not None
                )
        return False


class FullClient:
    def __init__(self, api: FastAPI, dist: Path):
        self.api = api
        self.assets = {}
        html = (dist / "index.html").read_text("utf8")
        for extension in ("js", "css"):
            name, = re.findall(r'/assets/index-[\w-]+\.' + extension + r'(?=")', html)
            self.assets[name] = (dist / name[1:]).read_bytes()
        self.assets["/media-worker.js"] = (Path(__file__).parent / "web/media-worker.js").read_bytes()

    def issue(self) -> tuple[str, int]:
        with self.api.state.session_factory() as db:
            owner = db.get(Owner, 1)
            if owner is None:
                raise ValueError("No owner")
            _, snapshot = checked_journal(db, self.api.state.settings.revocations, owner.workspace_id)
            return issue_session(db, owner.workspace_id, remote=True), snapshot.epoch

    def authorized(self, window: Window) -> bool:
        try:
            with self.api.state.session_factory() as db:
                workspace = active_owner_session(db, digest(window.api_token)).workspace_id
                _, snapshot = checked_journal(db, self.api.state.settings.revocations, workspace)
                return snapshot.epoch == window.epoch
        except Exception:  # noqa: BLE001 - unavailable session or journal closes the window
            return False

    def release(self, token: str) -> None:
        def remove() -> None:
            with self.api.state.session_factory.begin() as db:
                lock_owner_session(db, digest(token))
                row = db.get(OwnerSession, digest(token))
                if row:
                    db.delete(row)

        asyncio.get_running_loop().run_in_executor(None, remove)

    async def call(self, store: Store, window: Window, current: Callable[[], bool],
                   address: str, csrf: str, data: bytearray) -> Response:
        op = Operation.model_validate_json(data)
        if not op.permitted():
            return Response(status_code=403)
        read = (op.method == "GET" or op.path in READ_POST or op.path.startswith("/sources/catalog/private-history/")
                or op.path.startswith("/telegram-batches/") and op.path.endswith(("/preview", "/handoff")))
        if not read and not await asyncio.to_thread(
            store.confirm_action, window.trust, address, op.code
        ):
            return Response(status_code=403)

        remote = RemoteOwner(window.api_token, current)

        async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
            scope["state"] = {"remote_owner": remote}
            await self.api(scope, receive, send)

        headers = {"X-CSRF-Token": csrf_for(window.api_token)}
        if op.byte_range:
            headers["Range"] = op.byte_range
        path = op.path.removeprefix("/api") if op.path.startswith("/api/ideas/") else op.path
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dispatch), base_url="http://localhost",
            cookies={COOKIE: window.api_token}, trust_env=False,
        ) as client:
            result = await client.request(op.method, path, headers=headers, json=op.body)
        if not await asyncio.to_thread(current):
            return Response(status_code=401)
        if op.method == "POST" and path.endswith("/revoke") and result.status_code == 200:
            # The source revocation itself advances the journal. Return its receipt only.
            receipt = result.json()
            return JSONResponse({k: receipt[k] for k in ("receipt_id", "epoch", "postgres", "external_copies")})
        if not await asyncio.to_thread(self.authorized, window):
            return Response(status_code=401)
        if result.status_code >= 400:
            if result.status_code in (400, 404, 409, 429, 503) and result.headers.get("content-type") == "application/json":
                detail = result.json().get("detail")
                if isinstance(detail, dict) and detail.get("code") in ERRORS:
                    safe = {"code": detail["code"]}
                    if isinstance(detail.get("current_version"), int):
                        safe["current_version"] = detail["current_version"]
                    if type(detail.get("retry_after")) is int and 0 < detail["retry_after"] <= 86400:
                        safe["retry_after"] = detail["retry_after"]
                    return JSONResponse({"detail": safe}, status_code=result.status_code)
            return Response(status_code=result.status_code, headers={
                k: v for k, v in result.headers.items() if k in ("accept-ranges", "content-range")
            })
        if path == "/session":
            return JSONResponse({"csrf_token": csrf, "assets": list(self.assets)[:2]})
        if len(result.content) > 20 * 1024 * 1024 or window.api_token.encode() in result.content:
            return Response(status_code=503)
        if headers["X-CSRF-Token"].encode() in result.content:
            return Response(status_code=503)
        outgoing = {
            k: v for k, v in result.headers.items()
            if k in ("content-type", "accept-ranges", "content-range", "x-second-brain-access-until")
        }
        expiry = outgoing.get("x-second-brain-access-until")
        if expiry:
            remote.until = min(remote.until, datetime.fromisoformat(expiry))
        if remote.until <= datetime.now(UTC):
            return Response(status_code=401)
        outgoing["x-second-brain-access-until"] = remote.until.isoformat()
        return Response(result.content, status_code=result.status_code, headers=outgoing)
