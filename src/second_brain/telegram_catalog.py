"""Owner API for browsing and registering Telegram source scopes."""

from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol, runtime_checkable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.db import Db
from second_brain.revocation_journal import Journal, JournalSnapshot
from second_brain.revoke import checked_journal, publication_deleted
from second_brain.settings import Settings
from second_brain.source_access import lock_source, lock_telegram_peer, telegram_scope_id
from second_brain.sources import (
    Action,
    SourceView,
    config,
    insert_source,
    scope_overlaps,
    source_view,
    source_views,
    telegram_scope_revoked,
)
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogPage,
    CatalogRequest,
    CatalogScope,
    CatalogVerification,
    PrivateHistory,
    PrivateHistoryAccess,
    PrivateHistoryRequest,
    TopicsPage,
    TopicsRequest,
    VerifiedCatalog,
)
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.models import CatalogRegistrationReceipt
from second_brain.telegram.normalize import Role, SourceRule, peer_stop_reason

router = APIRouter(prefix="/sources/catalog", tags=["sources"])


@runtime_checkable
class CatalogDirectory(Protocol):
    def catalog_page(self, body: CatalogRequest) -> CatalogPage: ...

    def catalog_topics(self, body: TopicsRequest) -> TopicsPage: ...


@runtime_checkable
class RegistrationDirectory(Protocol):
    def verify_catalog(self, body: CatalogVerification) -> VerifiedCatalog: ...


@runtime_checkable
class PrivateHistoryDirectory(Protocol):
    def private_history(self, body: PrivateHistoryAccess) -> PrivateHistory: ...


class CatalogRegistration(CatalogVerification):
    request_id: UUID


class RegistrationResult(BaseModel):
    source_ids: list[UUID]
    sources: list[SourceView]


def directory(request: Request) -> CatalogDirectory:
    adapter = request.app.state.source_directory
    if not isinstance(adapter, CatalogDirectory):
        raise HTTPException(503, {"code": "telegram_session_unavailable"}, headers={"Cache-Control": "no-store"})
    return adapter


def catalog_result[Page: (CatalogPage, TopicsPage, RegistrationResult, PrivateHistory)](
    fetch: Callable[[], Page], response: Response,
) -> Page:
    response.headers["Cache-Control"] = "no-store"
    try:
        return fetch()
    except CatalogError as exc:
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        raise HTTPException(exc.status, exc.detail(), headers=headers) from None
    except ValidationError:
        raise HTTPException(503, {"code": "telegram_catalog_unavailable"},
                            headers={"Cache-Control": "no-store"}) from None


@router.post("")
def list_catalog(body: CatalogRequest, _: MutationIdentity, request: Request, response: Response) -> CatalogPage:
    return catalog_result(lambda: directory(request).catalog_page(body), response)


@router.post("/topics")
def list_topics(body: TopicsRequest, _: MutationIdentity, request: Request, response: Response) -> TopicsPage:
    return catalog_result(lambda: directory(request).catalog_topics(body), response)


def private_history_context(
    db: Session, settings: Settings, access: PrivateHistoryAccess,
    *, previous: PrivateHistoryRequest | None = None,
) -> tuple[PrivateHistoryRequest, Journal, JournalSnapshot]:
    workspace = access.workspace_id
    if previous is not None:
        lock_owner_session(db, access.session_digest)
        lock_telegram_peer(db, workspace, "supergroup", int(previous.peer_id))
        lock_source(db, workspace, access.source_id)
    if active_owner_session(db, access.session_digest).workspace_id != workspace:
        raise HTTPException(401, "Owner session required")
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    source = source_view(db, workspace, snapshot, access.source_id)
    if source.generation != access.generation:
        raise CatalogError(409, "telegram_topic_changed")
    if not source.private_history or source.topic_id is None or telegram_scope_revoked(
        snapshot, workspace, source.peer_kind, int(source.peer_id), int(source.topic_id),
    ):
        raise CatalogError(409, "telegram_topic_unavailable")
    selected = PrivateHistoryRequest(peer_id=source.peer_id, topic_id=int(source.topic_id))
    if previous is not None and selected != previous:
        raise CatalogError(409, "telegram_topic_changed")
    return selected, journal, snapshot


def visible_history(
    history: PrivateHistory, selected: PrivateHistoryRequest, snapshot: JournalSnapshot,
) -> PrivateHistory:
    peer_id = int(selected.peer_id)
    items = []
    for item in history.items:
        if publication_deleted(snapshot, "supergroup", peer_id, item.id, item.grouped_id):
            continue
        if item.reply_to is not None and publication_deleted(snapshot, "supergroup", peer_id, item.reply_to):
            item = item.model_copy(update={"reply_to": None, "reply_origin": None})
        items.append(item)
    return PrivateHistory(items=items)


