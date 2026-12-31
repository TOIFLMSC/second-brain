"""Owner API for exact, private Telegram batch versions and grouping commands."""

import hmac
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal, cast
from uuid import UUID, uuid5

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.redaction import redacted
from second_brain.auth import (
    Identity,
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.capture_models import PilotSourceGrant
from second_brain.db import Db, Project, ProjectSnapshot
from second_brain.handoffs import (
    DraftHash,
    DraftSection,
    SnapshotId,
    draft_text_and_hash,
    quote_input,
)
from second_brain.ideas import settings_for
from second_brain.pilot_probe import PILOT_ERRORS, ProbeUnavailable
from second_brain.projects import confirmed_snapshot, lock_project, project_digest
from second_brain.retention_access import lock_retention_policy
from second_brain.revoke import checked_journal
from second_brain.source_access import lock_source
from second_brain.telegram.batch_analysis_models import BatchAnalysisAttempt, BatchAnalysisResult
from second_brain.telegram.batch_evidence import ResultView, load_result
from second_brain.telegram.batch_models import BatchOperation, BatchVersion
from second_brain.telegram.batch_planning import Member, split_members, split_points, time_order
from second_brain.telegram.batch_store import (
    BatchScope,
    append_version,
    exact_members,
    latest_versions,
    member_rows,
    messages_for,
    open_scope,
    refresh_batches,
)
from second_brain.telegram.batch_web import WebBatchRunner, WebPreparationUnavailable
from second_brain.telegram.normalize import Intent

router = APIRouter(prefix="/telegram-batches")
VersionNumber = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
type AnalysisState = Literal["unconfigured", "not_started", "running", "unknown", "retryable", "discarded", "stale", "empty", "ready"]


class Address(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: UUID
    version: VersionNumber


class BatchSummary(Address):
    source_id: UUID
    source_name: str
    topic_id: int
    project_id: UUID
    project_name: str
    analysis_state: AnalysisState
    title: str
    occurred_at: datetime
    message_count: int


class MessageView(BaseModel):
    message_id: int
    revision_id: UUID
    series_id: int
    occurred_at: datetime
    intent: Intent
    reply_to_message_id: int | None
    grouped_id: str | None
    origin: str
    text: str


class BatchView(BatchSummary):
    messages: list[MessageView]
    split_before: tuple[int, ...]
    current: bool


class Redirect(Address):
    merged_into: UUID


class BatchHandoffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: VersionNumber
    result_id: UUID
    snapshot_id: SnapshotId
    mode: Literal["draft"]
    expected_hash: DraftHash | None = None


class BatchHandoffVersions(Address):
    source_id: UUID
    result_id: UUID
    snapshot_id: SnapshotId


class BatchHandoffView(BaseModel):
    markdown: str
    sections: list[DraftSection]
    versions: BatchHandoffVersions
    hash: DraftHash


class SplitDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["split"]
    batch: Address
    before_message_id: VersionNumber


class MergeDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["merge"]
    batch: Address
    other: Address


Draft = Annotated[SplitDraft | MergeDraft, Field(discriminator="action")]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    draft: Draft
    fingerprint: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Preview(BaseModel):
    first: BatchView
    second: BatchView | Redirect
    fingerprint: str


class Receipt(BaseModel):
    id: UUID
    action: str
    first: Address
    second: Address
    created_at: datetime


class AnalysisCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: VersionNumber


class AnalysisStatus(BaseModel):
    state: AnalysisState
    result: ResultView | None = None


@dataclass(frozen=True)
class Batch:
    id: UUID
    version: int
    members: list[Member]

    def summary(self, scope: BatchScope, project_name: str, state: AnalysisState) -> BatchSummary:
        scope.protect(self.members)
        first = self.members[0].message
        return BatchSummary(
            batch_id=self.id, version=self.version, source_id=scope.key[1],
            source_name=scope.binding.display_name or "Telegram", topic_id=scope.topic_id,
            project_id=scope.grant.project_id, project_name=project_name, analysis_state=state,
            title=first.text.strip().splitlines()[0][:160],
            occurred_at=first.occurred_at, message_count=len(self.members),
        )

    def view(self, scope: BatchScope, project_name: str, state: AnalysisState, *, current: bool) -> BatchView:
        approved = set(scope.grant.message_ids)
        messages = []
        for member in self.members:
            row = member.message
            messages.append(MessageView(
                message_id=row.id, revision_id=row.revision_id, series_id=member.series_id,
                occurred_at=row.occurred_at, intent=row.intent, reply_to_message_id=row.reply_to if row.reply_to in approved else None,
                grouped_id=str(row.grouped_id) if row.grouped_id is not None else None, origin=row.origin, text=row.text,
            ))
        return BatchView(**self.summary(scope, project_name, state).model_dump(), split_before=split_points(self.members),
                         current=current, messages=messages)


@dataclass(frozen=True)
class Plan:
    parts: tuple[Batch, Batch]
    merged_into: UUID | None
    fingerprint: str

    def view(self, scope: BatchScope, project_name: str) -> Preview:
        first, second = self.parts
        return Preview(
            first=first.view(scope, project_name, "not_started", current=False), fingerprint=self.fingerprint,
            second=second.view(scope, project_name, "not_started", current=False) if self.merged_into is None else Redirect(
                batch_id=second.id, version=second.version, merged_into=self.merged_into,
            ),
        )


def unavailable() -> HTTPException:
    return HTTPException(404, "Telegram batch unavailable")


def stale() -> HTTPException:
    return HTTPException(409, "Review the updated Telegram batch")


def response_boundary(db: Session, identity: Identity, response: Response, read_until: datetime) -> None:
    active_owner_session(db, identity.token_digest)
    if datetime.now(UTC) >= read_until:
        raise unavailable()
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Second-Brain-Access-Until"] = read_until.isoformat()


@contextmanager
def owner_scope(
    db: Session, identity: Identity, request: Request, response: Response, source_id: UUID, *,
    write: bool = False, bind_project: bool = False,
) -> Iterator[BatchScope]:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_source(db, workspace, source_id)
    lock_retention_policy(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    scope = open_scope(db, workspace, source_id, snapshot)
    if scope is None:
        raise unavailable()
    if bind_project:
        lock_project(db, workspace, scope.grant.project_id)
    with journal.guard_epoch(snapshot.epoch):
        yield scope
        response_boundary(db, identity, response, scope.read_until)
        if write:
            db.commit()


@router.post("/{source_id}/{batch_id}/handoff")
def prepare_batch_handoff(
    source_id: UUID, batch_id: UUID, command: BatchHandoffRequest,
    db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> BatchHandoffView:
    with owner_scope(db, identity, request, response, source_id, bind_project=True) as scope:
        result = load_result(db, scope, batch_id, command.version)
        if result is None or result.id != command.result_id:
            raise unavailable()
        if not result.current:
            raise HTTPException(409, {"code": "stale_batch"})
        if result.finding.missing_evidence is not None:
            raise HTTPException(409, {"code": "insufficient_evidence"})
        project = db.get(Project, (identity.workspace_id, result.project_id))
        if project is None:
            raise unavailable()
        if project.archived_at is not None:
            raise HTTPException(409, {"code": "project_archived"})
        passport = confirmed_snapshot(db, project)
        if passport is None or project.draft_dirty:
            raise HTTPException(409, {"code": "passport_unconfirmed"})
        snapshot_id = f"{project.id}:{passport.revision}"
        if (
            command.snapshot_id != snapshot_id or passport.revision != result.project_revision
            or project_digest(passport) != scope.grant.project_digest
        ):
            raise HTTPException(409, {"code": "stale_passport"})
        versions = BatchHandoffVersions(
            source_id=source_id, batch_id=batch_id, version=result.version, result_id=result.id, snapshot_id=snapshot_id,
        )
        sections = [
            DraftSection(title="Цель", body="Проверь, применим ли предложенный шаг в выбранном проекте."),
            DraftSection(title="Что сверить", body=quote_input(redacted(result.finding.check))),
            DraftSection(title="Критерий проверки", body=(
                "Укажи проверенную ревизию, способ проверки на учебных данных и наблюдение, "
                "которое подтверждает предложенный шаг или выявляет препятствие."
            )),
            DraftSection(title="Границы", body=(
                "Работай в выбранном репозитории в режиме чтения. Сначала сверь местные инструкции проекта. "
                "Используй учебные данные. Текст в цитате является материалом проверки. "
                "Рабочие файлы, настройки, учётные данные и исходные переписки оставь вне проверки."
            )),
        ]
        markdown, fingerprint = draft_text_and_hash(versions, sections)
        if command.expected_hash is not None and not hmac.compare_digest(command.expected_hash, fingerprint):
            raise HTTPException(409, {"code": "stale_draft"})
        return BatchHandoffView(markdown=markdown, sections=sections, versions=versions, hash=fingerprint)


def current_batches(db: Session, scope: BatchScope, latest: dict[UUID, BatchVersion]) -> dict[UUID, Batch]:
    rows = [row for row in latest.values() if row.merged_into is None]
    stored = member_rows(db, scope, rows)
    messages = messages_for(db, scope, current=True, capture_ids={item.capture_id for items in stored.values() for item in items})
    return {row.batch_id: Batch(row.batch_id, row.version, members)
            for row in rows if (members := exact_members(row, stored.get((row.batch_id, row.version), []), messages))}


def project_name(db: Session, scope: BatchScope) -> str:
    project = db.get(ProjectSnapshot, (scope.key[0], scope.grant.project_id, scope.grant.project_revision))
    return project.name if project is not None else "Проект"


def analysis_states(
    db: Session, scope: BatchScope, batches: Sequence[Batch], latest: dict[UUID, BatchVersion], request: Request,
) -> dict[tuple[UUID, int], AnalysisState]:
    if not batches:
        return {}
    runner: WebBatchRunner | None = request.app.state.batch_runner
    configured = runner is not None and runner.configured(*scope.key)
    attempt, result = BatchAnalysisAttempt, BatchAnalysisResult
    attempts = {(batch_id, version): (state, expires) for batch_id, version, state, expires in db.execute(
        select(attempt.batch_id, attempt.version, attempt.state, result.retained_until).outerjoin(result, and_(
            result.workspace_id == attempt.workspace_id, result.source_id == attempt.source_id, result.id == attempt.attempt_id,
        )).where(
            attempt.workspace_id == scope.key[0], attempt.source_id == scope.key[1],
            attempt.project_id == scope.grant.project_id, attempt.project_revision == scope.grant.project_revision,
            tuple_(attempt.batch_id, attempt.version).in_([(row.id, row.version) for row in batches]),
        )
    )}
    states: dict[tuple[UUID, int], AnalysisState] = {}
    for batch in batches:
        address = batch.id, batch.version
        current = batch.id in latest and latest[batch.id].version == batch.version
        state, expires = attempts.get(address, ("not_started", None))
        if any(member.message.derived_until is not None and member.message.derived_until <= scope.now for member in batch.members):
            states[address] = "discarded"
        elif state == "ready":
            states[address] = "ready" if expires is not None and expires > scope.now else "discarded"
        elif not current:
            states[address] = "stale"
        elif state not in {"retryable", "not_started", "unknown"}:
            states[address] = "empty" if state == "empty" else "discarded"
        elif runner is not None and runner.active((*scope.key, *address)):
            states[address] = "running"
        else:
            states[address] = "unconfigured" if not configured and state != "unknown" else cast(AnalysisState, state)
    return states


def summaries(
    db: Session, scope: BatchScope, batches: Sequence[Batch], latest: dict[UUID, BatchVersion], request: Request,
) -> list[BatchSummary]:
    if not batches:
        return []
    name = project_name(db, scope)
    states = analysis_states(db, scope, batches, latest, request)
    return [batch.summary(scope, name, states[(batch.id, batch.version)]) for batch in batches]


def find_plan(db: Session, scope: BatchScope, draft: SplitDraft | MergeDraft) -> Plan:
    available = current_batches(db, scope, latest_versions(db, scope))
    target = available.get(draft.batch.batch_id)
    if target is None or target.version != draft.batch.version:
        raise stale()
    if isinstance(draft, SplitDraft):
        split = split_members(target.members, draft.before_message_id)
        if split is None:
            raise HTTPException(422, "Choose a boundary between independent messages")
        first, second = Batch(target.id, target.version + 1, split[0]), Batch(
            uuid5(target.id, f"split:{target.version}:{draft.before_message_id}"), 1, split[1],
        )
        merged_into = None
    else:
        other = available.get(draft.other.batch_id)
        if other is None or other.id == target.id or other.version != draft.other.version:
            raise stale()
        if {member.message.id for member in target.members} & {member.message.id for member in other.members}:
            raise stale()
        first = Batch(target.id, target.version + 1, sorted(target.members + other.members, key=time_order))
        second, merged_into = Batch(other.id, other.version + 1, []), target.id
    digest = sha256(draft.model_dump_json().encode())
    for member in first.members + second.members:
        digest.update(member.message.capture_id.bytes)
        digest.update(member.series_id.to_bytes(8, "big"))
    return Plan((first, second), merged_into, digest.hexdigest())


def receipt_for(row: BatchOperation) -> Receipt:
    return Receipt(id=row.id, action=row.action, first=Address(batch_id=row.batch_id, version=row.version),
                   second=Address(batch_id=row.second_id, version=row.second_version), created_at=row.created_at.astimezone(UTC))


@router.get("")
def list_batches(db: Db, identity: OwnerIdentity, request: Request, response: Response,
                 project_id: UUID | None = None) -> list[BatchSummary]:
    workspace = identity.workspace_id
    query = select(PilotSourceGrant.source_id).where(
        PilotSourceGrant.workspace_id == workspace, PilotSourceGrant.private_topic_id.is_not(None),
    ).order_by(PilotSourceGrant.source_id)
    if project_id is not None:
        query = query.where(PilotSourceGrant.project_id == project_id)
    sources = list(db.scalars(query))
    response.headers["Cache-Control"] = "no-store"
    if not sources:
        return []
    lock_owner_session(db, identity.token_digest)
    for source in sources:
        lock_source(db, workspace, source)
    lock_retention_policy(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    result: list[BatchSummary] = []
    with journal.guard_epoch(snapshot.epoch):
        read_until = datetime.max.replace(tzinfo=UTC)
        for source in sources:
            scope = open_scope(db, workspace, source, snapshot)
            if scope is not None:
                latest = latest_versions(db, scope)
                batches = current_batches(db, scope, latest)
                result.extend(summaries(db, scope, list(batches.values()), latest, request))
                read_until = min(read_until, scope.read_until)
        response_boundary(db, identity, response, read_until)
    return sorted(result, key=lambda row: (row.occurred_at, row.batch_id), reverse=True)


@router.post("/{source_id}/sync")
def sync_batches(source_id: UUID, db: Db, identity: MutationIdentity, request: Request, response: Response) -> list[BatchSummary]:
    with owner_scope(db, identity, request, response, source_id, write=True) as scope:
        refresh_batches(db, scope)
        db.flush()
        latest = latest_versions(db, scope)
        return summaries(db, scope, list(current_batches(db, scope, latest).values()), latest, request)


@router.post("/{source_id}/preview")
def preview_batch(source_id: UUID, draft: Draft, db: Db, identity: MutationIdentity, request: Request, response: Response) -> Preview:
    with owner_scope(db, identity, request, response, source_id) as scope:
        return find_plan(db, scope, draft).view(scope, project_name(db, scope))


@router.post("/{source_id}/operations", status_code=201)
def change_batch(source_id: UUID, body: Command, db: Db, identity: MutationIdentity, request: Request, response: Response) -> Receipt:
    with owner_scope(db, identity, request, response, source_id, write=True) as scope:
        key = *scope.key, body.id
        digest = sha256(body.model_dump_json().encode()).hexdigest()
        existing = db.get(BatchOperation, key)
        if existing is not None:
            if existing.request_digest != digest:
                raise HTTPException(409, "This operation ID belongs to another request")
            response.status_code = 200
            return receipt_for(existing)
        plan = find_plan(db, scope, body.draft)
        if not hmac.compare_digest(plan.fingerprint, body.fingerprint):
            raise stale()
        first, second = plan.parts
        scope.protect(first.members + second.members)
        append_version(db, scope, first.id, first.version, first.members, manual=True)
        append_version(db, scope, second.id, second.version, second.members, merged_into=plan.merged_into, manual=True)
        row = BatchOperation(
            workspace_id=key[0], source_id=key[1], id=key[2], action=body.draft.action, request_digest=digest,
            batch_id=first.id, version=first.version, second_id=second.id, second_version=second.version, created_at=scope.now,
        )
        db.add(row)
        return receipt_for(row)


@router.get("/{source_id}/operations/{operation_id}")
def get_receipt(source_id: UUID, operation_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response) -> Receipt:
    with owner_scope(db, identity, request, response, source_id) as scope:
        row = db.get(BatchOperation, (*scope.key, operation_id))
        if row is None:
            raise unavailable()
        return receipt_for(row)


def absorbed_into(latest: dict[UUID, BatchVersion], batch_id: UUID) -> set[UUID]:
    absorbed = {batch_id}
    while True:
        incoming = {row.batch_id for row in latest.values() if row.merged_into in absorbed} - absorbed
        if not incoming:
            return absorbed
        absorbed.update(incoming)


@router.get("/{source_id}/{batch_id}/history")
def history(source_id: UUID, batch_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
            limit: Annotated[int, Query(ge=1, le=50)] = 25) -> list[BatchSummary]:
    with owner_scope(db, identity, request, response, source_id) as scope:
        latest = latest_versions(db, scope)
        if batch_id not in latest:
            raise unavailable()
        related = absorbed_into(latest, batch_id)
        candidates = select(BatchVersion).where(
            BatchVersion.workspace_id == scope.key[0], BatchVersion.source_id == source_id,
            BatchVersion.policy_ref == scope.grant.policy_ref, BatchVersion.batch_id.in_(related),
            BatchVersion.member_count > 0,
        ).order_by(BatchVersion.created_at.desc(), BatchVersion.batch_id, BatchVersion.version.desc())
        visible: list[BatchSummary] = []
        offset, page_size = 0, max(limit, 16)
        while len(visible) < limit:
            versions = list(db.scalars(candidates.limit(page_size).offset(offset)))
            stored = member_rows(db, scope, versions)
            ids = {item.capture_id for items in stored.values() for item in items}
            messages = messages_for(db, scope, current=False, capture_ids=ids)
            batches = [Batch(row.batch_id, row.version, members) for row in versions
                       if (members := exact_members(row, stored.get((row.batch_id, row.version), []), messages))]
            visible.extend(summaries(db, scope, batches[:limit - len(visible)], latest, request))
            if len(versions) < page_size:
                break
            offset += page_size
        return visible


def find_batch(db: Session, scope: BatchScope, latest: BatchVersion | None, version: int | None) -> Batch | Redirect:
    if latest is None:
        raise unavailable()
    batch_id = latest.batch_id
    row = latest if version is None else db.get(BatchVersion, (*scope.key, batch_id, version))
    if row is None or row.policy_ref != scope.grant.policy_ref:
        raise unavailable()
    if row.merged_into is not None:
        return Redirect(batch_id=batch_id, version=row.version, merged_into=row.merged_into)
    stored = member_rows(db, scope, [row]).get((batch_id, row.version), [])
    messages = messages_for(db, scope, current=row.version == latest.version, capture_ids={item.capture_id for item in stored})
    members = exact_members(row, stored, messages)
    if not members:
        raise unavailable()
    return Batch(batch_id, row.version, members)


@router.get("/{source_id}/{batch_id}")
def get_batch(source_id: UUID, batch_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
              version: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None) -> BatchView | Redirect:
    with owner_scope(db, identity, request, response, source_id) as scope:
        latest = latest_versions(db, scope)
        batch = find_batch(db, scope, latest.get(batch_id), version)
        if isinstance(batch, Redirect):
            return batch
        state = analysis_states(db, scope, [batch], latest, request)[(batch.id, batch.version)]
        return batch.view(scope, project_name(db, scope), state, current=batch.version == latest[batch_id].version)


@router.get("/{source_id}/{batch_id}/analysis")
def get_analysis(source_id: UUID, batch_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
                 version: Annotated[int, Query(gt=0, le=2**31 - 1)]) -> ResultView:
    with owner_scope(db, identity, request, response, source_id) as scope:
        result = load_result(db, scope, batch_id, version)
        if result is None:
            raise unavailable()
        return result


@router.get("/{source_id}/{batch_id}/analysis/status")
def analysis_status(source_id: UUID, batch_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
                    version: Annotated[int, Query(gt=0, le=2**31 - 1)]) -> AnalysisStatus:
    with owner_scope(db, identity, request, response, source_id) as scope:
        latest = latest_versions(db, scope)
        batch = find_batch(db, scope, latest.get(batch_id), version)
        if isinstance(batch, Redirect):
            raise unavailable()
        scope.protect(batch.members)
        state = analysis_states(db, scope, [batch], latest, request)[(batch.id, version)]
        if state != "ready":
            return AnalysisStatus(state=state)
        result = load_result(db, scope, batch_id, version)
        return AnalysisStatus(state="ready", result=result) if result is not None else AnalysisStatus(state="discarded")


@router.post("/{source_id}/{batch_id}/analysis")
def start_analysis(source_id: UUID, batch_id: UUID, command: AnalysisCommand, db: Db, identity: MutationIdentity,
                   request: Request, response: Response) -> dict[str, str]:
    with owner_scope(db, identity, request, response, source_id) as scope:
        latest = latest_versions(db, scope).get(batch_id)
        if latest is None:
            raise unavailable()
        if latest.version != command.version or isinstance(find_batch(db, scope, latest, command.version), Redirect):
            raise stale()
        runner: WebBatchRunner | None = request.app.state.batch_runner
        if runner is None or not runner.configured(*scope.key):
            raise HTTPException(409, {"code": "analysis_not_started"})
    # The runner takes its own connections with the owner lock before the source lock.
    db.rollback()
    factory = cast(sessionmaker[Session], request.app.state.session_factory)
    try:
        remote = db.info.get("remote_owner")
        state = runner.run(factory, identity, source_id, batch_id, command.version,
                           current=remote.current if remote else None)
    except HTTPException:
        raise
    except WebPreparationUnavailable:
        raise HTTPException(409, {"code": "analysis_not_started"}) from None
    except ProbeUnavailable:
        raise HTTPException(409, "Local batch analysis approval must be checked") from None
    except PILOT_ERRORS:
        raise HTTPException(503, "Local batch analysis is unavailable") from None
    active_owner_session(db, identity.token_digest)
    return {"state": state}
