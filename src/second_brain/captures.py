from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from typing import Annotated, Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
)
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import (
    Capture,
    Document,
    PilotSourceGrant,
    RetiredDelivery,
    RetiredPosition,
    Revision,
)
from second_brain.db import Db
from second_brain.jobs import (
    LOCAL_PREPARATION,
    enqueue_once,
    enqueue_telegram_pdf,
    enqueue_telegram_photo,
    failed_jobs,
)
from second_brain.pilot_approval import private_origin
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, SourceGrant, admit
from second_brain.projects import (
    Name,
    active_confirmed_snapshots,
    lock_project,
    project_digest,
    require_active_project,
)
from second_brain.retention_access import evidence_retained, lock_retention_policy, positions_after
from second_brain.retention_policy import RemovalKey, expired
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import checked_journal, is_revoked, publication_deleted
from second_brain.settings import Settings
from second_brain.source_access import (
    PilotIntake,
    load_grant,
    load_telegram_intake_grant,
    lock_source,
)
from second_brain.telegram.models import TelegramBinding, TelegramCapturePdf, TelegramCapturePhoto
from second_brain.telegram.normalize import PdfReference, PhotoReference

router = APIRouter(prefix="/captures")
OpaqueKey = Annotated[str, StringConstraints(min_length=1, max_length=255, pattern=r"^[ -~]+$")]


PERSONAL_INPUT_HOST = "telegram-input.invalid"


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
    title: Name | None = None
    project_id: UUID | None = None


class Receipt(BaseModel):
    capture_id: UUID | None
    status: str
    late: bool


type CaptureKind = Literal["manual", "telegram", "rss"]


def expired_receipt(source_kind: CaptureKind) -> tuple[Receipt, bool]:
    # The reader must keep advancing a verified range even when a replay has expired.
    return Receipt(capture_id=None, status="denied" if source_kind == "manual" else "expired", late=False), False


