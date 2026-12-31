"""Use eligible lines from each image's latest immutable OCR edition."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.analysis.extract import Fragment, OCRReference
from second_brain.analysis.ocr import MAX_LINES, MAX_TEXT_CHARS, MIN_CONFIDENCE, OCRLine
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.redaction import redacted
from second_brain.policy import EvidenceRef


def screenshot_fragments(db: Session, ref: EvidenceRef, *, first_number: int) -> tuple[Fragment, ...]:
    scope = ref.scope
    latest = select(OCRSnapshot).where(
        OCRSnapshot.workspace_id == scope.workspace_id,
        OCRSnapshot.source_id == scope.source_id,
        OCRSnapshot.revision_id == ref.revision_id,
        OCRSnapshot.policy_ref == scope.policy_ref,
    ).distinct(OCRSnapshot.image_digest).order_by(OCRSnapshot.image_digest, OCRSnapshot.version.desc())
    fragments: list[Fragment] = []
    remaining = MAX_TEXT_CHARS
    for snapshot in sorted(db.scalars(latest), key=lambda row: (row.created_at, row.image_digest), reverse=True):
        lines = [OCRLine.model_validate(stored) for stored in snapshot.lines]
        # A low-confidence label can still identify a sensitive value on a
        # neighboring line. Mask the entire edition before filtering lines.
        masked = redacted("\n".join(line.text for line in lines)).split("\n")
        for ordinal, (line, safe_text) in enumerate(zip(lines, masked, strict=True), 1):
            if line.state != "verified" and (
                line.state != "recognized" or line.confidence is None or line.confidence < MIN_CONFIDENCE
            ):
                continue
            if len(line.text) + 1 > remaining or len(fragments) >= MAX_LINES:
                return tuple(fragments)
            fragments.append(Fragment(
                first_number + len(fragments), 0, line.text,
                OCRReference(snapshot.image_digest, snapshot.version, ordinal),
                safe_text,
            ))
            remaining -= len(line.text) + 1
    return tuple(fragments)
