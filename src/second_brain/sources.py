"""Owner API for selected Telegram sources and their confirmed coverage."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, literal, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import (
    AlbumAttempt,
    Capture,
    Cursor,
    Grant,
    PilotSourceGrant,
    Revision,
    Source,
)
from second_brain.db import Db
from second_brain.policy import AccessMode, CaptureScope, SourceGrant, admit
from second_brain.retention_access import positions_after, retention_observed, retention_visible
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, is_revoked
from second_brain.settings import Settings
from second_brain.source_access import (
    load_grant,
    load_telegram_intake_grant,
    lock_source,
    lock_telegram_peer,
    telegram_scope_id,
)
from second_brain.telegram.album_store import probe_key, saturated_albums
from second_brain.telegram.coverage import Coverage, VerifiedRange
from second_brain.telegram.directory import (
    MAX_TOPIC_ID,
    AlbumDirectory,
    DirectoryError,
    RegisteredDirectory,
    ResolvedSource,
    SourceDirectory,
    access_reason,
)
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.normalize import (
    PeerKind,
    Role,
    SourceRule,
    peer_stop_reason,
    public_handle,
)
from second_brain.telegram.reader import CoverageChanged, ReadBatch, read_batch

router = APIRouter(prefix="/sources", tags=["sources"])


def canonical_id(value: str) -> str:
    if int(value) > 2**63 - 1:
        raise ValueError("Invalid Telegram identifier")
    return value


TelegramId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(canonical_id)]


def canonical_topic_id(value: str) -> str:
    if int(value) > MAX_TOPIC_ID:
        raise ValueError("Invalid Telegram topic identifier")
    return value


TelegramTopicId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$"), AfterValidator(canonical_topic_id)]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=1, le=2**31 - 1, strict=True)


class PauseAction(Action):
    paused: bool = Field(strict=True)


class ScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic_id: TelegramTopicId | None
    allowed_author_ids: list[TelegramId] = Field(max_length=50)


class ScopeAction(Action, ScopeInput):
    pass


class AddressInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    address: str = Field(min_length=1, max_length=180)


class Registration(AddressInput, ScopeInput):
    expected_peer_id: TelegramId
    expected_peer_kind: PeerKind
    role: Role


class ChoiceView(BaseModel):
    id: str
    name: str


class ResolvedView(BaseModel):
    name: str
    username: str
    peer_id: str
    peer_kind: PeerKind
    forum: bool
    allowed_roles: tuple[Role, ...]
    topics: list[ChoiceView]
    authors: list[ChoiceView]


class CoverageView(BaseModel):
    through: str
    highest_seen: str
    gap_after: str | None
    gap_through: str | None
    checked_at: datetime | None


class SourceView(BaseModel):
    id: UUID
    name: str
    username: str | None
    public: bool
    peer_id: str
    peer_kind: PeerKind
    forum: bool
    role: Role
    topic_id: str | None
    allowed_author_ids: list[str]
    since: datetime
    paused: bool
    blocked_reason: str | None
    mode: AccessMode
    revoked: bool
    generation: int
    coverage: CoverageView | None
    last_received_at: datetime | None
    private_history: bool = False


class PreviewItem(BaseModel):
    revision_id: UUID
    origin: str
    body: str | None
    observed_at: datetime
    mode: AccessMode


class Preview(BaseModel):
    items: list[PreviewItem]


def directory(request: Request) -> SourceDirectory | RegisteredDirectory:
    adapter = cast(SourceDirectory | RegisteredDirectory | None, request.app.state.source_directory)
    if adapter is None:
        raise HTTPException(503, "Telegram session unavailable")
    return adapter


def config(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def username_for(address: str) -> str:
    try:
        return public_handle(address)
    except ValueError as exc:
        raise HTTPException(422, "A public Telegram username is required") from exc


def resolve_public(request: Request, address: str, *, topic_id: int | None = None) -> ResolvedSource:
    username = username_for(address)
    adapter = directory(request)
    try:
        found = adapter.resolve(username) if topic_id is None else adapter.resolve(username, topic_id=topic_id)
    except DirectoryError as exc:
        if exc.reason == "not_public":
            raise HTTPException(422, "Source is not public") from exc
        raise HTTPException(503, "Telegram session unavailable") from exc
    reason = peer_stop_reason(SourceRule(found.peer.id, username, Role.FEED, datetime.now(UTC)), found.peer)
    if reason is not None or not 1 <= found.peer.id <= 2**63 - 1 or not found.roles:
        raise HTTPException(422, "Source cannot be registered")
    return found


def scope_values(found: ResolvedSource, role: Role, body: ScopeInput) -> tuple[int | None, list[int]]:
    topic = int(body.topic_id) if body.topic_id else None
    authors = sorted({int(author) for author in body.allowed_author_ids})
    if role not in found.roles or role is Role.EDITORIAL and found.peer.kind is not PeerKind.CHANNEL:
        raise HTTPException(422, "This role is unavailable for the source")
    if role is not Role.COLLECTION and (topic is not None or authors):
        raise HTTPException(422, "This role does not accept a topic or author list")
    if role is Role.COLLECTION and found.owner_id is None:
        raise HTTPException(422, "The collection owner could not be verified")
    if topic is not None and (not found.peer.forum or topic not in {option.id for option in found.topics}):
        raise HTTPException(422, "Topic is unavailable")
    if set(authors) - {option.id for option in found.authors}:
        raise HTTPException(422, "Author is unavailable")
    return topic, authors


def period(cursor: Cursor | None) -> CoverageView | None:
    if cursor is None or cursor.confirmed_through is None or cursor.highest_seen is None:
        return None
    coverage = Coverage(
        int(cursor.confirmed_through), cursor.highest_seen,
        tuple(VerifiedRange(after, through) for after, through in cursor.verified_later or []),
    )
    gap = coverage.gap
    return CoverageView(
        through=str(coverage.through), highest_seen=str(coverage.highest_seen),
        gap_after=str(gap[0]) if gap else None, gap_through=str(gap[1]) if gap else None,
        checked_at=cursor.checked_at.astimezone(UTC) if cursor.checked_at else None,
    )


def permitted_mode(scope: CaptureScope, grant: SourceGrant | None, now: datetime) -> AccessMode:
    if not admit(scope, AccessMode.ANALYZE, grant, now=now).denied:
        return AccessMode.ANALYZE
    return admit(scope, AccessMode.REFERENCE, grant, now=now).mode


def source_views(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, source_id: UUID | None = None,
    *, source_ids: list[UUID] | None = None,
) -> list[SourceView]:
    binding = TelegramBinding
    latest = select(func.max(Capture.observed_at)).where(
        Capture.workspace_id == binding.workspace_id, Capture.source_id == binding.source_id,
        Capture.policy_ref == binding.policy_ref, Capture.observed_at >= binding.since,
        tuple_(Capture.source_id, Capture.document_id).not_in(snapshot.document_denials),
    ).correlate(binding).scalar_subquery()
    pilot = select(PilotSourceGrant.source_id).where(
        PilotSourceGrant.workspace_id == binding.workspace_id,
        (PilotSourceGrant.source_id == binding.source_id)
        | ((PilotSourceGrant.peer_kind == binding.peer_kind) & (PilotSourceGrant.peer_id == binding.peer_id)),
    ).correlate(binding).exists()
    stmt = select(binding, Cursor, Source, Grant, latest, pilot).join(Source, and_(
        Source.workspace_id == binding.workspace_id, Source.id == binding.source_id,
    )).join(Grant, and_(
        Grant.workspace_id == binding.workspace_id, Grant.source_id == binding.source_id,
        Grant.id == binding.policy_ref,
    )).outerjoin(Cursor, and_(
        Cursor.workspace_id == binding.workspace_id, Cursor.source_id == binding.source_id,
        Cursor.generation == binding.generation,
    )).where(binding.workspace_id == workspace_id).order_by(binding.since.desc(), binding.source_id)
    if source_ids is not None:
        stmt = stmt.where(binding.source_id.in_(source_ids))
    if source_id is not None:
        stmt = stmt.where(binding.source_id == source_id)
    revoked = {entry.source_id for entry in snapshot.entries} | snapshot.scope_denials
    now = datetime.now(UTC)
    views = []
    for row, cursor, source, grant, last_received, has_pilot in db.execute(stmt):
        scope = CaptureScope(workspace_id, row.source_id, row.policy_ref)
        active = row.source_id not in revoked and row.blocked_reason is None
        mode = permitted_mode(scope, SourceGrant(
            scope, source.is_public, source.enabled, AccessMode(grant.mode),
            grant.starts_at, grant.expires_at, grant.revoked_at,
        ), now) if active else AccessMode.DENY
        views.append(SourceView(
            id=row.source_id, name=row.display_name or row.username or "Закрытый форум", username=row.username,
            public=source.is_public,
            peer_id=str(row.peer_id), peer_kind=PeerKind(row.peer_kind), forum=row.forum, role=Role(row.role),
            topic_id=str(row.topic_id) if row.topic_id is not None else None,
            allowed_author_ids=list(map(str, row.allowed_authors)), since=row.since.astimezone(UTC), paused=row.paused,
            blocked_reason=row.blocked_reason, mode=mode, revoked=row.source_id in revoked,
            generation=row.generation, coverage=period(cursor),
            last_received_at=last_received.astimezone(UTC) if last_received and mode is not AccessMode.DENY else None,
            private_history=(
                active and source.enabled and not source.is_public and not row.paused and not has_pilot
                and grant.revoked_at is None and row.username is None and row.forum and row.topic_id is not None
                and row.peer_kind == PeerKind.SUPERGROUP and row.role == Role.COLLECTION
                and not telegram_scope_revoked(snapshot, workspace_id, row.peer_kind, row.peer_id, row.topic_id)
            ),
        ))
    return views


def source_view(db: Session, workspace_id: UUID, snapshot: JournalSnapshot, source_id: UUID) -> SourceView:
    views = source_views(db, workspace_id, snapshot, source_id)
    if not views:
        raise HTTPException(404, "Source unavailable")
    return views[0]


def binding_for(db: Session, workspace_id: UUID, source_id: UUID) -> TelegramBinding:
    binding = db.get(TelegramBinding, (workspace_id, source_id), populate_existing=True)
    if binding is None:
        raise HTTPException(404, "Source unavailable")
    return binding


def editable(
    db: Session, workspace_id: UUID, source_id: UUID, generation: int, snapshot: JournalSnapshot,
) -> TelegramBinding:
    binding = binding_for(db, workspace_id, source_id)
    if is_revoked(snapshot, source_id):
        raise HTTPException(404, "Source unavailable")
    if binding.generation != generation:
        raise HTTPException(409, "Source settings changed")
    return binding


def current_rule(binding: TelegramBinding) -> SourceRule:
    return SourceRule(
        binding.peer_id, binding.username or "", Role(binding.role), binding.since,
        binding.topic_id, binding.owner_id, frozenset(binding.allowed_authors), binding.paused,
    )


def revise_binding(db: Session, binding: TelegramBinding) -> None:
    cursor = db.get(Cursor, (binding.workspace_id, binding.source_id), populate_existing=True)
    if cursor is None or cursor.generation != binding.generation:
        raise HTTPException(409, "Source coverage unavailable")
    binding.generation += 1
    cursor.generation = binding.generation


def telegram_scope_revoked(
    snapshot: JournalSnapshot, workspace_id: UUID, kind: str, peer_id: int, topic_id: int | None,
) -> bool:
    scopes = {telegram_scope_id(workspace_id, kind, peer_id, None)}
    if topic_id is not None:
        scopes.add(telegram_scope_id(workspace_id, kind, peer_id, topic_id))
    return any(entry.source_id in scopes or entry.source_scope_id in scopes for entry in snapshot.entries)


def scope_overlaps(
    db: Session, workspace_id: UUID, peer_id: int, topic_id: int | None, *, exclude_source_id: UUID | None = None,
) -> bool:
    binding = TelegramBinding
    query = select(binding.source_id).where(binding.workspace_id == workspace_id, binding.peer_id == peer_id)
    if topic_id is not None:
        query = query.where(binding.topic_id.is_(None) | (binding.topic_id == topic_id))
    if exclude_source_id is not None:
        query = query.where(binding.source_id != exclude_source_id)
    return db.scalar(query.limit(1)) is not None


def insert_source(
    db: Session, workspace_id: UUID, found: ResolvedSource, role: Role, topic: int | None, authors: list[int],
) -> UUID:
    source_id, policy_ref = uuid4(), uuid4()
    username = found.peer.username.lower() if found.peer.public else None
    with unique_scope(db):
        db.execute(text("""
            SELECT register_telegram_source(
                :workspace, :source, :policy, CAST(:peer AS bigint), :kind, :username, :title,
                :forum, :role, CAST(:topic AS bigint), CAST(:owner AS bigint), CAST(:authors AS jsonb), :since
            )
        """), {
            "workspace": workspace_id, "source": source_id, "policy": policy_ref, "peer": found.peer.id,
            "kind": found.peer.kind.value, "username": username,
            "title": found.name.replace("\0", "").strip()[:160] or username or "Закрытый форум",
            "forum": found.peer.forum, "role": role.value, "topic": topic,
            "owner": found.owner_id, "authors": json.dumps(authors),
            "since": datetime.now(UTC).replace(microsecond=0) if found.start_after is not None else datetime.now(UTC),
        }).close()
        cursor = db.get(Cursor, (workspace_id, source_id))
        if cursor is not None:
            cursor.initial_after = found.start_after
    return source_id


def explicit_check(
    adapter: SourceDirectory | RegisteredDirectory, username: str, *, topic_id: int | None = None,
) -> tuple[ResolvedSource | None, str | None]:
    try:
        found = adapter.resolve(username) if topic_id is None else adapter.resolve(username, topic_id=topic_id)
        return found, None
    except DirectoryError as exc:
        return None, exc.reason


def apply_access_check(
    db: Session, settings: Settings, workspace_id: UUID, source_id: UUID,
    generation: int, previous: str | None, reason: str | None,
    *, initial_after: int | None = None,
) -> SourceView:
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    binding = editable(db, workspace_id, source_id, generation, snapshot)
    if binding.blocked_reason != previous:
        raise HTTPException(409, "Source access changed during verification")
    # Peer metadata alone cannot clear a restriction reported for a message.
    if previous != "message_copy_restricted" and reason != previous:
        revise_binding(db, binding)
        binding.blocked_reason = reason
        db.flush()
    if binding.blocked_reason is None and initial_after is not None:
        cursor = db.get(Cursor, (workspace_id, source_id), populate_existing=True)
        if cursor is not None and cursor.initial_after is None and cursor.highest_seen is None:
            cursor.initial_after = initial_after
    result = source_view(db, workspace_id, snapshot, source_id)
    db.commit()
    return result


@contextmanager
def unique_scope(db: Session) -> Iterator[None]:
    try:
        yield
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) not in (
            "uq_telegram_binding_scope", "capture_sources_pkey",
        ):
            raise
        db.rollback()
        raise HTTPException(409, "This source scope is already registered") from exc


@router.get("")
def list_sources(db: Db, identity: OwnerIdentity, request: Request, response: Response) -> list[SourceView]:
    _, snapshot = checked_journal(db, config(request).revocations, identity.workspace_id)
    response.headers["Cache-Control"] = "no-store"
    return source_views(db, identity.workspace_id, snapshot)


@router.get("/{source_id}")
def get_source(
    source_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
) -> SourceView:
    lock_source(db, identity.workspace_id, source_id)
    _, snapshot = checked_journal(db, config(request).revocations, identity.workspace_id)
    response.headers["Cache-Control"] = "no-store"
    return source_view(db, identity.workspace_id, snapshot, source_id)


@router.post("/check")
def check_source(body: AddressInput, _: MutationIdentity, request: Request, response: Response) -> ResolvedView:
    found = resolve_public(request, body.address)
    response.headers["Cache-Control"] = "no-store"
    return ResolvedView(
        name=found.name, username=found.peer.username, peer_id=str(found.peer.id),
        peer_kind=found.peer.kind, forum=found.peer.forum, allowed_roles=found.roles,
        topics=[ChoiceView(id=str(topic.id), name=topic.name) for topic in found.topics],
        authors=[ChoiceView(id=str(author.id), name=author.name) for author in found.authors],
    )


@router.post("", status_code=201)
def register_source(
    body: Registration, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> SourceView:
    found = resolve_public(request, body.address, topic_id=int(body.topic_id) if body.topic_id else None)
    if str(found.peer.id) != body.expected_peer_id or found.peer.kind is not body.expected_peer_kind:
        raise HTTPException(409, "Public address now identifies a different source")
    topic, authors = scope_values(found, body.role, body)
    workspace_id = identity.workspace_id
    scope_id = telegram_scope_id(workspace_id, found.peer.kind, found.peer.id, topic)
    lock_telegram_peer(db, workspace_id, found.peer.kind, found.peer.id)
    lock_source(db, workspace_id, scope_id)
    _, snapshot = checked_journal(db, config(request).revocations, workspace_id)
    if telegram_scope_revoked(snapshot, workspace_id, found.peer.kind, found.peer.id, topic):
        raise HTTPException(409, "This source scope was revoked")
    if scope_overlaps(db, workspace_id, found.peer.id, topic):
        raise HTTPException(409, "This source scope is already registered")
    source_id = insert_source(db, workspace_id, found, body.role, topic, authors)
    result = source_view(db, workspace_id, snapshot, source_id)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/{source_id}/settings")
def edit_source(
    source_id: UUID, body: ScopeAction, db: Db, identity: MutationIdentity, request: Request,
) -> SourceView:
    workspace_id = identity.workspace_id
    settings = config(request)
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    initial = editable(db, workspace_id, source_id, body.generation, snapshot)
    if initial.username is None:
        raise HTTPException(409, "Register another private topic as a separate source")
    rule, kind, previous = current_rule(initial), initial.peer_kind, initial.blocked_reason
    db.rollback()
    found, reason = explicit_check(directory(request), rule.username, topic_id=int(body.topic_id) if body.topic_id else None)
    if found is not None:
        reason = peer_stop_reason(SourceRule(rule.peer_id, rule.username, rule.role, rule.since), found.peer)
        if reason is None and found.peer.kind != kind:
            reason = "peer_mismatch"
        if reason is None and rule.role is Role.COLLECTION and found.owner_id != rule.owner_id:
            reason = "scope_unavailable"
    if found is None or reason is not None:
        apply_access_check(db, settings, workspace_id, source_id, body.generation, previous, reason)
        raise HTTPException(409, "Check public access before changing this source")
    topic, authors = scope_values(found, rule.role, body)
    scope_id = telegram_scope_id(workspace_id, kind, rule.peer_id, topic)
    lock_telegram_peer(db, workspace_id, kind, rule.peer_id)
    lock_source(db, workspace_id, scope_id)
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    binding = editable(db, workspace_id, source_id, body.generation, snapshot)
    if (telegram_scope_revoked(snapshot, workspace_id, kind, rule.peer_id, topic)
            or binding.blocked_reason not in (None, "topic_unavailable", "scope_unavailable")):
        raise HTTPException(409, "Check public access before changing this source")
    if binding.topic_id != topic and scope_overlaps(db, workspace_id, binding.peer_id, topic, exclude_source_id=source_id):
        raise HTTPException(409, "This source scope is already registered")
    with unique_scope(db):
        if (binding.topic_id, binding.allowed_authors) != (topic, authors) or binding.blocked_reason:
            changed = db.scalar(text("""
                SELECT replace_telegram_scope(
                    :workspace, :source, :generation, :policy, CAST(:topic AS bigint),
                    CAST(:authors AS jsonb), :since
                )
            """), {
                "workspace": workspace_id, "source": source_id, "generation": body.generation,
                "policy": uuid4(), "topic": topic, "authors": json.dumps(authors),
                "since": datetime.now(UTC).replace(microsecond=0) if found.start_after is not None else datetime.now(UTC),
            })
            if not changed:
                raise HTTPException(409, "Source settings changed")
            db.expire_all()
            cursor = db.get(Cursor, (workspace_id, source_id))
            if cursor is not None:
                cursor.initial_after = found.start_after
                cursor.transport_through = None
                cursor.unsettled_albums = None
                cursor.album_attempts = None
    result = source_view(db, workspace_id, snapshot, source_id)
    db.commit()
    return result


@router.post("/{source_id}/pause")
def pause_source(
    source_id: UUID, body: PauseAction, db: Db, identity: MutationIdentity, request: Request,
) -> SourceView:
    workspace_id = identity.workspace_id
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, config(request).revocations, workspace_id)
    binding = editable(db, workspace_id, source_id, body.generation, snapshot)
    if not body.paused and binding.blocked_reason is not None:
        raise HTTPException(409, "Check public access before resuming")
    if binding.paused != body.paused:
        revise_binding(db, binding)
        binding.paused = body.paused
        db.flush()
    result = source_view(db, workspace_id, snapshot, source_id)
    db.commit()
    return result


@router.post("/{source_id}/recheck")
def recheck_source(
    source_id: UUID, body: Action, db: Db, identity: MutationIdentity, request: Request,
) -> SourceView:
    workspace_id = identity.workspace_id
    _, snapshot = checked_journal(db, config(request).revocations, workspace_id)
    initial = editable(db, workspace_id, source_id, body.generation, snapshot)
    if initial.username is None:
        raise HTTPException(409, "Private topics use a separate access check")
    rule, kind, previous = current_rule(initial), initial.peer_kind, initial.blocked_reason
    db.rollback()
    found, reason = explicit_check(directory(request), rule.username, topic_id=rule.topic_id)
    if found is not None:
        reason = access_reason(rule, kind, found)
    return apply_access_check(
        db, config(request), workspace_id, source_id, body.generation, previous, reason,
        initial_after=found.start_after if found is not None and reason is None else None,
    )


@router.post("/{source_id}/coverage")
def reconcile_source(
    source_id: UUID, body: Action, db: Db, identity: MutationIdentity, request: Request,
) -> SourceView:
    adapter = directory(request)
    if isinstance(adapter, RegisteredDirectory):
        return SourceView.model_validate(adapter.reconcile_registered(identity.workspace_id, source_id, body.generation))
    return reconcile_binding(db, config(request), identity.workspace_id, source_id, body.generation, adapter)


def reconcile_binding(
    db: Session, settings: Settings, workspace_id: UUID, source_id: UUID, generation: int,
    adapter: SourceDirectory, *,
    receive: Callable[[SourceRule, ResolvedSource, int | None, AccessMode], ReadBatch | None] | None = None,
    retry_albums: Callable[[], None] | None = None,
) -> SourceView:
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    binding = editable(db, workspace_id, source_id, generation, snapshot)
    rule, kind, previous = current_rule(binding), binding.peer_kind, binding.blocked_reason
    scope = CaptureScope(workspace_id, source_id, binding.policy_ref)
    if rule.paused or previous is not None or permitted_mode(
        scope, load_telegram_intake_grant(db, scope), datetime.now(UTC),
    ) is AccessMode.DENY:
        raise HTTPException(409, "Source is not available for reconciliation")
    db.rollback()
    found, reason = explicit_check(adapter, rule.username, topic_id=rule.topic_id)
    if reason in ("rate_limited", "unavailable"):
        raise HTTPException(503, "Telegram could not verify coverage")
    if found is not None:
        reason = access_reason(rule, kind, found)
    if found is None or reason is not None:
        apply_access_check(db, settings, workspace_id, source_id, generation, previous, reason)
        raise HTTPException(409, "Check public access before reconciling this source")
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    binding = editable(db, workspace_id, source_id, generation, snapshot)
    mode = permitted_mode(scope, load_telegram_intake_grant(db, scope), datetime.now(UTC))
    if binding.paused or binding.blocked_reason is not None or mode is AccessMode.DENY:
        raise HTTPException(409, "Source is not available for reconciliation")
    cursor = db.get(Cursor, (workspace_id, source_id), populate_existing=True)
    after = None
    if cursor is not None:
        if cursor.transport_through is not None:
            after = cursor.transport_through
        elif cursor.confirmed_through is not None:
            after = int(cursor.confirmed_through)
    anchor = cursor.initial_after if cursor is not None and after is None else None
    db.rollback()
    try:
        position = after if after is not None else anchor
        batch = (
            receive(rule, found, position, mode) if receive is not None
            else adapter.reconcile(rule, found.peer, generation, position, mode=mode)
        )
    except DirectoryError as exc:
        if exc.deletions:
            try:
                outcome = read_batch(
                    db, workspace_id, source_id, settings.revocations,
                    ReadBatch(found.peer, generation, exc.deletions, deletions_only=True),
                )
            except CoverageChanged:
                raise HTTPException(409, "Source settings changed") from None
            db.commit()
            if outcome.stopped == "settings_changed":
                raise HTTPException(409, "Source settings changed") from None
        if exc.reason not in ("rate_limited", "unavailable"):
            apply_access_check(db, settings, workspace_id, source_id, generation, previous, exc.reason)
        raise HTTPException(503, "Telegram could not verify coverage") from exc
    if batch is None:
        _, snapshot = checked_journal(db, settings.revocations, workspace_id)
        result = source_view(db, workspace_id, snapshot, source_id)
        if result.generation != generation:
            raise HTTPException(409, "Source settings changed")
        return confirm_registered_albums(db, settings, result, workspace_id, found, adapter, retry_albums)
    if batch.generation != generation:
        raise HTTPException(409, "Source verification changed")
    if batch.peer != found.peer:
        reason = access_reason(rule, kind, replace(found, peer=batch.peer)) or "peer_mismatch"
        apply_access_check(db, settings, workspace_id, source_id, generation, previous, reason)
        raise HTTPException(409, "Check public access before reconciling this source")
    if receive is None and found.start_after is not None and 0 < found.start_after <= 2**31 - 1:
        batch = replace(batch, observed_through=max(found.start_after, batch.observed_through or 0))
    try:
        outcome = read_batch(
            db, workspace_id, source_id, settings.revocations,
            replace(batch, start_after=anchor) if anchor is not None else batch,
        )
    except CoverageChanged as exc:
        raise HTTPException(409, "Source settings changed") from exc
    db.flush()
    if outcome.stopped == "settings_changed":
        db.commit()
        raise HTTPException(409, "Source settings changed")
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    result = source_view(db, workspace_id, snapshot, source_id)
    db.commit()
    if outcome.stopped in ("revoked", "source_unavailable", "grant_unavailable", "paused"):
        raise HTTPException(409, "Source is not available for reconciliation")
    return confirm_registered_albums(db, settings, result, workspace_id, found, adapter, retry_albums)


def confirm_registered_albums(
    db: Session, settings: Settings, source: SourceView, workspace_id: UUID,
    found: ResolvedSource, adapter: SourceDirectory, retry_albums: Callable[[], None] | None,
) -> SourceView:
    if not isinstance(adapter, AlbumDirectory) or source.coverage is None or source.coverage.gap_after is None:
        return source
    lock_source(db, workspace_id, source.id)
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    binding = editable(db, workspace_id, source.id, source.generation, snapshot)
    rule = current_rule(binding)
    scope = CaptureScope(workspace_id, source.id, binding.policy_ref)
    mode = permitted_mode(scope, load_telegram_intake_grant(db, scope), datetime.now(UTC))
    cursor = db.get(Cursor, (workspace_id, source.id), populate_existing=True)
    if rule.paused or mode is AccessMode.DENY or cursor is None or cursor.generation != source.generation:
        db.rollback()
        return source
    probes = saturated_albums(db, scope, cursor)
    attempts = cursor.album_attempts or {}
    never_attempted: AlbumAttempt = {"key": "", "through": -1}
    candidates = sorted((
        probe for probe in probes if attempts.get(str(probe.grouped_id), never_attempted)["key"] != probe_key(probe)
    ), key=lambda probe: attempts.get(str(probe.grouped_id), never_attempted)["through"])
    if not candidates and probes and retry_albums is None:
        # A manual check can revisit an unchanged group after one pass over the backlog.
        cursor.album_attempts = None
        db.commit()
        candidates = list(probes)
    else:
        db.rollback()
    if not candidates:
        return source
    if len(candidates) > 2 and retry_albums is not None:
        retry_albums()
    for candidate in candidates[:2]:
        lock_source(db, workspace_id, source.id)
        _, snapshot = checked_journal(db, settings.revocations, workspace_id)
        current = editable(db, workspace_id, source.id, source.generation, snapshot)
        cursor = db.get(Cursor, (workspace_id, source.id), populate_existing=True)
        mode = permitted_mode(scope, load_telegram_intake_grant(db, scope), datetime.now(UTC))
        if current.paused or mode is AccessMode.DENY or cursor is None:
            db.rollback()
            break
        if saturated_albums(db, scope, cursor, only_group=candidate.grouped_id) != (candidate,):
            db.rollback()
            continue
        db.rollback()
        try:
            updates = adapter.confirm_album(rule, found.peer, candidate, mode=mode)
        except DirectoryError as exc:
            if exc.reason not in ("rate_limited", "unavailable"):
                return apply_access_check(
                    db, settings, workspace_id, source.id, source.generation, None, exc.reason,
                )
            if retry_albums is not None:
                retry_albums()
            break
        if updates is None:
            lock_source(db, workspace_id, source.id)
            cursor = db.get(Cursor, (workspace_id, source.id), populate_existing=True)
            if cursor is not None and cursor.generation == source.generation and saturated_albums(
                db, scope, cursor, only_group=candidate.grouped_id,
            ) == (candidate,):
                cursor.album_attempts = (cursor.album_attempts or {}) | {
                    str(candidate.grouped_id): {"key": probe_key(candidate), "through": candidate.through},
                }
                db.commit()
            else:
                db.rollback()
            continue
        try:
            result = read_batch(db, workspace_id, source.id, settings.revocations, ReadBatch(
                found.peer, source.generation, updates, track_transport=True, requested_after=candidate.through,
                album_probe=candidate,
            ))
        except CoverageChanged:
            db.rollback()
            if retry_albums is not None:
                retry_albums()
            break
        db.commit()
        if result.stopped is not None:
            break
    _, snapshot = checked_journal(db, settings.revocations, workspace_id)
    return source_view(db, workspace_id, snapshot, source.id)


@router.get("/{source_id}/preview")
def preview_source(
    source_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
) -> Preview:
    workspace_id = identity.workspace_id
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, config(request).revocations, workspace_id)
    binding = binding_for(db, workspace_id, source_id)
    scope = CaptureScope(workspace_id, source_id, binding.policy_ref)
    now = datetime.now(UTC)
    mode = permitted_mode(scope, load_grant(db, scope), now)
    if mode is AccessMode.DENY or is_revoked(snapshot, source_id):
        raise HTTPException(404, "Source preview unavailable")
    body = Revision.body if mode is AccessMode.ANALYZE else literal(None)
    ranked = select(
        Revision.id, Revision.origin, body.label("body"), Revision.observed_at, Revision.document_id, Revision.source_order,
        retention_observed(snapshot, Revision).label("retention_start"),
        func.row_number().over(
            partition_by=Revision.document_id, order_by=(Revision.source_order.desc(), Revision.id),
        ).label("position"),
    ).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id,
        Revision.policy_ref == scope.policy_ref,
        tuple_(Revision.source_id, Revision.document_id).not_in(snapshot.document_denials),
    ).subquery()
    rows = db.execute(
        select(ranked).where(
            ranked.c.position == 1,
            ~positions_after(workspace_id, source_id, ranked.c.document_id, ranked.c.source_order),
            retention_visible(snapshot, ranked.c.retention_start, literal("telegram"), now=now, use="material"),
        ).order_by(ranked.c.observed_at.desc(), ranked.c.id).limit(20)
    )
    response.headers["Cache-Control"] = "no-store"
    return Preview(items=[PreviewItem(
        revision_id=row.id, origin=row.origin, body=row.body, observed_at=row.observed_at.astimezone(UTC),
        mode=AccessMode.ANALYZE if row.body is not None else AccessMode.REFERENCE,
    ) for row in rows])
