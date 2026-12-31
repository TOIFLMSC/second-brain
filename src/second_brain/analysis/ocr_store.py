"""Persist OCR results under a caller-verified, locked capture revision."""

from datetime import UTC, datetime

from sqlalchemy import Select, distinct, func, select
from sqlalchemy.orm import Session

from second_brain.analysis.ocr import OCRInputError, PreparedImage, Recognition, validate_lines
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.capture_models import Revision
from second_brain.jobs import enqueue_ocr_analysis
from second_brain.policy import EvidenceRef

MAX_IMAGES = 10


class OCRCapacityError(OCRInputError):
    """The revision already contains the maximum number of images."""


def snapshots(ref: EvidenceRef) -> Select[tuple[OCRSnapshot]]:
    return select(OCRSnapshot).where(
        OCRSnapshot.workspace_id == ref.scope.workspace_id,
        OCRSnapshot.source_id == ref.scope.source_id,
        OCRSnapshot.revision_id == ref.revision_id,
        OCRSnapshot.policy_ref == ref.scope.policy_ref,
    )


def original_or_capacity(db: Session, ref: EvidenceRef, digest: str, media_type: str) -> OCRSnapshot | None:
    original = db.scalar(snapshots(ref).where(
        OCRSnapshot.image_digest == digest, OCRSnapshot.version == 1,
    ))
    if original is not None:
        if original.media_type != media_type:
            raise OCRInputError("Image format does not match Content-Type")
        return original
    count = db.scalar(snapshots(ref).with_only_columns(func.count(distinct(OCRSnapshot.image_digest))))
    if count is not None and count >= MAX_IMAGES:
        raise OCRCapacityError("Too many images on this capture edition")
    return None


def store_original(
    db: Session, ref: EvidenceRef, digest: str, media_type: str,
    image: PreparedImage, result: Recognition,
) -> OCRSnapshot:
    existing = original_or_capacity(db, ref, digest, media_type)
    if existing is not None:
        return existing
    revision = db.get(Revision, (ref.scope.workspace_id, ref.scope.source_id, ref.revision_id))
    if revision is None:
        raise OCRInputError("OCR revision unavailable")
    if result.lines or not revision.local_only:
        validate_lines(result.lines)
    snapshot = OCRSnapshot(
        workspace_id=ref.scope.workspace_id, source_id=ref.scope.source_id, revision_id=ref.revision_id,
        policy_ref=ref.scope.policy_ref, image_digest=digest, version=1, media_type=media_type,
        width=image.width, height=image.height, engine_version=result.engine_version,
        created_at=datetime.now(UTC), lines=[line.model_dump() for line in result.lines],
    )
    db.add(snapshot)
    if not revision.local_only:
        enqueue_ocr_analysis(db, ref, now=snapshot.created_at)
    return snapshot
