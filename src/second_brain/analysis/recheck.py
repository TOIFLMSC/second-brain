"""Recheck one authorized linked page on a durable, opt-in cadence."""

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.linked import (
    current_linked_citations,
    linked_observations,
    observation_scope,
    record_recheck,
)
from second_brain.analysis.pdf import PDF_TYPE
from second_brain.analysis.processor import can_analyze
from second_brain.capture_models import Grant, Revision, Source
from second_brain.db import Owner
from second_brain.decision_models import LinkedRecheck, ProposalContent, ProposalDocument
from second_brain.policy import CaptureScope, EvidenceRef
from second_brain.proposal_store import eligible_revision, material_change_after
from second_brain.retention_access import proposal_uses_media, retention_observed, retention_visible
from second_brain.revocation_journal import JournalConfig, JournalSnapshot, JournalUnavailable
from second_brain.revoke import checked_journal, proposal_available
from second_brain.source_access import try_lock_source
from second_brain.telegram.models import TelegramBinding

logger = logging.getLogger(__name__)
LEASE_DURATION = timedelta(seconds=45)
RETRY_DELAY = timedelta(minutes=30)


@dataclass(frozen=True)
class RecheckRuntime:
    sources: frozenset[UUID]
    fetcher: DocumentFetcher
    interval: timedelta = timedelta(days=1)

    def __post_init__(self) -> None:
        if not self.sources or not timedelta(minutes=15) <= self.interval <= timedelta(days=7):
            raise ValueError("Linked rechecks require source IDs and an interval between 15 minutes and 7 days")

    @classmethod
    def from_env(cls) -> "RecheckRuntime":
        fetcher = DocumentFetcher.from_env()
        if fetcher is None:
            raise ValueError("Linked rechecks require SECOND_BRAIN_DOCUMENT_HOSTS")
        raw_sources = os.environ.get("SECOND_BRAIN_LINKED_RECHECK_SOURCES", "")
        sources = frozenset(UUID(value.strip()) for value in raw_sources.split(",") if value.strip())
        minutes = int(os.environ.get("SECOND_BRAIN_LINKED_RECHECK_INTERVAL_MINUTES", "1440"))
        return cls(sources, fetcher, timedelta(minutes=minutes))


@dataclass(frozen=True)
class RecheckLease:
    evidence: EvidenceRef
    requested_url: str
    token: UUID

    @property
    def key(self) -> tuple[UUID, UUID, UUID, str]:
        scope = self.evidence.scope
        return scope.workspace_id, scope.source_id, self.evidence.revision_id, self.requested_url


