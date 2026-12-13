"""Owner controls for exact public RSS subscriptions."""

import base64
import binascii
import hmac
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.policy import AccessMode
from second_brain.retention_access import operational_expired
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal, is_revoked
from second_brain.rss_fetch import feed_address
from second_brain.rss_models import RssSubscription
from second_brain.rss_reader import READ_EVERY, PollMode, bound_mode, pause_feed, poll_feed
from second_brain.source_access import lock_source

router = APIRouter(prefix="/rss/sources")
PROOF_LIFETIME = timedelta(minutes=5)


class AddressInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    address: Annotated[str, Field(min_length=1, max_length=2048)]


class RegisterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proof: Annotated[str, Field(min_length=1, max_length=6000)]
    mode: PollMode


class PauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool
    generation: Annotated[int, Field(gt=0)]


class VerifiedAddress(BaseModel):
    address: str
    name: str
    checked_at: AwareDatetime
    epoch: int


class RssSourceView(BaseModel):
    id: UUID
    name: str | None
    address: str | None
    mode: AccessMode
    state: str
    paused: bool
    revoked: bool
    generation: int
    first_success: datetime | None
    last_success: datetime | None
    last_attempt: datetime | None
    checking: bool


class AddressPreview(BaseModel):
    address: str
    name: str
    domain: str
    example: str | None = None
    proof: str | None = None
    existing: RssSourceView | None = None
    interval_minutes: int = READ_EVERY // timedelta(minutes=1)


def journal_config(request: Request) -> JournalConfig:
    config = settings_for(request).revocations
    if config is None:
        raise HTTPException(503, "RSS requires the local revocation journal")
    return config


def address_key(address: str) -> str:
    return sha256(address.encode()).hexdigest()


def existing_source(db: Session, workspace: UUID, address: str) -> RssSubscription | None:
    return db.scalar(select(RssSubscription).where(
        RssSubscription.workspace_id == workspace, RssSubscription.address_key == address_key(address),
        RssSubscription.address == address,
    ).execution_options(populate_existing=True))


def encode_proof(verified: VerifiedAddress, secret: str) -> str:
    document = base64.urlsafe_b64encode(verified.model_dump_json().encode())
    signature = hmac.digest(secret.encode(), b"rss-preview:" + document, "sha256")
    return document.decode() + "." + signature.hex()


def decode_proof(proof: str, secret: str, now: datetime) -> VerifiedAddress:
    try:
        document, signature = proof.split(".", 1)
        expected = hmac.digest(secret.encode(), b"rss-preview:" + document.encode(), "sha256").hex()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise ValueError("Invalid RSS preview signature")
        verified = VerifiedAddress.model_validate_json(base64.urlsafe_b64decode(document))
        if not now - PROOF_LIFETIME < verified.checked_at <= now or feed_address(verified.address) != verified.address:
            raise ValueError("Invalid RSS preview age or address")
        return verified
    except (ValueError, ValidationError, binascii.Error):
        raise HTTPException(409, "Check the RSS address again before connecting") from None


def view_source(db: Session, snapshot: JournalSnapshot, row: RssSubscription, now: datetime) -> RssSourceView:
    revoked = row.address is None or is_revoked(snapshot, row.source_id)
    mode = bound_mode(db, snapshot, row, now)

    def retained(time: datetime | None) -> datetime | None:
        return time if mode != AccessMode.DENY and time is not None and not operational_expired(snapshot, time, now=now) else None

    return RssSourceView(
        id=row.source_id, name=None if revoked else row.name, address=None if revoked else row.address,
        mode=mode, state="revoked" if revoked else "unavailable" if mode == AccessMode.DENY
        else "redirect" if row.redirect_blocked and not row.paused else row.state,
        paused=row.paused or revoked, revoked=revoked, generation=row.generation,
        first_success=retained(row.first_success), last_success=retained(row.last_success),
        last_attempt=retained(row.last_attempt),
        checking=mode != AccessMode.DENY and row.lease_until is not None and row.lease_until > now,
    )


def get_row(db: Session, workspace: UUID, source: UUID) -> RssSubscription:
    row = db.get(RssSubscription, (workspace, source), populate_existing=True)
    if row is None:
        raise HTTPException(404, "RSS source unavailable")
    return row


@router.get("")
def rss_sources(db: Db, identity: OwnerIdentity, request: Request, response: Response) -> list[RssSourceView]:
    workspace = identity.workspace_id
    sources = list(db.scalars(select(RssSubscription.source_id).where(
        RssSubscription.workspace_id == workspace,
    ).order_by(RssSubscription.source_id)))
    for source in sources:
        lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, journal_config(request), workspace)
    with journal.guard_epoch(snapshot.epoch):
        now = datetime.now(UTC)
        active_owner_session(db, identity.token_digest)
        response.headers["Cache-Control"] = "no-store"
        return sorted((view_source(db, snapshot, get_row(db, workspace, source), now) for source in sources),
                      key=lambda item: (item.revoked, (item.name or "").casefold(), item.id))


