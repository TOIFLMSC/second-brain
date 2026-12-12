from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
)
from sqlalchemy import Select, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import Capture, Document, Grant, Job, Revision, Source
from second_brain.db import Db
from second_brain.jobs import failed_jobs
from second_brain.policy import AccessMode, CaptureScope, SourceGrant, admit

router = APIRouter(prefix="/captures")
OpaqueKey = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[ -~]+$")]


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    policy_ref: UUID
    external_key: OpaqueKey
    delivery_key: OpaqueKey
    source_order: int = Field(strict=True, ge=0, le=2**63 - 1)
    occurred_at: AwareDatetime
    origin: HttpUrl
    owner_selected: bool = Field(strict=True)
    operation: Literal["reference", "analyze"]
    note: SecretStr | None = Field(default=None, max_length=50_000)


class Receipt(BaseModel):
    capture_id: UUID | None
    status: str
    late: bool


class FailedCaptureJob(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    stage: str
    attempts: int
    last_error: str | None


def lock_source(db: Session, workspace_id: UUID, source_id: UUID) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:source:{workspace_id}:{source_id}"},
    ).close()


def load_grant(
    db: Session, scope: CaptureScope, *, manual_only: bool = False
) -> SourceGrant | None:
    source = db.get(Source, (scope.workspace_id, scope.source_id))
    if source is None or (manual_only and source.kind != "manual"):
        return None
    grant = db.get(Grant, (scope.workspace_id, scope.source_id, scope.policy_ref))
    if grant is None:
        return None
    return SourceGrant(
        scope,
        source.is_public,
        source.enabled,
        AccessMode(grant.mode),
        grant.starts_at,
        grant.expires_at,
        grant.revoked_at,
    )


