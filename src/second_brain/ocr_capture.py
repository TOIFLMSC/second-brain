"""Authorize local screenshot recognition and preserve each text edition."""

import asyncio
from _thread import LockType
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, field_validator
from sqlalchemy import Select, distinct, func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from second_brain.analysis.ocr import (
    IMAGE_FORMATS,
    MAX_IMAGE_BYTES,
    MAX_LINES,
    LineText,
    OCREngine,
    OCRInputError,
    OCRLine,
    OCRUnavailable,
    prepare_image,
    validate_lines,
)
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.auth import Identity, MutationIdentity, OwnerIdentity, active_owner_session
from second_brain.capture_models import Capture, Revision
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.jobs import enqueue_ocr_analysis
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.proposal_store import eligible_revision
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import can_publish
from second_brain.source_access import current_binding

router = APIRouter(prefix="/captures/{capture_id}/ocr", tags=["OCR"])
MAX_IMAGES = 10
UPLOAD_SECONDS = 12
ImageDigest = Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")]


class OCRView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    image_digest: str
    revision_id: UUID
    version: int
    media_type: str
    width: int
    height: int
    engine_version: str
    created_at: AwareDatetime
    lines: list[OCRLine]

    @field_validator("created_at")
    @classmethod
    def utc_time(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Corrections(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(strict=True, gt=0, le=2**31 - 1)
    lines: dict[PositiveInt, LineText] = Field(min_length=1, max_length=MAX_LINES)


def allowed_capture(
    db: Session, config: JournalConfig | None, workspace_id: UUID, capture_id: UUID,
    *, current: bool = False,
) -> EvidenceRef:
    capture = db.scalar(select(Capture).where(
        Capture.workspace_id == workspace_id, Capture.id == capture_id,
    ))
    if capture is None:
        raise HTTPException(404, "Capture unavailable for OCR")
    ref = EvidenceRef(
        CaptureScope(workspace_id, capture.source_id, capture.policy_ref), capture.revision_id,
    )
    if not can_publish(db, config, [ref], AccessMode.ANALYZE):
        raise HTTPException(404, "Capture unavailable for OCR")
    if current:
        if not current_binding(db, ref.scope):
            raise HTTPException(404, "Capture unavailable for OCR under the current scope")
        revision = db.get(Revision, (workspace_id, ref.scope.source_id, ref.revision_id))
        if revision is None or not eligible_revision(db, revision):
            raise HTTPException(409, "Capture has a newer edition")
    return ref


def snapshots(ref: EvidenceRef) -> Select[tuple[OCRSnapshot]]:
    return select(OCRSnapshot).where(
        OCRSnapshot.workspace_id == ref.scope.workspace_id,
        OCRSnapshot.source_id == ref.scope.source_id,
        OCRSnapshot.revision_id == ref.revision_id,
        OCRSnapshot.policy_ref == ref.scope.policy_ref,
    )


def ensure_upload_allowed(
    factory: sessionmaker[Session], config: JournalConfig | None, identity: Identity, capture_id: UUID,
) -> None:
    with factory.begin() as db:
        upload_capture(db, config, identity, capture_id)


def upload_capture(
    db: Session, config: JournalConfig | None, identity: Identity, capture_id: UUID,
) -> EvidenceRef:
    ref = allowed_capture(db, config, identity.workspace_id, capture_id, current=True)
    if active_owner_session(db, identity.token_digest).workspace_id != identity.workspace_id:
        raise HTTPException(401, "Owner session required")
    return ref


def original_or_capacity(
    db: Session, ref: EvidenceRef, digest: str, media_type: str,
) -> OCRSnapshot | None:
    original = db.scalar(snapshots(ref).where(
        OCRSnapshot.image_digest == digest, OCRSnapshot.version == 1,
    ))
    if original is not None:
        if original.media_type != media_type:
            raise OCRInputError("Image format does not match Content-Type")
        return original
    count = db.scalar(snapshots(ref).with_only_columns(func.count(distinct(OCRSnapshot.image_digest))))
    if count is not None and count >= MAX_IMAGES:
        raise HTTPException(409, "Too many images on this capture edition")
    return None


def extract_and_store(
    factory: sessionmaker[Session], config: JournalConfig | None, identity: Identity, capture_id: UUID,
    engine: OCREngine, data: bytearray, media_type: str,
) -> OCRView:
    digest = sha256(data).hexdigest()
    with factory.begin() as db:
        ref = upload_capture(db, config, identity, capture_id)
        original = original_or_capacity(db, ref, digest, media_type)
        if original is not None:
            return OCRView.model_validate(original)

    image = prepare_image(data, media_type)
    result = engine.recognize(image)
    validate_lines(result.lines)

    with factory.begin() as db:
        ref = upload_capture(db, config, identity, capture_id)
        original = original_or_capacity(db, ref, digest, media_type)
        if original is not None:
            return OCRView.model_validate(original)
        snapshot = OCRSnapshot(
            workspace_id=identity.workspace_id, source_id=ref.scope.source_id, revision_id=ref.revision_id,
            policy_ref=ref.scope.policy_ref, image_digest=digest, version=1, media_type=media_type,
            width=image.width, height=image.height, engine_version=result.engine_version,
            created_at=datetime.now(UTC), lines=[line.model_dump() for line in result.lines],
        )
        db.add(snapshot)
        enqueue_ocr_analysis(db, ref, now=snapshot.created_at)
        return OCRView.model_validate(snapshot)


@router.post("")
async def extract_ocr(
    capture_id: UUID, identity: MutationIdentity, request: Request, response: Response,
) -> OCRView:
    engine = cast(OCREngine | None, request.app.state.ocr_engine)
    if engine is None:
        raise HTTPException(503, "Local OCR is disabled")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type not in IMAGE_FORMATS:
        raise HTTPException(415, "Send image/png or image/jpeg")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(415, "Send uncompressed HTTP image bytes")
    lock = cast(LockType, request.app.state.ocr_lock)
    if not lock.acquire(blocking=False):
        raise HTTPException(429, "Local OCR is busy", headers={"Retry-After": "5"})
    try:
        factory = cast(sessionmaker[Session], request.app.state.session_factory)
        config = settings_for(request).revocations
        await run_in_threadpool(ensure_upload_allowed, factory, config, identity, capture_id)
        data = bytearray()
        async with asyncio.timeout(UPLOAD_SECONDS):
            async for chunk in request.stream():
                if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                    raise HTTPException(413, "Image exceeds the upload limit")
                data.extend(chunk)
        result = await run_in_threadpool(
            extract_and_store, factory, config, identity, capture_id, engine, data, media_type,
        )
    except OCRInputError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OCRUnavailable as exc:
        raise HTTPException(503, "Local OCR engine unavailable") from exc
    except TimeoutError as exc:
        raise HTTPException(408, "Image upload timed out") from exc
    except ClientDisconnect as exc:
        raise HTTPException(400, "Image upload disconnected") from exc
    finally:
        lock.release()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("")
def list_ocr(
    capture_id: UUID, identity: OwnerIdentity, db: Db, request: Request, response: Response,
) -> list[OCRView]:
    ref = allowed_capture(db, settings_for(request).revocations, identity.workspace_id, capture_id)
    latest = db.scalars(snapshots(ref).distinct(OCRSnapshot.image_digest)
                        .order_by(OCRSnapshot.image_digest, OCRSnapshot.version.desc()))
    response.headers["Cache-Control"] = "no-store"
    return [OCRView.model_validate(entry) for entry in latest]


@router.get("/{image_digest}")
def get_ocr(
    capture_id: UUID, image_digest: ImageDigest, identity: OwnerIdentity, db: Db, request: Request,
    response: Response, version: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
) -> OCRView:
    ref = allowed_capture(db, settings_for(request).revocations, identity.workspace_id, capture_id)
    query = snapshots(ref).where(OCRSnapshot.image_digest == image_digest)
    if version is not None:
        query = query.where(OCRSnapshot.version == version)
    current = db.scalar(query.order_by(OCRSnapshot.version.desc()).limit(1))
    if current is None:
        raise HTTPException(404, "OCR edition unavailable")
    response.headers["Cache-Control"] = "no-store"
    return OCRView.model_validate(current)


def corrected_lines(snapshot: OCRSnapshot, body: Corrections) -> list[dict[str, object]]:
    if max(body.lines) > len(snapshot.lines):
        raise HTTPException(422, "Unknown OCR line")
    lines = tuple(
        OCRLine.model_validate(
            line if index not in body.lines else {
                **line, "text": body.lines[index], "confidence": None, "state": "verified",
            },
        ) for index, line in enumerate(snapshot.lines, 1)
    )
    try:
        validate_lines(lines)
    except OCRInputError as exc:
        raise HTTPException(422, str(exc)) from exc
    return [line.model_dump() for line in lines]


@router.patch("/{image_digest}")
def correct_ocr(
    capture_id: UUID, image_digest: ImageDigest, body: Corrections, identity: MutationIdentity,
    db: Db, request: Request, response: Response,
) -> OCRView:
    ref = allowed_capture(db, settings_for(request).revocations, identity.workspace_id, capture_id, current=True)
    query = snapshots(ref).where(OCRSnapshot.image_digest == image_digest)
    latest = db.scalar(query.order_by(OCRSnapshot.version.desc()).limit(1))
    if latest is None:
        raise HTTPException(404, "OCR edition unavailable")
    response.headers["Cache-Control"] = "no-store"
    if latest.version != body.expected_version:
        if latest.version == body.expected_version + 1:
            previous = db.scalar(query.where(OCRSnapshot.version == body.expected_version))
            if previous is not None and corrected_lines(previous, body) == latest.lines:
                return OCRView.model_validate(latest)
        raise HTTPException(409, "OCR edition has changed")
    lines = corrected_lines(latest, body)
    if lines == latest.lines:
        return OCRView.model_validate(latest)
    correction = OCRSnapshot(
        workspace_id=latest.workspace_id, source_id=latest.source_id, revision_id=latest.revision_id,
        policy_ref=latest.policy_ref, image_digest=latest.image_digest, version=latest.version + 1,
        media_type=latest.media_type, width=latest.width, height=latest.height,
        engine_version=latest.engine_version, created_at=datetime.now(UTC), lines=lines,
    )
    db.add(correction)
    enqueue_ocr_analysis(db, ref, now=correction.created_at)
    db.commit()
    return OCRView.model_validate(correction)
