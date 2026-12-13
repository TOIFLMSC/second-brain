from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.capture_models import Job, RetiredJobStage, Revision, Source
from second_brain.policy import EvidenceRef
from second_brain.retention_access import operational_visible, retention_observed, retention_visible
from second_brain.revocation_journal import JournalSnapshot
from second_brain.telegram.models import TelegramBinding

LEASE_TIME = timedelta(seconds=30)
MAX_ATTEMPTS = 3
LOCAL_PREPARATION = "prepare_local"
PREPARATION_STAGES = ("prepare", LOCAL_PREPARATION)
OCR_ANALYSIS = "ocr_analysis"
LINKED_ANALYSIS = "linked_analysis"
TELEGRAM_PHOTO_PREFIX = "telegram_photo:"
TELEGRAM_PDF_PREFIX = "telegram_pdf:"
TELEGRAM_PDF_ANALYSIS_PREFIX = "telegram_pdf_analysis:"


@dataclass(frozen=True)
class Lease:
    workspace_id: UUID
    job_id: UUID
    source_id: UUID
    revision_id: UUID
    policy_ref: UUID
    token: UUID
    attempts: int
    stage: str = "prepare"
    generation: int = 0


def media_job() -> ColumnElement[bool]:
    return or_(
        Job.stage == OCR_ANALYSIS,
        Job.stage.startswith(TELEGRAM_PHOTO_PREFIX, autoescape=True),
        Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True),
        Job.stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX, autoescape=True),
    )


def visible_job(snapshot: JournalSnapshot, *, now: datetime) -> ColumnElement[bool]:
    denied_sources = {entry.source_id for entry in snapshot.entries} | snapshot.scope_denials
    denied_documents = select(Revision.id).where(
        Revision.workspace_id == Job.workspace_id, Revision.source_id == Job.source_id,
        Revision.id == Job.revision_id,
        tuple_(Revision.source_id, Revision.document_id).in_(snapshot.document_denials),
    ).correlate(Job).exists()
    allowed = and_(Job.source_id.not_in(denied_sources), ~denied_documents)
    if not snapshot.retention:
        return allowed
    observed = retention_observed(snapshot, Revision)
    retained = select(Revision.id).join(
        Source, (Source.workspace_id == Revision.workspace_id) & (Source.id == Revision.source_id),
    ).where(
        Revision.workspace_id == Job.workspace_id, Revision.source_id == Job.source_id,
        Revision.id == Job.revision_id,
        retention_visible(snapshot, observed, Source.kind, now=now, use="material"),
        or_(~media_job(), retention_visible(snapshot, observed, Source.kind, now=now, use="media_derived")),
        or_(Job.stage != LINKED_ANALYSIS, retention_visible(snapshot, observed, Source.kind, now=now, use="derived")),
    ).correlate(Job).exists()
    return and_(allowed, retained, operational_visible(snapshot, Job.created_at, now=now))


def enqueue_ocr_analysis(db: Session, ref: EvidenceRef, *, now: datetime) -> None:
    enqueue_analysis_update(db, ref, OCR_ANALYSIS, now=now)


def retired_job_key(ref: EvidenceRef, stage: str) -> tuple[UUID, UUID, UUID, str]:
    return ref.scope.workspace_id, ref.scope.source_id, ref.revision_id, stage


def enqueue_analysis_update(db: Session, ref: EvidenceRef, stage: str, *, now: datetime) -> None:
    scope = ref.scope
    retired = db.get(RetiredJobStage, retired_job_key(ref, stage))
    db.execute(insert(Job).values(
        workspace_id=scope.workspace_id, id=uuid4(), source_id=scope.source_id,
        revision_id=ref.revision_id, policy_ref=scope.policy_ref, stage=stage,
        state="ready", attempts=0, generation=1 if retired is None else retired.generation + 1,
        available_at=now, created_at=now,
    ).on_conflict_do_update(
        index_elements=["workspace_id", "source_id", "revision_id", "stage"],
        set_={
            "generation": Job.generation + 1, "state": "ready", "attempts": 0, "available_at": now, "created_at": now,
            "lease_key": None, "lease_until": None, "last_error": None,
        },
    )).close()


