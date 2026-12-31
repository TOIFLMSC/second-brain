"""Lease registered RSS checks and commit captures together with their coverage."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import HttpUrl, SecretStr
from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.orm import Session, sessionmaker

from second_brain.auth import active_owner_session
from second_brain.capture_models import Grant, Source
from second_brain.captures import Envelope, capture, capture_digest, digest
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.retention_access import operational_expired
from second_brain.retention_policy import rss_content_removal
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal, is_revoked
from second_brain.rss_fetch import Feed, FeedRead, FeedValidators, RssFetcher
from second_brain.rss_models import RssCheck, RssEdition, RssSubscription
from second_brain.source_access import load_grant, lock_source, try_lock_source

READ_EVERY = timedelta(minutes=30)
MAX_COVERAGE_STEP = timedelta(minutes=45)
LEASE_FOR = timedelta(seconds=30)
SUCCESS = {"first", "updated", "unchanged"}
type PollMode = Literal["reference", "analyze"]
type PollResult = Literal["checked", "not_available", "busy", "superseded"]


@dataclass(frozen=True)
class RssLease:
    scope: CaptureScope
    id: UUID
    address: str
    generation: int
    validators: FeedValidators


def bound_mode(db: Session, snapshot: JournalSnapshot, row: RssSubscription, now: datetime) -> AccessMode:
    if row.address is None or is_revoked(snapshot, row.source_id):
        return AccessMode.DENY
    scope = CaptureScope(row.workspace_id, row.source_id, row.policy_ref)
    requested = AccessMode(row.mode)
    return admit(scope, requested, load_grant(db, scope, source_kind="rss"), now=now).mode


def claim_poll(
    factory: sessionmaker[Session], config: JournalConfig, workspace: UUID, source: UUID,
    *, manual: bool, owner_token: str | None,
) -> RssLease | PollResult:
    with factory.begin() as db:
        if not try_lock_source(db, workspace, source):
            return "busy"
        journal, snapshot = checked_journal(db, config, workspace)
        now = datetime.now(UTC)
        if owner_token is not None:
            active_owner_session(db, owner_token)
        row = db.get(RssSubscription, (workspace, source))
        if row is None or row.address is None or row.paused or bound_mode(db, snapshot, row, now) != row.mode:
            return "not_available"
        if not manual and (row.due_at > now or row.redirect_blocked):
            return "not_available"
        if row.lease_until is not None and row.lease_until > now:
            return "busy"
        validators = FeedValidators()
        if row.sample_keys is not None and row.last_success is not None and not operational_expired(
            snapshot, row.last_success, now=now,
        ):
            validators = FeedValidators(row.etag, row.last_modified)
        scope = CaptureScope(workspace, source, row.policy_ref)
        lease = RssLease(scope, uuid4(), row.address, row.generation, validators)
        with journal.guard_epoch(snapshot.epoch):
            if row.lease_until is not None:
                # The previous worker disappeared before recording its result.
                row.state = "failed"
                row.sequence += 1
                row.last_attempt = row.lease_until
                db.add(RssCheck(workspace_id=workspace, source_id=source, sequence=row.sequence,
                                generation=row.generation, checked_at=row.lease_until, outcome="failed"))
            row.lease_id, row.lease_until = lease.id, now + LEASE_FOR
            db.commit()
        return lease


def live_poll(
    db: Session, snapshot: JournalSnapshot, lease: RssLease, now: datetime,
) -> RssSubscription | None:
    scope = lease.scope
    row = db.get(RssSubscription, (scope.workspace_id, scope.source_id), populate_existing=True)
    if (row is None or row.lease_id != lease.id or row.lease_until is None or row.lease_until <= now
            or row.address != lease.address or row.generation != lease.generation or row.policy_ref != scope.policy_ref
            or row.paused or bound_mode(db, snapshot, row, now) != row.mode):
        return None
    return row


def ingest_feed(db: Session, row: RssSubscription, feed: Feed, config: JournalConfig,
                snapshot: JournalSnapshot, now: datetime) -> int:
    workspace, source = row.workspace_id, row.source_id
    existing = {edition.entry_key: edition for edition in db.scalars(select(RssEdition).where(
        RssEdition.workspace_id == workspace, RssEdition.source_id == source,
        RssEdition.entry_key.in_([item.key for item in feed.items]),
    ))}
    mode: PollMode = "analyze" if row.mode == "analyze" else "reference"
    changes = 0
    for item in feed.items:
        note = item.body if mode == "analyze" else None
        fingerprint = digest(item.title, item.origin, note)
        previous = existing.get(item.key)
        if previous is not None and previous.digest == fingerprint:
            continue
        external = f"rss:{item.key}"
        origin = HttpUrl(item.origin)
        content_key = capture_digest(mode, str(origin), note, local_only=False, provenance=fingerprint)
        if rss_content_removal(source, external, content_key) in snapshot.removed:
            continue
        receipt, _ = capture(db, workspace, Envelope(
            source_id=source, policy_ref=row.policy_ref, external_key=external,
            delivery_key=f"rss:{row.sequence}:{item.key}", source_order=row.sequence,
            occurred_at=min(item.published_at or now, now), origin=origin,
            owner_selected=False, operation=mode, note=SecretStr(note) if note is not None else None,
            title=item.title,
        ), config, source_kind="rss", content_provenance=fingerprint)
        if receipt.status == "denied":
            raise HTTPException(409, "RSS grant changed during capture")
        if receipt.status == "expired":
            continue
        if previous is None:
            db.add(RssEdition(workspace_id=workspace, source_id=source, entry_key=item.key, digest=fingerprint))
        else:
            previous.digest = fingerprint
        changes += receipt.status == "accepted"
    return changes


def record_read(
    db: Session, snapshot: JournalSnapshot, row: RssSubscription, result: FeedRead, config: JournalConfig, now: datetime,
) -> None:
    floor = max((position for (source, kind, _), position in snapshot.removal_bounds.items()
                 if source == row.source_id and kind in ("edition", "observation")), default=0)
    row.sequence = max(row.sequence, floor) + 1
    row.last_attempt = now
    row.due_at = now + READ_EVERY
    row.lease_id, row.lease_until = None, None
    previous_keys = row.sample_keys
    reusable = row.last_success is not None and not operational_expired(snapshot, row.last_success, now=now)
    covered_from = None
    if result.outcome == "read" and result.feed is not None or (
        result.outcome == "not_modified" and reusable and previous_keys is not None
    ):
        changes = 0
        if result.feed is not None:
            changes = ingest_feed(db, row, result.feed, config, snapshot, now)
            row.sample_keys = sorted(item.key for item in result.feed.items)
        keys = row.sample_keys or []
        overlap = previous_keys is not None and (not previous_keys and not keys or bool(set(previous_keys).intersection(keys)))
        if (row.state in SUCCESS and reusable and row.last_success is not None
                and timedelta(0) < now - row.last_success <= MAX_COVERAGE_STEP and overlap):
            covered_from = row.last_success
        row.state = "first" if row.first_success is None else "updated" if changes else "unchanged"
        row.first_success = row.first_success or now
        row.last_success = now
        row.etag, row.last_modified = result.validators.etag, result.validators.last_modified
        row.redirect_blocked = False
    else:
        row.state = result.outcome if result.outcome in ("invalid", "redirect", "failed") else "invalid"
        if row.state in ("invalid", "redirect"):
            row.etag, row.last_modified = None, None
        if row.state == "redirect":
            row.redirect_blocked = True
    db.add(RssCheck(workspace_id=row.workspace_id, source_id=row.source_id, sequence=row.sequence,
                    generation=row.generation, checked_at=now, covered_from=covered_from, outcome=row.state))


def poll_feed(
    factory: sessionmaker[Session], config: JournalConfig, fetcher: RssFetcher, workspace: UUID, source: UUID,
    *, manual: bool = False, owner_token: str | None = None,
) -> PollResult:
    lease = claim_poll(factory, config, workspace, source, manual=manual, owner_token=owner_token)
    if not isinstance(lease, RssLease):
        return lease

    def allowed() -> bool:
        with factory.begin() as db:
            journal, snapshot = checked_journal(db, config, workspace)
            with journal.guard_epoch(snapshot.epoch):
                if owner_token is not None:
                    try:
                        active_owner_session(db, owner_token)
                    except HTTPException:
                        return False
                return live_poll(db, snapshot, lease, datetime.now(UTC)) is not None

    result = fetcher.read(lease.address, allowed, lease.validators)
    with factory.begin() as db:
        lock_source(db, workspace, source)
        journal, snapshot = checked_journal(db, config, workspace)
        now = datetime.now(UTC)
        row = live_poll(db, snapshot, lease, now)
        if row is None:
            return "superseded"
        if owner_token is not None:
            active_owner_session(db, owner_token)
        if result.outcome == "stopped":
            row.lease_id, row.lease_until = None, None
            return "superseded"
        record_read(db, snapshot, row, result, config, now)
        # capture() also reads the journal. Hold the epoch fence through the final database commit.
        with journal.guard_epoch(snapshot.epoch):
            if owner_token is not None:
                active_owner_session(db, owner_token)
            db.commit()
    return "checked"


def run_due_feed(factory: sessionmaker[Session], config: JournalConfig, fetcher: RssFetcher) -> bool:
    now = datetime.now(UTC)
    position = tuple_(RssSubscription.due_at, RssSubscription.source_id, RssSubscription.workspace_id)
    candidates = select(RssSubscription.due_at, RssSubscription.source_id, RssSubscription.workspace_id).join(Grant, and_(
        Grant.workspace_id == RssSubscription.workspace_id, Grant.source_id == RssSubscription.source_id,
        Grant.id == RssSubscription.policy_ref,
    )).join(Source, and_(Source.workspace_id == Grant.workspace_id, Source.id == Grant.source_id)).where(
        RssSubscription.due_at <= now, RssSubscription.paused.is_(False), RssSubscription.redirect_blocked.is_(False),
        Grant.starts_at <= now, Grant.expires_at > now, Grant.revoked_at.is_(None), Grant.mode != "deny",
        Source.kind == "rss", Source.enabled.is_(True), Source.is_public.is_(True),
        or_(RssSubscription.lease_until.is_(None), RssSubscription.lease_until <= now),
    ).order_by(RssSubscription.due_at, RssSubscription.source_id, RssSubscription.workspace_id).limit(16)
    last: tuple[datetime, UUID, UUID] | None = None
    while True:
        with factory.begin() as db:
            due = list(db.execute(candidates if last is None else candidates.where(position > last)))
        if not due:
            return False
        for checked, source, workspace in due:
            if poll_feed(factory, config, fetcher, workspace, source) == "checked":
                return True
            last = (checked, source, workspace)


def pause_feed(row: RssSubscription, paused: bool, now: datetime) -> None:
    if row.paused == paused:
        return
    row.generation += 1
    row.paused = paused
    row.state = "paused" if paused else "pending" if row.first_success is None else "resumed"
    row.due_at = now
    row.lease_id, row.lease_until = None, None
    row.etag, row.last_modified, row.sample_keys = None, None, None