def claim_recheck(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, runtime: RecheckRuntime, now: datetime,
) -> RecheckLease | None:
    # A missing scheduling row is due one interval after the original fetch.
    # This discovers existing citations as well as additions after startup.
    keys = (ProposalContent.source_id, ProposalContent.revision_id, ProposalContent.policy_ref,
            ProposalDocument.requested_url)
    due = func.coalesce(LinkedRecheck.next_due, func.min(ProposalDocument.fetched_at) + runtime.interval)
    observed = retention_observed(snapshot, Revision)
    candidates = db.execute(current_linked_citations().with_only_columns(*keys).join(Revision, and_(
        Revision.workspace_id == ProposalContent.workspace_id, Revision.source_id == ProposalContent.source_id,
        Revision.id == ProposalContent.revision_id, Revision.policy_ref == ProposalContent.policy_ref,
    )).join(Source, and_(
        Source.workspace_id == Revision.workspace_id, Source.id == Revision.source_id,
    )).join(Grant, and_(
        Grant.workspace_id == Revision.workspace_id, Grant.source_id == Revision.source_id,
        Grant.id == Revision.policy_ref,
    )).outerjoin(TelegramBinding, and_(
        TelegramBinding.workspace_id == Revision.workspace_id, TelegramBinding.source_id == Revision.source_id,
    )).outerjoin(LinkedRecheck, and_(
        LinkedRecheck.workspace_id == Revision.workspace_id, LinkedRecheck.source_id == Revision.source_id,
        LinkedRecheck.revision_id == Revision.id, LinkedRecheck.policy_ref == Revision.policy_ref,
        LinkedRecheck.requested_url == ProposalDocument.requested_url,
    )).where(
        Revision.workspace_id == workspace_id, Revision.source_id.in_(runtime.sources), Revision.mode == "analyze",
        func.split_part(ProposalDocument.requested_url, "/", 3).in_(runtime.fetcher.hosts),
        or_(literal(runtime.fetcher.allow_pdf), ProposalDocument.media_type != PDF_TYPE),
        Revision.source_id.not_in({entry.source_id for entry in snapshot.entries} | snapshot.scope_denials),
        tuple_(Revision.source_id, Revision.document_id).not_in(snapshot.document_denials),
        Source.enabled, Source.is_public, Grant.mode == "analyze", Grant.revoked_at.is_(None),
        Grant.starts_at <= now, Grant.expires_at > now, ~material_change_after(Revision),
        retention_visible(snapshot, observed, Source.kind, now=now, use="derived"),
        or_(~proposal_uses_media(), retention_visible(snapshot, observed, Source.kind, now=now, use="media")),
        or_(Source.kind != "telegram", and_(
            TelegramBinding.policy_ref == Revision.policy_ref, TelegramBinding.paused.is_(False),
            TelegramBinding.blocked_reason.is_(None),
        )),
        or_(LinkedRecheck.lease_until.is_(None), LinkedRecheck.lease_until <= now),
    ).group_by(*keys, LinkedRecheck.next_due).having(due <= now).order_by(due, *keys).limit(8)).all()
    for source_id, revision_id, policy_ref, url in candidates:
        if not try_lock_source(db, workspace_id, source_id):
            continue
        revision = db.get(Revision, (workspace_id, source_id, revision_id))
        if revision is None:
            continue
        lease_key = uuid4()
        claimed = db.scalar(insert(LinkedRecheck).values(
            workspace_id=workspace_id, source_id=source_id, revision_id=revision_id, policy_ref=policy_ref,
            requested_url=url, next_due=now, lease_key=lease_key, lease_until=now + LEASE_DURATION,
        ).on_conflict_do_update(
            index_elements=["workspace_id", "source_id", "revision_id", "requested_url"],
            set_={"lease_key": lease_key, "lease_until": now + LEASE_DURATION},
            where=and_(
                LinkedRecheck.policy_ref == policy_ref, LinkedRecheck.next_due <= now,
                or_(LinkedRecheck.lease_until.is_(None), LinkedRecheck.lease_until <= now),
            ),
        ).returning(LinkedRecheck.lease_key))
        if claimed == lease_key:
            return RecheckLease(
                EvidenceRef(CaptureScope(workspace_id, source_id, policy_ref), revision_id), url, lease_key,
            )
    return None


def held_recheck(lease: RecheckLease) -> ColumnElement[bool]:
    return and_(
        tuple_(LinkedRecheck.workspace_id, LinkedRecheck.source_id,
               LinkedRecheck.revision_id, LinkedRecheck.requested_url) == lease.key,
        LinkedRecheck.policy_ref == lease.evidence.scope.policy_ref,
        LinkedRecheck.lease_key == lease.token, LinkedRecheck.lease_until > func.clock_timestamp(),
    )


def allowed_citation(
    db: Session, config: JournalConfig, lease: RecheckLease,
) -> tuple[ProposalDocument, int] | None:
    evidence = lease.evidence
    scope = evidence.scope
    if not can_analyze(db, config, evidence):
        return None
    if db.scalar(select(LinkedRecheck.lease_key).where(held_recheck(lease))) is None:
        return None
    binding = db.get(TelegramBinding, (scope.workspace_id, scope.source_id), populate_existing=True)
    if binding is not None and binding.paused:
        return None
    revision = db.get(Revision, (scope.workspace_id, scope.source_id, evidence.revision_id))
    if revision is None or not eligible_revision(db, revision):
        return None
    citation = db.scalar(current_linked_citations().where(
        observation_scope(scope.workspace_id, scope.source_id, evidence.revision_id, scope.policy_ref),
        ProposalDocument.requested_url == lease.requested_url,
    ).order_by(ProposalDocument.observation.desc(), ProposalDocument.fetched_at.desc(), ProposalDocument.idea_id)
        .limit(1))
    if citation is None:
        return None
    _, snapshot = checked_journal(db, config, scope.workspace_id)
    content = db.get(ProposalContent, (scope.workspace_id, citation.idea_id, citation.version))
    if content is None or not proposal_available(db, snapshot, content, now=datetime.now(UTC)):
        return None
    return citation, binding.generation if binding is not None else 0


