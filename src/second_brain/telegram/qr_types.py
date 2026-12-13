"""Local owner and reader API contracts for Telegram QR provisioning."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

ReaderState = Literal["unavailable", "missing", "connecting", "ready", "invalid"]
QrState = Literal["starting", "scanning", "password", "verifying", "saved", "expired", "failed", "cancelled"]


class QrOwner(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    workspace_id: UUID
    session_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class QrAttemptRequest(QrOwner):
    attempt_id: UUID


class QrPassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: Annotated[SecretStr, Field(min_length=1, max_length=512)]


class QrPasswordRequest(QrAttemptRequest, QrPassword):
    pass


class QrStatus(BaseModel):
    attempt_id: UUID
    state: QrState
    reader: ReaderState
    expires_at: datetime | None = None
    qr_png: str | None = None
    error: str | None = None
    retry_after: int | None = None


class QrError(Exception):
    def __init__(self, status: int, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after

    def detail(self) -> dict[str, str | int]:
        payload: dict[str, str | int] = {"code": self.code}
        if self.retry_after is not None:
            payload["retry_after"] = self.retry_after
        return payload

    def headers(self) -> dict[str, str]:
        headers = {"Cache-Control": "no-store"}
        if self.retry_after is not None:
            headers["Retry-After"] = str(self.retry_after)
        return headers