def digest(*values: object) -> str:
    return sha256(dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def document_revisions(
    workspace_id: UUID, source_id: UUID, document_id: UUID
) -> Select[tuple[Revision]]:
    return select(Revision).where(
        Revision.workspace_id == workspace_id,
        Revision.source_id == source_id,
        Revision.document_id == document_id,
    )


def predecessor_as_of(db: Session, revision: Revision, *, as_of: datetime) -> Revision | None:
    history = document_revisions(revision.workspace_id, revision.source_id, revision.document_id)
    return db.scalar(
        history.where(Revision.source_order < revision.source_order, Revision.observed_at <= as_of)
        .order_by(Revision.source_order.desc(), Revision.observed_at.desc(), Revision.id)
        .limit(1)
    )


def enqueue_preparation(db: Session, revision: Revision, *, now: datetime) -> None:
    if revision.mode != AccessMode.ANALYZE.value:
        return
    db.execute(
        insert(Job)
        .values(
            id=uuid4(),
            workspace_id=revision.workspace_id,
            source_id=revision.source_id,
            revision_id=revision.id,
            policy_ref=revision.policy_ref,
            stage="prepare",
            state="ready",
            attempts=0,
            available_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["workspace_id", "source_id", "revision_id", "stage"],
        )
    )


def matches(revision: Revision, content_key: str, policy_ref: UUID) -> bool:
    return revision.digest == content_key and revision.policy_ref == policy_ref


def capture(db: Session, workspace_id: UUID, envelope: Envelope) -> tuple[Receipt, bool]:
    scope = CaptureScope(workspace_id, envelope.source_id, envelope.policy_ref)
    lock_source(db, workspace_id, scope.source_id)
    now = datetime.now(UTC)
    operation = AccessMode(envelope.operation)
    admission = admit(scope, operation, load_grant(db, scope, manual_only=True), now=now)
    if admission.denied:
        return Receipt(capture_id=None, status="denied", late=False), False

    if envelope.origin.scheme != "https" or envelope.origin.username or envelope.origin.password:
        raise HTTPException(422, "Capture origin must use HTTPS without credentials")
    body = None
    if admission.mode is AccessMode.ANALYZE:
        body = envelope.note.get_secret_value() if envelope.note else None
        if not body or "\0" in body:
            raise HTTPException(422, "Analysis requires a valid note")

    origin = str(envelope.origin)
    occurred = envelope.occurred_at.astimezone(UTC)
    content_key = digest(admission.mode.value, origin, body)
    receipt_key = digest(
        envelope.external_key,
        envelope.source_order,
        occurred.isoformat(),
        scope.policy_ref.hex,
        envelope.owner_selected,
        content_key,
    )
    existing = db.scalar(
        select(Capture).where(
            Capture.workspace_id == workspace_id,
            Capture.source_id == scope.source_id,
            Capture.delivery_key == envelope.delivery_key,
        )
    )
    if existing is not None:
        if existing.receipt_digest != receipt_key:
            raise HTTPException(409, "Delivery key was already used")
        return Receipt(capture_id=existing.id, status=existing.status, late=existing.late), True

    document = db.scalar(
        select(Document).where(
            Document.workspace_id == workspace_id,
            Document.source_id == scope.source_id,
            Document.external_key == envelope.external_key,
        )
    )
    if document is None:
        document = Document(
            id=uuid4(),
            workspace_id=workspace_id,
            source_id=scope.source_id,
            external_key=envelope.external_key,
        )
        db.add(document)
        db.flush()

    history = document_revisions(workspace_id, scope.source_id, document.id)
    same_order = history.where(Revision.source_order == envelope.source_order)
    existing_order = db.scalar(
        same_order.order_by(Revision.observed_at.desc(), Revision.id).limit(1)
    )
    if existing_order is not None and (
        existing_order.digest != content_key or existing_order.occurred_at != occurred
    ):
        raise HTTPException(409, "Source revision order was already used")
    successor = db.scalar(
        history.where(Revision.source_order > envelope.source_order)
        .order_by(Revision.source_order, Revision.observed_at.desc(), Revision.id)
        .limit(1)
    )
    revision = db.scalar(same_order.where(Revision.policy_ref == scope.policy_ref))
    if revision is not None:
        unchanged = True
    else:
        revision = Revision(
            workspace_id=workspace_id,
            source_id=scope.source_id,
            document_id=document.id,
            id=uuid4(),
            policy_ref=scope.policy_ref,
            source_order=envelope.source_order,
            occurred_at=occurred,
            observed_at=now,
            mode=admission.mode.value,
            origin=origin,
            body=body,
            digest=content_key,
        )
        predecessor = predecessor_as_of(db, revision, as_of=now)
        revision.observed_predecessor_id = predecessor.id if predecessor else None
        # Retain each observed source order so late deliveries can reveal an A → B → A transition.
        unchanged = predecessor is not None and matches(predecessor, content_key, scope.policy_ref)
        db.add(revision)
        db.flush()
        if not unchanged:
            enqueue_preparation(db, revision, now=now)
            if successor is not None and not matches(successor, content_key, scope.policy_ref):
                successor_scope = CaptureScope(workspace_id, scope.source_id, successor.policy_ref)
                successor_grant = load_grant(db, successor_scope, manual_only=True)
                if not admit(successor_scope, AccessMode.ANALYZE, successor_grant, now=now).denied:
                    enqueue_preparation(db, successor, now=now)
    row = Capture(
        id=uuid4(),
        workspace_id=workspace_id,
        source_id=scope.source_id,
        revision_id=revision.id,
        policy_ref=scope.policy_ref,
        document_id=document.id,
        delivery_key=envelope.delivery_key,
        receipt_digest=receipt_key,
        source_order=envelope.source_order,
        occurred_at=occurred,
        observed_at=now,
        owner_selected=envelope.owner_selected,
        status="unchanged" if unchanged else "accepted",
        late=successor is not None,
    )
    db.add(row)
    return Receipt(capture_id=row.id, status=row.status, late=row.late), False


@router.post("", status_code=201)
def post_capture(
    envelope: Envelope, db: Db, identity: MutationIdentity, response: Response
) -> Receipt:
    receipt, duplicate = capture(db, identity.workspace_id, envelope)
    if receipt.status == "denied":
        response.status_code = 403
    else:
        db.commit()
        if duplicate:
            response.status_code = 200
    return receipt


@router.get("/jobs/failed")
def list_failed_jobs(db: Db, identity: OwnerIdentity) -> list[FailedCaptureJob]:
    return [FailedCaptureJob.model_validate(job) for job in failed_jobs(db, identity.workspace_id)]