def finish_recheck(db: Session, lease: RecheckLease, outcome: str, delay: timedelta) -> LinkedRecheck | None:
    now = datetime.now(UTC)
    return db.scalar(update(LinkedRecheck).where(held_recheck(lease)).values(
        next_due=now + delay, lease_key=None, lease_until=None, last_checked_at=now, outcome=outcome,
    ).returning(LinkedRecheck))


def citation_key(citation: ProposalDocument) -> tuple[UUID, int, int]:
    return citation.idea_id, citation.version, citation.ordinal


def recheck_lease(
    factory: sessionmaker[Session], config: JournalConfig, runtime: RecheckRuntime, lease: RecheckLease,
) -> None:
    with factory.begin() as db:
        allowed = allowed_citation(db, config, lease)
        if allowed is None:
            finish_recheck(db, lease, "ineligible", runtime.interval)
            return
        document, binding_generation = allowed
        initial_citation = citation_key(document)
        latest = linked_observations(db, lease.evidence).get(lease.requested_url)
        baseline = latest.generation if latest is not None else 0

    def still_allowed() -> bool:
        with factory.begin() as db:
            checked = allowed_citation(db, config, lease)
            return (checked is not None and checked[1] == binding_generation
                    and citation_key(checked[0]) == initial_citation)

    def pdf_allowed() -> bool:
        with factory.begin() as db:
            return can_analyze(db, config, lease.evidence, use="media_derived")

    observed = runtime.fetcher.collect_urls(
        (lease.requested_url,), still_allowed, source_id=lease.evidence.scope.source_id, pdf_allowed=pdf_allowed,
    )
    with factory.begin() as db:
        checked = allowed_citation(db, config, lease)
        if checked is None or checked[1] != binding_generation:
            finish_recheck(db, lease, "ineligible", runtime.interval)
            return
        current = linked_observations(db, lease.evidence)
        latest = current.get(lease.requested_url)
        if (latest.generation if latest else 0) != baseline or citation_key(checked[0]) != initial_citation:
            finish_recheck(db, lease, "conflict", min(runtime.interval, RETRY_DELAY))
            return
        if not observed:
            finish_recheck(db, lease, "unavailable", min(runtime.interval, RETRY_DELAY))
            return
        if observed[0].media_type == PDF_TYPE and not can_analyze(db, config, lease.evidence, use="media_derived"):
            finish_recheck(db, lease, "unavailable", min(runtime.interval, RETRY_DELAY))
            return
        citation = checked[0]
        # Settle the lease before writing evidence, in the same transaction.
        state = finish_recheck(db, lease, "unchanged", runtime.interval)
        if state is not None:
            outcomes = record_recheck(db, lease.evidence, (citation,), {lease.requested_url: observed[0]},
                                      current, background=True)
            state.outcome = outcomes[citation.ordinal]


def run_recheck_once(
    factory: sessionmaker[Session], config: JournalConfig, runtime: RecheckRuntime,
) -> bool:
    try:
        with factory.begin() as db:
            workspace_id = db.scalar(select(Owner.workspace_id))
            if workspace_id is None:
                return False
            _, snapshot = checked_journal(db, config, workspace_id)
            lease = claim_recheck(db, workspace_id, snapshot, runtime, now=datetime.now(UTC))
        if lease is None:
            return False
        recheck_lease(factory, config, runtime, lease)
    except (JournalUnavailable, OperationalError):
        logger.warning("Linked recheck postponed because local storage is unavailable")
        return False
    return True
