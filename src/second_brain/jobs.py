from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from second_brain.capture_models import Job

LEASE_TIME = timedelta(seconds=30)
MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class Lease:
    workspace_id: UUID
    job_id: UUID
    source_id: UUID
    revision_id: UUID
    policy_ref: UUID
    token: UUID
    attempts: int


def claim(db: Session, *, now: datetime) -> Lease | None:
    row_query = (
        select(Job)
        .where(
            or_(
                and_(Job.state == "ready", Job.available_at <= now),
                and_(Job.state == "running", Job.lease_until <= now),
            )
        )
        .order_by(Job.available_at, Job.workspace_id, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    while row := db.scalar(row_query):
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
        row.lease_until = now + LEASE_TIME
        db.flush()
        return Lease(
            row.workspace_id,
            row.id,
            row.source_id,
            row.revision_id,
            row.policy_ref,
            lease_key,
            row.attempts,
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


def complete(db: Session, lease: Lease, *, now: datetime | None = None) -> bool:
    return settle(db, lease, now=now, state="done")


def retry(db: Session, lease: Lease, *, now: datetime | None = None) -> bool:
    if lease.attempts >= MAX_ATTEMPTS:
        return settle(db, lease, now=now, state="failed", reason="retry_limit")
    backoff = timedelta(seconds=5 * 2 ** (lease.attempts - 1))
    return settle(db, lease, now=now, state="ready", reason="transient_error", delay=backoff)


def failed_jobs(db: Session, workspace_id: UUID, *, limit: int = 50) -> list[Job]:
    return list(
        db.scalars(
            select(Job)
            .where(Job.workspace_id == workspace_id, Job.state == "failed")
            .order_by(Job.available_at.desc(), Job.id)
            .limit(limit)
        )
    )