@router.post("/check")
def check_address(body: AddressInput, db: Db, identity: MutationIdentity, request: Request, response: Response) -> AddressPreview:
    address = feed_address(body.address)
    if address is None:
        raise HTTPException(422, {"code": "invalid_address"})
    workspace, config = identity.workspace_id, journal_config(request)
    journal, snapshot = checked_journal(db, config, workspace)
    domain = urlsplit(address).hostname or ""
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        previous = existing_source(db, workspace, address)
        if previous is not None and not is_revoked(snapshot, previous.source_id):
            response.headers["Cache-Control"] = "no-store"
            return AddressPreview(address=address, name=previous.name or domain, domain=domain,
                                  existing=view_source(db, snapshot, previous, datetime.now(UTC)))
    db.rollback()

    def allowed() -> bool:
        try:
            active_owner_session(db, identity.token_digest)
            with journal.guard_epoch(snapshot.epoch):
                return True
        except HTTPException:
            return False
        finally:
            db.rollback()

    result = request.app.state.rss_fetcher.read(address, allowed)
    if result.outcome != "read" or result.feed is None:
        code = {"invalid": "invalid_feed", "redirect": "redirect", "stopped": "preview_expired"}.get(result.outcome, "unavailable")
        status = 409 if result.outcome in ("redirect", "stopped") else 422 if result.outcome == "invalid" else 503
        raise HTTPException(status, {"code": code})
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        verified = VerifiedAddress(address=address, name=result.feed.title, checked_at=datetime.now(UTC), epoch=snapshot.epoch)
        response.headers["Cache-Control"] = "no-store"
        return AddressPreview(address=address, name=verified.name, domain=domain, proof=encode_proof(verified, identity.token_digest),
                              example=result.feed.items[0].title if result.feed.items else None)


@router.post("", status_code=201)
def register_rss(body: RegisterInput, db: Db, identity: MutationIdentity, request: Request, response: Response) -> RssSourceView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    verified = decode_proof(body.proof, identity.token_digest, datetime.now(UTC))
    lock_source(db, workspace, uuid5(workspace, "rss-address:" + address_key(verified.address)))
    journal, snapshot = checked_journal(db, journal_config(request), workspace)
    if verified.epoch != snapshot.epoch:
        raise HTTPException(409, {"code": "preview_expired"})
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        now = datetime.now(UTC)
        if now >= verified.checked_at + PROOF_LIFETIME:
            raise HTTPException(409, {"code": "preview_expired"})
        existing = existing_source(db, workspace, verified.address)
        if existing is not None:
            if is_revoked(snapshot, existing.source_id):
                raise HTTPException(409, {"code": "preview_expired"})
            if existing.mode != body.mode:
                raise HTTPException(409, {"code": "source_exists"})
            response.status_code = 200
            row = existing
        else:
            source = uuid4()
            db.execute(text("SELECT register_rss_source(:workspace, :source, :policy, :key, :address, :name, :mode, :now)"), {
                "workspace": workspace, "source": source, "policy": uuid4(), "key": address_key(verified.address),
                "address": verified.address, "name": verified.name, "mode": body.mode, "now": now,
            }).close()
            row = get_row(db, workspace, source)
        result = view_source(db, snapshot, row, now)
        db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/{source}")
def rss_detail(source: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> RssSourceView:
    workspace = identity.workspace_id
    lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, journal_config(request), workspace)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        response.headers["Cache-Control"] = "no-store"
        return view_source(db, snapshot, get_row(db, workspace, source), datetime.now(UTC))


@router.post("/{source}/pause")
def rss_pause(source: UUID, body: PauseInput, db: Db, identity: MutationIdentity,
              request: Request, response: Response) -> RssSourceView:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_source(db, workspace, source)
    journal, snapshot = checked_journal(db, journal_config(request), workspace)
    now = datetime.now(UTC)
    row = get_row(db, workspace, source)
    if bound_mode(db, snapshot, row, now) == AccessMode.DENY:
        raise HTTPException(404, "RSS source unavailable")
    if row.generation != body.generation:
        raise HTTPException(409, {"code": "source_changed"})
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        pause_feed(row, body.paused, now)
        result = view_source(db, snapshot, row, now)
        db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/{source}/poll")
def rss_poll(source: UUID, db: Db, identity: MutationIdentity, request: Request, response: Response) -> RssSourceView:
    db.rollback()
    outcome = poll_feed(request.app.state.session_factory, journal_config(request), request.app.state.rss_fetcher,
                        identity.workspace_id, source, manual=True, owner_token=identity.token_digest)
    if outcome == "not_available":
        raise HTTPException(409, {"code": "source_unavailable"})
    if outcome != "checked":
        raise HTTPException(409, {"code": outcome})
    return rss_detail(source, db, identity, request, response)