class FailedCaptureJob(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    stage: str
    attempts: int
    last_error: str | None


def digest(*values: object) -> str:
    return sha256(dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def capture_digest(mode: str, origin: str, body: str | None, *, local_only: bool, provenance: str | None) -> str:
    key = digest(mode, origin, body)
    if local_only:
        key = digest(key, "local_only")
    return digest(key, provenance) if provenance is not None else key


def media_content_key(base: str, photos: tuple[PhotoReference, ...], pdfs: tuple[PdfReference, ...]) -> str:
    if photos:
        base = digest(base, [item.fingerprint() for item in photos])
    if pdfs:
        base = digest(base, "telegram_pdf", [item.fingerprint() for item in pdfs])
    return base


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
    ref = EvidenceRef(CaptureScope(revision.workspace_id, revision.source_id, revision.policy_ref), revision.id)
    enqueue_once(db, ref, LOCAL_PREPARATION if revision.local_only else "prepare", now=now)


def matches(revision: Revision, content_key: str, policy_ref: UUID) -> bool:
    return revision.digest == content_key and revision.policy_ref == policy_ref


def capture(
    db: Session, workspace_id: UUID, envelope: Envelope, config: JournalConfig | None,
    *, manual_request_id: UUID | None = None,
    local_only: bool = False,
    source_kind: CaptureKind = "manual",
    telegram_topic_id: int | None = None,
    delivery_provenance: str | None = None,
    content_provenance: str | None = None,
    photos: tuple[PhotoReference, ...] = (),
    pdfs: tuple[PdfReference, ...] = (),
    album_retention_start: datetime | None = None,
    pilot: PilotIntake | None = None,
) -> tuple[Receipt, bool]:
    scope = CaptureScope(workspace_id, envelope.source_id, envelope.policy_ref)
    retention_kind: Literal["telegram", "manual"] = "telegram" if source_kind == "telegram" else "manual"
    lock_source(db, workspace_id, scope.source_id)
    if pilot is not None:
        lock_retention_policy(db, workspace_id)
    _, snapshot = checked_journal(db, config, workspace_id)
    if is_revoked(snapshot, scope.source_id):
        return Receipt(capture_id=None, status="denied", late=False), False
    if pilot is not None and (
        source_kind != "telegram" or envelope.external_key != f"telegram:{pilot.message_id}"
        or envelope.operation != AccessMode.ANALYZE.value or photos or pdfs or album_retention_start is not None
    ):
        return Receipt(capture_id=None, status="denied", late=False), False

    def request_grant(target: CaptureScope) -> SourceGrant | None:
        if source_kind == "telegram":
            admitted = load_telegram_intake_grant(db, target, pilot=pilot, project_id=envelope.project_id)
            if admitted is not None and pilot is not None:
                restriction = db.get(PilotSourceGrant, (target.workspace_id, target.source_id))
                binding = db.get(TelegramBinding, (target.workspace_id, target.source_id))
                policy = snapshot.retention[-1] if snapshot.retention else None
                if restriction is None or binding is None:
                    return None
                if restriction.private_topic_id is not None:
                    if telegram_topic_id != restriction.private_topic_id:
                        return None
                    expected_origin = private_origin(restriction.peer_id, restriction.private_topic_id, pilot.message_id)
                elif binding.username is not None:
                    expected_origin = f"https://t.me/{binding.username.lower()}/{pilot.message_id}"
                else:
                    return None
                if (
                    policy is None or (policy.version, policy.rules.digest)
                    != (restriction.retention_version, restriction.retention_digest)
                    or str(envelope.origin) != expected_origin
                    or publication_deleted(snapshot, restriction.peer_kind, restriction.peer_id, pilot.message_id)
                    or tuple((item.project_id, item.revision, project_digest(item))
                             for item in active_confirmed_snapshots(db, workspace_id))
                    != ((restriction.project_id, restriction.project_revision, restriction.project_digest),)
                ):
                    return None
            return admitted
        return load_grant(db, target, source_kind=source_kind)

    # Scoped evidence stays local until a dedicated pilot runner verifies live dispatch.
    local_only = local_only or pilot is not None
    now = datetime.now(UTC)
    age_key = RemovalKey.for_value(scope.source_id, "observation", envelope.external_key, envelope.source_order)
    inherited_age = snapshot.observation_ages.get(age_key)
    retention_start = min(age for age in (album_retention_start, inherited_age, now) if age is not None)
    retired_media = inherited_age is not None and expired(snapshot.retention, inherited_age, retention_kind, "media", now=now)
    if photos and source_kind != "telegram":
        raise ValueError("Photo references require a trusted Telegram observation")
    if pdfs and source_kind != "telegram":
        raise ValueError("PDF references require a trusted Telegram observation")
    existing = db.scalar(select(Capture).where(
        Capture.workspace_id == workspace_id, Capture.source_id == scope.source_id,
        Capture.delivery_key == envelope.delivery_key,
    ))
    missing_photos = bool(photos and existing is not None and db.scalar(select(TelegramCapturePhoto.message_id).where(
        TelegramCapturePhoto.workspace_id == workspace_id, TelegramCapturePhoto.source_id == scope.source_id,
        TelegramCapturePhoto.revision_id == existing.revision_id,
    ).limit(1)) is None)
    missing_pdfs = bool(pdfs and existing is not None and db.scalar(select(TelegramCapturePdf.message_id).where(
        TelegramCapturePdf.workspace_id == workspace_id, TelegramCapturePdf.source_id == scope.source_id,
        TelegramCapturePdf.revision_id == existing.revision_id,
    ).limit(1)) is None)
    original_photos, original_pdfs = photos, pdfs
    # Compare legacy receipts without media, or the original fingerprint after media cleanup.
    photos = () if missing_photos or retired_media else photos
    pdfs = () if missing_pdfs or retired_media else pdfs
    operation = AccessMode.ANALYZE if photos or pdfs else AccessMode(envelope.operation)
    if retired_media and (original_photos or original_pdfs) and not (envelope.note and envelope.note.get_secret_value()):
        operation = AccessMode.REFERENCE
    grant = request_grant(scope)
    admission = admit(scope, operation, grant, now=now)
    if admission.denied:
        return Receipt(capture_id=None, status="denied", late=False), False
    if expired(snapshot.retention, retention_start, retention_kind, "material", now=now):
        return expired_receipt(source_kind)
    delivery = RemovalKey.for_value(scope.source_id, "delivery", envelope.delivery_key)
    if (
        delivery in snapshot.removed
        or RemovalKey.for_value(scope.source_id, "edition", envelope.external_key, envelope.source_order) in snapshot.removed
        or db.get(RetiredDelivery, (workspace_id, scope.source_id, delivery.digest)) is not None
    ):
        return expired_receipt(source_kind)

    if envelope.origin.scheme != "https" or envelope.origin.username or envelope.origin.password:
        raise HTTPException(422, "Capture origin must use HTTPS without credentials")
    body = None
    if admission.mode is AccessMode.ANALYZE:
        body = envelope.note.get_secret_value() if envelope.note is not None else None
        has_media = bool(original_photos or original_pdfs)
        if body is None and has_media:
            body = ""
        if body is None or (not body and not local_only and not has_media) or "\0" in body:
            raise HTTPException(422, "Analysis requires a valid note")

    origin = str(envelope.origin)
    occurred = envelope.occurred_at.astimezone(UTC)
    title = envelope.title if admission.mode is AccessMode.ANALYZE or source_kind == "rss" else None
    base_content_key = capture_digest(admission.mode.value, origin, body, local_only=local_only, provenance=content_provenance)

    def receipt_for(content_key: str) -> str:
        key = digest(
            envelope.external_key, envelope.source_order, occurred.isoformat(), scope.policy_ref.hex,
            envelope.owner_selected, content_key,
        )
        if title is not None or envelope.project_id is not None:
            key = digest(key, title, str(envelope.project_id))
        return digest(key, delivery_provenance) if delivery_provenance is not None else key

    content_key = media_content_key(base_content_key, photos, pdfs)
    receipt_key = receipt_for(content_key)
    if existing is not None:
        original_scope = CaptureScope(workspace_id, scope.source_id, existing.policy_ref)
        ref = EvidenceRef(original_scope, existing.revision_id)
        if not evidence_retained(db, snapshot, ref, "material", now=now):
            return expired_receipt(source_kind)
        matching = existing.receipt_digest == receipt_key
        if not matching and (missing_photos or missing_pdfs or retired_media) and not evidence_retained(
            db, snapshot, ref, "media", now=now,
        ):
            original_body = envelope.note.get_secret_value() if envelope.note is not None else ""
            original_base = digest(AccessMode.ANALYZE.value, origin, original_body)
            if content_provenance is not None:
                original_base = digest(original_base, content_provenance)
            for candidate_photos in {photos, original_photos}:
                for candidate_pdfs in {pdfs, original_pdfs}:
                    matching |= existing.receipt_digest == receipt_for(
                        media_content_key(original_base, candidate_photos, candidate_pdfs),
                    )
        if not matching or existing.manual_request_id != manual_request_id:
            raise HTTPException(409, "Delivery key was already used")
        return Receipt(capture_id=existing.id, status=existing.status, late=existing.late), True

    if envelope.project_id is not None:
        require_active_project(lock_project(db, workspace_id, envelope.project_id))
        _, snapshot = checked_journal(db, config, workspace_id)
        now = datetime.now(UTC)
        if album_retention_start is None and inherited_age is None:
            retention_start = now
        admission = admit(scope, operation, request_grant(scope), now=now)
        if admission.denied or is_revoked(snapshot, scope.source_id):
            return Receipt(capture_id=None, status="denied", late=False), False
        if expired(snapshot.retention, retention_start, retention_kind, "material", now=now):
            return expired_receipt(source_kind)
    document = db.scalar(
        select(Document).where(
            Document.workspace_id == workspace_id,
            Document.source_id == scope.source_id,
            Document.external_key == envelope.external_key,
        )
    )
    if document is None:
        bounds = snapshot.removal_bounds
        floor = max(
            bounds.get((scope.source_id, "edition", age_key.digest), -1),
            bounds.get((scope.source_id, "observation", age_key.digest), -1),
        )
        document = Document(
            id=uuid4(),
            workspace_id=workspace_id,
            source_id=scope.source_id,
            external_key=envelope.external_key,
            retention_watermark=floor if floor >= 0 else None,
        )
        db.add(document)
        db.flush()

    history = document_revisions(workspace_id, scope.source_id, document.id)
    if db.get(RetiredPosition, (workspace_id, scope.source_id, document.id, envelope.source_order)) is not None:
        return expired_receipt(source_kind)
    same_order = history.where(Revision.source_order == envelope.source_order)
    existing_order = db.scalar(
        same_order.order_by(Revision.observed_at.desc(), Revision.id).limit(1)
    )
    if existing_order is not None:
        original_scope = CaptureScope(workspace_id, scope.source_id, existing_order.policy_ref)
        if not evidence_retained(db, snapshot, EvidenceRef(original_scope, existing_order.id), "material", now=now):
            return expired_receipt(source_kind)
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
            retention_start=retention_start if retention_start != now else None,
            history_pruned=inherited_age is not None,
            mode=admission.mode.value,
            origin=origin,
            local_only=local_only,
            telegram_topic_id=telegram_topic_id,
            body=body,
            digest=content_key,
        )
        predecessor = predecessor_as_of(db, revision, as_of=now)
        revision.observed_predecessor_id = predecessor.id if predecessor else None
        # Retain each observed source order so late deliveries can reveal an A → B → A transition.
        unchanged = (
            predecessor is not None and matches(predecessor, content_key, scope.policy_ref)
            and not db.scalar(select(positions_after(
                workspace_id, scope.source_id, document.id, predecessor.source_order, before=envelope.source_order,
            )))
        )
        db.add(revision)
        db.flush()
        analyze_media = not expired(snapshot.retention, retention_start, retention_kind, "media_derived", now=now)
        for item in photos:
            db.add(TelegramCapturePhoto(
                workspace_id=workspace_id, source_id=scope.source_id, revision_id=revision.id,
                policy_ref=scope.policy_ref, message_id=item.message_id, photo_id=item.photo_id,
                grouped_id=item.grouped_id, edited_at=item.edited_at,
            ))
            if analyze_media:
                enqueue_telegram_photo(db, EvidenceRef(scope, revision.id), item.message_id, now=now)
        db.add_all(TelegramCapturePdf(
            workspace_id=workspace_id, source_id=scope.source_id, revision_id=revision.id,
            policy_ref=scope.policy_ref, message_id=item.message_id, document_id=item.document_id,
            grouped_id=item.grouped_id, edited_at=item.edited_at, size=item.size,
        ) for item in pdfs)
        if not unchanged and (grant is None or not grant.private_pilot_only):
            enqueue_preparation(db, revision, now=now)
            if analyze_media:
                for pdf in pdfs:
                    enqueue_telegram_pdf(db, EvidenceRef(scope, revision.id), pdf.message_id, now=now)
            if successor is not None and not matches(successor, content_key, scope.policy_ref):
                successor_scope = CaptureScope(workspace_id, scope.source_id, successor.policy_ref)
                successor_grant = request_grant(successor_scope)
                if not admit(successor_scope, AccessMode.ANALYZE, successor_grant, now=now).denied:
                    enqueue_preparation(db, successor, now=now)
                    for message_id in db.scalars(select(TelegramCapturePdf.message_id).where(
                        TelegramCapturePdf.workspace_id == workspace_id,
                        TelegramCapturePdf.source_id == scope.source_id,
                        TelegramCapturePdf.revision_id == successor.id,
                        TelegramCapturePdf.policy_ref == successor.policy_ref,
                    )):
                        enqueue_telegram_pdf(db, EvidenceRef(successor_scope, successor.id), message_id, now=now)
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
        project_id=envelope.project_id,
        title=title,
        manual_request_id=manual_request_id,
        status="unchanged" if unchanged else "accepted",
        late=successor is not None or bool(db.scalar(select(
            positions_after(workspace_id, scope.source_id, document.id, envelope.source_order),
        ))),
    )
    db.add(row)
    return Receipt(capture_id=row.id, status=row.status, late=row.late), False


@router.post("", status_code=201)
def post_capture(
    envelope: Envelope, db: Db, identity: MutationIdentity, response: Response, request: Request,
) -> Receipt:
    config = cast(Settings, request.app.state.settings).revocations
    receipt, duplicate = capture(db, identity.workspace_id, envelope, config)
    if receipt.status == "denied":
        response.status_code = 403
    else:
        db.commit()
        if duplicate:
            response.status_code = 200
    return receipt


@router.get("/jobs/failed")
def list_failed_jobs(db: Db, identity: OwnerIdentity, request: Request) -> list[FailedCaptureJob]:
    config = cast(Settings, request.app.state.settings).revocations
    _, snapshot = checked_journal(db, config, identity.workspace_id)
    return [
        FailedCaptureJob.model_validate(job) for job in failed_jobs(db, identity.workspace_id, snapshot)
    ]
