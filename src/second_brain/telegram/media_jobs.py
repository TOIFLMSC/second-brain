"""Verify the revision and Telegram scope for a leased attachment."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.capture_models import Revision
from second_brain.db import Owner
from second_brain.jobs import Lease, claim, owns_lease
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.proposal_store import eligible_revision
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import checked_journal, evidence_available
from second_brain.source_access import lock_source, pilot_restriction
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.normalize import Peer, PeerKind, Role, SourceRule


@dataclass(frozen=True)
class MediaScope:
    ref: EvidenceRef
    generation: int
    peer: Peer
    rule: SourceRule


def claim_media(
    db: Session, config: JournalConfig | None, *,
    photo_sources: frozenset[UUID] | None = None, pdf_sources: frozenset[UUID] | None = None,
    pdf_scan_sources: frozenset[UUID] = frozenset(),
) -> Lease | None:
    owner = db.scalar(select(Owner.workspace_id))
    if owner is None:
        return None
    _, snapshot = checked_journal(db, config, owner)
    return claim(db, now=datetime.now(UTC), snapshot=snapshot, photo_sources=photo_sources, pdf_sources=pdf_sources,
                 pdf_scan_sources=pdf_scan_sources)


def media_scope(
    db: Session, config: JournalConfig | None, lease: Lease, allowed_sources: frozenset[UUID],
) -> MediaScope | None:
    ref = EvidenceRef(CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref), lease.revision_id)
    if lease.source_id not in allowed_sources:
        return None
    lock_source(db, lease.workspace_id, lease.source_id)
    binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id), populate_existing=True)
    if (binding is None or binding.username is None or binding.policy_ref != lease.policy_ref
            or binding.paused or pilot_restriction(db, binding) is not None):
        return None
    revision = db.get(Revision, (lease.workspace_id, lease.source_id, lease.revision_id))
    if revision is None or not eligible_revision(db, revision):
        return None
    _, snapshot = checked_journal(db, config, lease.workspace_id)
    if not evidence_available(db, snapshot, [ref], AccessMode.ANALYZE, now=datetime.now(UTC), use="media_derived"):
        return None
    if not owns_lease(db, lease, snapshot):
        return None
    rule = SourceRule(
        binding.peer_id, binding.username, Role(binding.role), binding.since, binding.topic_id,
        binding.owner_id, frozenset(binding.allowed_authors), binding.paused,
    )
    peer = Peer(binding.peer_id, binding.username, PeerKind(binding.peer_kind), True, binding.forum)
    return MediaScope(ref, binding.generation, peer, rule)


def superseded_media(db: Session, lease: Lease) -> bool:
    lock_source(db, lease.workspace_id, lease.source_id)
    revision = db.get(Revision, (lease.workspace_id, lease.source_id, lease.revision_id))
    return revision is not None and not eligible_revision(db, revision)
