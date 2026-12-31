import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.db import Db, Owner, OwnerSession
from second_brain.settings import Settings

router = APIRouter()
COOKIE = "sb_session"
SESSION_SECONDS = 12 * 60 * 60


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    passphrase: str = Field(min_length=1, max_length=128)


class BootstrapBody(LoginBody):
    token: str = Field(min_length=1, max_length=256)
    passphrase: str = Field(min_length=14, max_length=128)


@dataclass(frozen=True)
class Identity:
    workspace_id: UUID
    token_digest: str
    csrf_token: str


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def csrf_for(session_token: str) -> str:
    return hmac.digest(session_token.encode("utf-8"), b"second-brain-csrf", "sha256").hex()


def hash_passphrase(passphrase: str, salt: bytes) -> str:
    value = hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=2**15, r=8, p=3,
        maxmem=64 * 1024**2, dklen=32,
    )
    return f"{salt.hex()}:{value.hex()}"


def active_owner_session(db: Session, token_digest: str) -> OwnerSession:
    owner_session = db.get(OwnerSession, token_digest, populate_existing=True)
    if owner_session is None or owner_session.expires_at <= datetime.now(UTC):
        raise HTTPException(401, "Owner session required")
    return owner_session


def lock_owner_session(db: Session, token_digest: str) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:owner-session:{token_digest}"},
    ).close()


def session_identity(
    db: Db, session_token: Annotated[str | None, Cookie(alias=COOKIE)] = None
) -> Identity:
    if not session_token:
        raise HTTPException(401, "Owner session required")
    if session_token.startswith("window-") and not db.info.get("remote_owner"):
        raise HTTPException(401, "Owner session required")
    token_digest = digest(session_token)
    owner_session = active_owner_session(db, token_digest)
    return Identity(owner_session.workspace_id, token_digest, csrf_for(session_token))


OwnerIdentity = Annotated[Identity, Depends(session_identity)]


def check_csrf(
    identity: OwnerIdentity,
    csrf_token: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
) -> Identity:
    if not csrf_token or not hmac.compare_digest(csrf_token.encode(), identity.csrf_token.encode()):
        raise HTTPException(403, "CSRF token required")
    return identity


MutationIdentity = Annotated[Identity, Depends(check_csrf)]


def issue_session(db: Session, workspace_id: UUID, *, remote: bool = False) -> str:
    session_key = ("window-" if remote else "") + secrets.token_urlsafe(32)
    db.add(OwnerSession(
        token_digest=digest(session_key), workspace_id=workspace_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=SESSION_SECONDS),
    ))
    db.commit()
    return session_key


def new_session(db: Db, response: Response, request: Request, workspace_id: UUID) -> dict[str, str]:
    settings = cast(Settings, request.app.state.settings)
    session_key = issue_session(db, workspace_id)
    response.set_cookie(
        COOKIE, session_key, max_age=SESSION_SECONDS, httponly=True,
        samesite="strict", secure=settings.secure_cookies,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"csrf_token": csrf_for(session_key)}


@router.post("/owner/bootstrap", status_code=201)
def bootstrap(body: BootstrapBody, db: Db, request: Request, response: Response) -> dict[str, str]:
    settings = cast(Settings, request.app.state.settings)
    if not settings.bootstrap_token or not hmac.compare_digest(
        body.token.encode(), settings.bootstrap_token.encode()
    ):
        raise HTTPException(403, "Owner bootstrap unavailable")
    workspace_id = uuid4()
    claimed = db.scalar(
        insert(Owner).values(
            id=1, workspace_id=workspace_id,
            password_hash=hash_passphrase(body.passphrase, secrets.token_bytes(16)),
        ).on_conflict_do_nothing(index_elements=["id"]).returning(Owner.id)
    )
    if claimed is None:
        raise HTTPException(409, "Owner already configured")
    return new_session(db, response, request, workspace_id)


@router.post("/session", status_code=201)
def login(body: LoginBody, db: Db, request: Request, response: Response) -> dict[str, str]:
    owner = db.get(Owner, 1)
    if owner is None:
        raise HTTPException(401, "Invalid owner credentials")
    salt = bytes.fromhex(owner.password_hash.partition(":")[0])
    calculated = hash_passphrase(body.passphrase, salt)
    if not hmac.compare_digest(calculated, owner.password_hash):
        raise HTTPException(401, "Invalid owner credentials")
    return new_session(db, response, request, owner.workspace_id)


@router.get("/session")
def read_session(identity: OwnerIdentity, response: Response) -> dict[str, str]:
    response.headers["Cache-Control"] = "no-store"
    return {"csrf_token": identity.csrf_token}


@router.delete("/session", status_code=204)
def logout(db: Db, identity: MutationIdentity) -> Response:
    lock_owner_session(db, identity.token_digest)
    current = db.get(OwnerSession, identity.token_digest, populate_existing=True)
    if current is not None:
        db.delete(current)
        db.commit()
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE, httponly=True, samesite="strict")
    return response