def enqueue_telegram_photo(db: Session, ref: EvidenceRef, message_id: int, *, now: datetime) -> None:
    enqueue_once(db, ref, f"{TELEGRAM_PHOTO_PREFIX}{message_id}", now=now)


def enqueue_telegram_pdf(
    db: Session, ref: EvidenceRef, message_id: int, *, now: datetime, analysis: bool = False,
) -> None:
    prefix = TELEGRAM_PDF_ANALYSIS_PREFIX if analysis else TELEGRAM_PDF_PREFIX
    enqueue_once(db, ref, f"{prefix}{message_id}", now=now)


def enqueue_once(db: Session, ref: EvidenceRef, stage: str, *, now: datetime) -> None:
    """The caller holds the source lock shared with retention cleanup."""
    scope = ref.scope
    if db.get(RetiredJobStage, retired_job_key(ref, stage)) is not None:
        return
    db.execute(insert(Job).values(
        workspace_id=scope.workspace_id, id=uuid4(), source_id=scope.source_id,
        revision_id=ref.revision_id, policy_ref=scope.policy_ref, stage=stage,
        state="ready", attempts=0, available_at=now, created_at=now,
    ).on_conflict_do_nothing(index_elements=["workspace_id", "source_id", "revision_id", "stage"])).close()


def telegram_job_message(stage: str, prefix: str) -> int | None:
    if not stage.startswith(prefix):
        return None
    suffix = stage[len(prefix):]
    if not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 10:
        return None
    message_id = int(suffix)
    return message_id if 0 < message_id <= 2**31 - 1 else None


