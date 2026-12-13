"""Expose the dedicated reader's QR flow to the authenticated local owner."""

from typing import Protocol, runtime_checkable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from second_brain.auth import Identity, MutationIdentity
from second_brain.telegram.qr_types import QrError, QrPassword, QrStatus

router = APIRouter(prefix="/owner/telegram/qr-login", tags=["telegram"])


@runtime_checkable
class QrDirectory(Protocol):
    def qr_request(self, action: str, payload: dict[str, object]) -> QrStatus: ...


def forward(
    request: Request, response: Response, identity: Identity, action: str,
    *, attempt_id: UUID | None = None, password: QrPassword | None = None,
) -> QrStatus:
    response.headers["Cache-Control"] = "no-store"
    adapter = request.app.state.source_directory
    payload: dict[str, object] = {"workspace_id": str(identity.workspace_id), "session_digest": identity.token_digest}
    if attempt_id is not None:
        payload["attempt_id"] = str(attempt_id)
    if password is not None:
        payload["password"] = password.password.get_secret_value()
    try:
        if not isinstance(adapter, QrDirectory):
            raise QrError(503, "telegram_reader_unavailable")
        return adapter.qr_request(action, payload)
    except QrError as error:
        raise HTTPException(error.status, error.detail(), headers=error.headers()) from None


@router.post("")
def start(request: Request, response: Response, identity: MutationIdentity) -> QrStatus:
    return forward(request, response, identity, "start")


@router.get("/{attempt_id}")
def status(attempt_id: UUID, request: Request, response: Response, identity: MutationIdentity) -> QrStatus:
    return forward(request, response, identity, "status", attempt_id=attempt_id)


@router.post("/{attempt_id}/password")
def password(attempt_id: UUID, body: QrPassword, request: Request, response: Response, identity: MutationIdentity) -> QrStatus:
    return forward(request, response, identity, "password", attempt_id=attempt_id, password=body)


@router.delete("/{attempt_id}")
def cancel(attempt_id: UUID, request: Request, response: Response, identity: MutationIdentity) -> QrStatus:
    return forward(request, response, identity, "cancel", attempt_id=attempt_id)