@router.post("/private-history/{source_id}")
def read_private_history(
    source_id: UUID, body: Action, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> PrivateHistory:
    settings = config(request)
    access = PrivateHistoryAccess(
        workspace_id=identity.workspace_id, source_id=source_id, generation=body.generation,
        session_digest=identity.token_digest,
    )

    def fetch() -> PrivateHistory:
        adapter = request.app.state.source_directory
        if not isinstance(adapter, PrivateHistoryDirectory):
            raise CatalogError(503, "telegram_reader_unavailable")
        selected, _, _ = private_history_context(db, settings, access)
        db.rollback()
        history = adapter.private_history(access)
        _, journal, snapshot = private_history_context(db, settings, access, previous=selected)
        with journal.guard_epoch(snapshot.epoch):
            return visible_history(history, selected, snapshot)

    return catalog_result(fetch, response)


def verify_selection(selection: list[CatalogScope]) -> None:
    seen: dict[str, set[str | None]] = {}
    for scope in selection:
        if scope.username is None and (scope.peer_kind != "supergroup" or scope.topic_id is None):
            raise CatalogError(422, "private_topic_required", scope=scope)
        topics = seen.setdefault(scope.peer_id, set())
        if scope.topic_id in topics or None in topics or (scope.topic_id is None and topics):
            raise CatalogError(409, "registration_scope_overlaps", scope=scope)
        topics.add(scope.topic_id)


def registration_role(scope: CatalogScope, found: ResolvedSource) -> Role:
    peer = found.peer
    error = CatalogError(409, "registration_scope_unavailable", scope=scope)
    if str(peer.id) != scope.peer_id or peer.kind != scope.peer_kind or peer.copy_protected:
        raise error
    if scope.topic_id is not None and (not peer.forum or not any(str(choice.id) == scope.topic_id for choice in found.topics)):
        raise error
    if scope.username is None:
        if peer.public or peer.username or not peer.forum or found.owner_id is not None or found.start_after is not None:
            raise error
        return Role.COLLECTION
    reason = peer_stop_reason(SourceRule(peer.id, scope.username, Role.FEED, datetime.now(UTC)), peer)
    if reason is not None:
        raise error
    if peer.forum and Role.COLLECTION in found.roles and found.owner_id is not None:
        return Role.COLLECTION
    if Role.FEED not in found.roles:
        raise error
    return Role.FEED


def receipt_result(db: Session, receipt: CatalogRegistrationReceipt, snapshot: JournalSnapshot) -> RegistrationResult:
    sources = source_views(db, receipt.workspace_id, snapshot, source_ids=receipt.source_ids)
    by_id = {source.id: source for source in sources if not source.revoked}
    return RegistrationResult(source_ids=receipt.source_ids, sources=[by_id[key] for key in receipt.source_ids if key in by_id])


def registration_receipt(
    db: Session, request: Request, workspace: UUID, request_id: UUID, *, digest: str | None = None,
) -> RegistrationResult | None:
    receipt = db.get(CatalogRegistrationReceipt, (workspace, request_id))
    if receipt is None:
        return None
    if digest is not None and receipt.request_digest != digest:
        raise CatalogError(409, "registration_request_reused")
    journal, snapshot = checked_journal(db, config(request).revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        return receipt_result(db, receipt, snapshot)


@router.get("/registrations/{request_id}")
def get_registration(request_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> RegistrationResult:
    def read() -> RegistrationResult:
        result = registration_receipt(db, request, identity.workspace_id, request_id)
        if result is None:
            raise CatalogError(404, "registration_receipt_unavailable")
        return result

    return catalog_result(read, response)


@router.post("/registrations", status_code=201)
def register_selection(
    body: CatalogRegistration, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> RegistrationResult:
    def save() -> RegistrationResult:
        workspace = identity.workspace_id
        verification = CatalogVerification(sources=body.sources)
        digest = sha256(verification.model_dump_json().encode()).hexdigest()
        if previous := registration_receipt(db, request, workspace, body.request_id, digest=digest):
            return previous
        db.rollback()
        verify_selection(body.sources)
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
            "key": f"second-brain:catalog-registration:{workspace}:{body.request_id}",
        }).close()
        if previous := registration_receipt(db, request, workspace, body.request_id, digest=digest):
            return previous
        adapter = request.app.state.source_directory
        if not isinstance(adapter, RegistrationDirectory):
            raise CatalogError(503, "telegram_session_unavailable")
        found = adapter.verify_catalog(verification).sources
        if len(found) != len(body.sources):
            raise CatalogError(503, "telegram_catalog_unavailable")
        selection = [(scope, source, registration_role(scope, source), int(scope.topic_id) if scope.topic_id else None)
                     for scope, source in zip(body.sources, found, strict=True)]

        lock_owner_session(db, identity.token_digest)
        active_owner_session(db, identity.token_digest)
        for kind, peer_id in sorted({(scope.peer_kind, source.peer.id) for scope, source, _, _ in selection}):
            lock_telegram_peer(db, workspace, kind, peer_id)
        scopes = [telegram_scope_id(workspace, scope.peer_kind, source.peer.id, topic)
                  for scope, source, _, topic in selection]
        for scope_id in sorted(scopes):
            lock_source(db, workspace, scope_id)
        journal, snapshot = checked_journal(db, config(request).revocations, workspace)
        for scope, source, _, topic in selection:
            if telegram_scope_revoked(snapshot, workspace, scope.peer_kind, source.peer.id, topic):
                raise CatalogError(409, "registration_scope_revoked", scope=scope)
            if scope_overlaps(db, workspace, source.peer.id, topic):
                raise CatalogError(409, "registration_scope_overlaps", scope=scope)
        with journal.guard_epoch(snapshot.epoch):
            receipt = CatalogRegistrationReceipt(
                workspace_id=workspace, request_id=body.request_id, request_digest=digest,
                source_ids=[insert_source(db, workspace, source, role, topic, []) for _, source, role, topic in selection],
            )
            db.add(receipt)
            result = receipt_result(db, receipt, snapshot)
            db.commit()
        return result

    return catalog_result(save, response)