def claim(
    db: Session, *, now: datetime, snapshot: JournalSnapshot | None = None,
    ocr_sources: frozenset[UUID] = frozenset(),
    linked_sources: frozenset[UUID] | None = frozenset(),
    photo_sources: frozenset[UUID] | None = None,
    pdf_sources: frozenset[UUID] | None = None,
    native_pdf_analysis_sources: frozenset[UUID] = frozenset(),
    slow_analysis_sources: frozenset[UUID] = frozenset(),
    pdf_scan_sources: frozenset[UUID] = frozenset(),
) -> Lease | None:
    # Only the dedicated Telegram reader can claim a photo job. Its lease
    # covers two remote verifications, the bounded stream and local OCR.
    linked_stage = Job.stage == LINKED_ANALYSIS
    if linked_sources is not None:
        linked_stage = and_(linked_stage, Job.source_id.in_(linked_sources))
    active_binding = select(TelegramBinding.source_id).where(
        TelegramBinding.workspace_id == Job.workspace_id,
        TelegramBinding.source_id == Job.source_id,
        TelegramBinding.policy_ref == Job.policy_ref,
        TelegramBinding.paused.is_(False),
        TelegramBinding.blocked_reason.is_(None),
    ).correlate(Job).exists()
    stages = or_(
        Job.stage.in_(PREPARATION_STAGES), and_(Job.stage == OCR_ANALYSIS, Job.source_id.in_(ocr_sources)), linked_stage,
        and_(Job.stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX, autoescape=True),
             Job.source_id.in_(native_pdf_analysis_sources), active_binding),
    )
    lease_time = LEASE_TIME
    if photo_sources is not None or pdf_sources is not None:
        stages = and_(active_binding, or_(
            and_(Job.stage.startswith(TELEGRAM_PHOTO_PREFIX, autoescape=True),
                 Job.source_id.in_(photo_sources or ())),
            and_(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True),
                 Job.source_id.in_(pdf_sources or ())),
        ))
        lease_time = timedelta(seconds=90)
    row_query = (
        select(Job)
        .where(
            stages,
            or_(
                and_(Job.state == "ready", Job.available_at <= now),
                and_(Job.state == "running", Job.lease_until <= now),
                and_(Job.state == "failed", Job.last_error == "pdf_text_unavailable",
                     Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True),
                     Job.source_id.in_(pdf_scan_sources)),
            )
        )
        .order_by(Job.available_at, Job.workspace_id, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if snapshot is not None:
        row_query = row_query.where(visible_job(snapshot, now=now))
    while row := db.scalar(row_query):
        if row.state == "failed":
            row.attempts = 0  # The source newly permits an OCR attempt for this text-only failure.
        if row.attempts >= MAX_ATTEMPTS:
            row.state = "failed"
            row.last_error = "lease_expired"
            row.lease_until = None
            row.lease_key = None
            db.flush()
            continue
        lease_key = uuid4()
        row.state = "running"
        row.attempts += 1
        row.lease_key = lease_key
        row.lease_until = now + (timedelta(seconds=90) if row.source_id in slow_analysis_sources else lease_time)
        db.flush()
        return Lease(
            row.workspace_id,
            row.id,
            row.source_id,
            row.revision_id,
            row.policy_ref,
            lease_key,
            row.attempts,
            row.stage,
            row.generation,
        )
    return None


def settle(
    db: Session,
    lease: Lease,
    *,
    now: datetime | None = None,
    state: str,
    reason: str | None = None,
    delay: timedelta = timedelta(),
    refund_attempt: bool = False,
) -> bool:
    timepoint = now if now is not None else func.clock_timestamp()
    result = db.scalar(
        update(Job)
        .where(
            Job.workspace_id == lease.workspace_id,
            Job.id == lease.job_id,
            Job.source_id == lease.source_id,
            Job.revision_id == lease.revision_id,
            Job.policy_ref == lease.policy_ref,
            Job.stage == lease.stage,
            Job.generation == lease.generation,
            Job.state == "running",
            Job.lease_key == lease.token,
            Job.lease_until > timepoint,
        )
        .values(
            state=state,
            lease_key=None,
            lease_until=None,
            last_error=reason,
            available_at=timepoint + delay,
            attempts=Job.attempts - 1 if refund_attempt else Job.attempts,
        )
        .returning(Job.id)
    )
    return result is not None


def owns_lease(db: Session, lease: Lease, snapshot: JournalSnapshot | None = None, *, now: datetime | None = None) -> bool:
    timepoint = now if now is not None else datetime.now(UTC)
    query = select(Job.id).where(
        Job.workspace_id == lease.workspace_id, Job.id == lease.job_id,
        Job.source_id == lease.source_id, Job.revision_id == lease.revision_id, Job.policy_ref == lease.policy_ref,
        Job.stage == lease.stage, Job.generation == lease.generation,
        Job.state == "running", Job.lease_key == lease.token, Job.lease_until > func.clock_timestamp(),
    )
    if snapshot is not None:
        query = query.where(operational_visible(snapshot, Job.created_at, now=timepoint))
    return db.scalar(query) is not None


def job_operation_visible(db: Session, lease: Lease, snapshot: JournalSnapshot, *, now: datetime) -> bool:
    if not snapshot.retention:
        return True
    return db.scalar(select(Job.id).where(
        Job.workspace_id == lease.workspace_id, Job.id == lease.job_id,
        operational_visible(snapshot, Job.created_at, now=now),
    )) is not None


def complete(db: Session, lease: Lease, *, now: datetime | None = None) -> bool:
    return settle(db, lease, now=now, state="done")


def retry(db: Session, lease: Lease, *, now: datetime | None = None) -> bool:
    if lease.attempts >= MAX_ATTEMPTS:
        return settle(db, lease, now=now, state="failed", reason="retry_limit")
    backoff = timedelta(seconds=5 * 2 ** (lease.attempts - 1))
    return settle(db, lease, now=now, state="ready", reason="transient_error", delay=backoff)


def failed_jobs(db: Session, workspace_id: UUID, snapshot: JournalSnapshot, *, limit: int = 50) -> list[Job]:
    return list(
        db.scalars(
            select(Job)
            .where(Job.workspace_id == workspace_id, Job.state == "failed", visible_job(snapshot, now=datetime.now(UTC)))
            .order_by(Job.available_at.desc(), Job.id)
            .limit(limit)
        )
    )
