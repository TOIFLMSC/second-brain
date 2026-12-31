"""Loopback transport between the owner API and the Telegram reader."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import TypeAdapter

from second_brain.backup import read_key
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogPage,
    CatalogRequest,
    CatalogScope,
    CatalogVerification,
    PrivateHistory,
    PrivateHistoryAccess,
    TopicsPage,
    TopicsRequest,
    VerifiedCatalog,
)
from second_brain.telegram.directory import DirectoryError, ResolvedSource
from second_brain.telegram.qr_types import QrError, QrStatus

KEY_HEADER = "X-Second-Brain-Reader-Key"
SOURCE = TypeAdapter(ResolvedSource)


@dataclass(frozen=True)
class Bridge:
    port: int
    key: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Bridge | None":
        port = os.environ.get("SECOND_BRAIN_TELEGRAM_BRIDGE_PORT") or None
        key_path = os.environ.get("SECOND_BRAIN_TELEGRAM_BRIDGE_KEY_FILE") or None
        if port is None and key_path is None:
            return None
        if port is None or not key_path or not 1 <= int(port) <= 65535:
            raise ValueError("Invalid Telegram bridge configuration")
        path = Path(key_path)
        if not path.is_absolute():
            raise ValueError("The Telegram bridge key path must be absolute")
        return cls(int(port), read_key(path).hex())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class RemoteDirectory:
    def __init__(self, bridge: Bridge, *, transport: httpx.BaseTransport | None = None) -> None:
        self.bridge = bridge
        self.transport = transport

    def post(self, endpoint: str, payload: dict[str, object], *, timeout: float = 140) -> tuple[int, dict[str, Any]]:
        with httpx.Client(
            base_url=self.bridge.url, transport=self.transport, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(timeout, connect=2), headers={KEY_HEADER: self.bridge.key},
        ) as client:
            response = client.post(endpoint, json=payload)
        result = response.json()
        if not isinstance(result, dict):
            raise TypeError("Invalid Telegram bridge response")
        return response.status_code, result

    def resolve(self, username: str, *, topic_id: int | None = None) -> ResolvedSource:
        payload: dict[str, object] = {"username": username}
        if topic_id is not None:
            payload["topic_id"] = topic_id
        try:
            status, result = self.post("/resolve", payload)
            if status == 200:
                return SOURCE.validate_python(result)
            match result.get("reason"):
                case "not_public":
                    raise DirectoryError("not_public")
                case "session_expired":
                    raise DirectoryError("session_expired")
                case "rate_limited":
                    raise DirectoryError("rate_limited")
        except (httpx.HTTPError, TypeError, ValueError):
            pass
        raise DirectoryError("unavailable")

    def catalog_page(self, body: CatalogRequest) -> CatalogPage:
        return CatalogPage.model_validate(self.catalog_post("/catalog", body.model_dump(exclude_none=True)))

    def catalog_topics(self, body: TopicsRequest) -> TopicsPage:
        return TopicsPage.model_validate(self.catalog_post("/catalog/topics", body.model_dump(exclude_none=True)))

    def verify_catalog(self, body: CatalogVerification) -> VerifiedCatalog:
        return VerifiedCatalog.model_validate(self.catalog_post("/catalog/verify", body.model_dump(), scopes=body.sources))

    def private_history(self, body: PrivateHistoryAccess) -> PrivateHistory:
        return PrivateHistory.model_validate(self.catalog_post("/catalog/private-history", body.model_dump(mode="json")))

    def catalog_post(
        self, endpoint: str, payload: dict[str, object], *, scopes: list[CatalogScope] | None = None,
    ) -> dict[str, Any]:
        try:
            status, result = self.post(endpoint, payload)
        except (httpx.HTTPError, TypeError, ValueError):
            raise CatalogError(503, "telegram_reader_unavailable") from None
        if status == 200:
            return result
        detail = result.get("detail")
        if status == 429 and isinstance(detail, dict):
            retry = detail.get("retry_after")
            if type(retry) is int and retry > 0:
                raise CatalogError(429, "telegram_rate_limited", retry_after=retry)
        if status == 409 and isinstance(detail, dict):
            if detail.get("code") in ("telegram_topic_changed", "telegram_topic_unavailable"):
                raise CatalogError(409, detail["code"])
            if detail.get("code") == "stale_catalog_cursor":
                raise CatalogError(409, "stale_catalog_cursor")
            if detail.get("code") == "registration_scope_unavailable":
                scope = next((scope for scope in (scopes or []) if (scope.peer_id, scope.peer_kind, scope.topic_id) == (
                    detail.get("peer_id"), detail.get("peer_kind"), detail.get("topic_id"),
                )), None)
                raise CatalogError(409, "registration_scope_unavailable", scope=scope)
        if status == 404 and isinstance(detail, dict) and detail.get("code") == "telegram_catalog_source_unavailable":
            raise CatalogError(404, "telegram_catalog_source_unavailable")
        if status == 404 and isinstance(detail, dict) and detail.get("code") == "telegram_topic_unavailable":
            raise CatalogError(404, "telegram_topic_unavailable")
        if status == 404 and isinstance(detail, dict) and detail.get("code") == "telegram_topic_lookup_incomplete":
            raise CatalogError(404, "telegram_topic_lookup_incomplete")
        if status == 503 and isinstance(detail, dict):
            code = detail.get("code")
            if code in ("telegram_session_unavailable", "telegram_session_missing", "telegram_session_invalid",
                        "telegram_reader_connecting", "telegram_reader_unavailable"):
                raise CatalogError(503, code)
        raise CatalogError(503, "telegram_catalog_unavailable")

    def qr_request(self, action: str, payload: dict[str, object]) -> QrStatus:
        try:
            status, result = self.post(f"/auth/qr/{action}", payload, timeout=18 if action == "cancel" else 6)
            if status == 200:
                return QrStatus.model_validate(result)
        except (httpx.HTTPError, TypeError, ValueError):
            raise QrError(503, "telegram_reader_unavailable") from None
        detail = result.get("detail")
        if status in (404, 409, 429, 503) and isinstance(detail, dict):
            code = detail.get("code")
            if isinstance(code, str) and code.startswith("telegram_") and len(code) < 70:
                delay = detail.get("retry_after")
                raise QrError(status, code, retry_after=delay if type(delay) is int and delay > 0 else None)
        raise QrError(503, "telegram_reader_unavailable")

    def reconcile_registered(self, workspace_id: UUID, source_id: UUID, generation: int) -> dict[str, Any]:
        try:
            status, result = self.post("/reconcile", {
                "workspace_id": str(workspace_id), "source_id": str(source_id), "generation": generation,
            })
        except (httpx.HTTPError, TypeError, ValueError):
            raise HTTPException(503, "Telegram reader unavailable") from None
        if status == 200:
            return result
        if status in (404, 409) and isinstance(detail := result.get("detail"), str):
            raise HTTPException(status, detail)
        raise HTTPException(503, "Telegram reader unavailable")
