"""Commit observations and verified coverage from a trusted Telegram adapter."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

from pydantic import HttpUrl, SecretStr
from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.capture_models import Capture, Cursor, Document
from second_brain.captures import Envelope, capture, digest
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import can_publish, checked_journal, is_revoked
from second_brain.source_access import load_grant, lock_source
from second_brain.telegram.coverage import Coverage, VerifiedRange
from second_brain.telegram.models import TelegramBinding, TelegramObservation
from second_brain.telegram.normalize import (
    Intent,
    MessageKey,
    Observation,
    Peer,
    Role,
    SourceRule,
    Update,
    normalize,
    peer_stop_reason,
)


class CoverageChanged(Exception):
    """The batch must be read again under the current binding."""


@dataclass(frozen=True)
class ReadBatch:
    peer: Peer
    generation: int
    updates: tuple[Update, ...]
    verified: VerifiedRange | None = None
    start_after: int | None = None


@dataclass(frozen=True)
class ReadResult:
    coverage: Coverage | None
    accepted: int = 0
    repeats: int = 0
    stopped: str | None = None


def original_bindings(db: Session, workspace_id: UUID, batch: ReadBatch) -> dict[int, UUID]:
    peers = {event.original.peer_id for event in batch.updates if event.original is not None}
    if not peers:
        return {}
    rows = db.execute(
        select(TelegramBinding.peer_id, TelegramBinding.source_id).where(
            TelegramBinding.workspace_id == workspace_id,
            TelegramBinding.peer_id.in_(peers),
            TelegramBinding.topic_id.is_(None),
            TelegramBinding.role.in_(("feed", "editorial")),
            TelegramBinding.paused.is_(False),
            TelegramBinding.blocked_reason.is_(None),
        )
    ).all()
    result: dict[int, UUID] = {}
    ambiguous: set[int] = set()
    for peer_id, source_id in rows:
        if peer_id in result:
            ambiguous.add(peer_id)
        else:
            result[peer_id] = source_id
    return {peer_id: source_id for peer_id, source_id in result.items() if peer_id not in ambiguous}


def read_original(
    db: Session,
    config: JournalConfig | None,
    workspace_id: UUID,
    originals: dict[int, UUID],
    original: MessageKey | None,
) -> tuple[UUID | None, Capture | None]:
    if original is None:
        return None, None
    source_id = originals.get(original.peer_id)
    if source_id is None:
        return None, None
    binding = db.get(TelegramBinding, (workspace_id, source_id))
    if binding is None:
        return None, None
    scope = CaptureScope(workspace_id, source_id, binding.policy_ref)
    _, snapshot = checked_journal(db, config, workspace_id)
    if is_revoked(snapshot, source_id) or admit(
        scope, AccessMode.REFERENCE, load_grant(db, scope, source_kind="telegram"), now=datetime.now(UTC)
    ).denied:
        return None, None
    record = db.scalar(
        select(Capture).join(Document, and_(
            Document.workspace_id == Capture.workspace_id,
            Document.source_id == Capture.source_id,
            Document.id == Capture.document_id,
        )).where(
            Capture.workspace_id == workspace_id,
            Capture.source_id == source_id,
            Capture.policy_ref == binding.policy_ref,
            Document.external_key == f"telegram:{original.message_id}",
        ).order_by(Capture.source_order.desc(), Capture.observed_at.desc(), Capture.id).limit(1)
    )
    if record is None:
        return source_id, None
    if not can_publish(db, config, [EvidenceRef(scope, record.revision_id)], AccessMode.REFERENCE):
        return None, None
    return source_id, record


def remember_observation(
    db: Session,
    changes: Observation,
    scope: CaptureScope,
    capture_id: UUID,
    original_source_id: UUID | None,
    original: Capture | None,
    *,
    duplicate: bool,
    provenance: str,
) -> None:
    observation = db.get(TelegramObservation, (scope.workspace_id, scope.source_id, capture_id))
    origin_peer = changes.original.peer_id if changes.original else None
    origin_message = changes.original.message_id if changes.original else None
    reply_to = changes.reply_to.message_id if changes.reply_to else None
    if observation is not None:
        if observation.provenance_digest != provenance:
            raise CoverageChanged("The repeated delivery has different provenance")
        if original_source_id is not None and observation.original_source_id in (None, original_source_id):
            observation.original_source_id = original_source_id
            observation.original_peer_id = origin_peer
            observation.original_message_id = origin_message
            if observation.original_capture_id is None and original is not None:
                observation.original_capture_id = original.id
        return
    if duplicate:
        # A4 and its observation were written together. A missing observation may have been purged.
        return
    db.execute(
        insert(TelegramObservation).values(
            workspace_id=scope.workspace_id, source_id=scope.source_id, capture_id=capture_id,
            message_id=changes.place.message_id, topic_id=changes.topic_id, intent=changes.intent.value,
            provenance_digest=provenance,
            original_peer_id=origin_peer if original_source_id else None,
            original_message_id=origin_message if original_source_id else None,
            original_source_id=original_source_id,
            original_capture_id=original.id if original else None,
            reply_to_message_id=reply_to,
        ).on_conflict_do_nothing(
            index_elements=["workspace_id", "source_id", "capture_id"]
        )
    )


def read_batch(
    db: Session, workspace_id: UUID, source_id: UUID, config: JournalConfig | None, batch: ReadBatch
) -> ReadResult:
    """The caller commits the entire result or rolls it back on conflict."""
    originals = original_bindings(db, workspace_id, batch)
    for participant in sorted({source_id, *originals.values()}):
        lock_source(db, workspace_id, participant)
    _, snapshot = checked_journal(db, config, workspace_id)
    if original_bindings(db, workspace_id, batch) != originals:
        raise CoverageChanged("Original bindings changed before capture")
    binding = db.get(TelegramBinding, (workspace_id, source_id), populate_existing=True)
    if binding is None:
        return ReadResult(None, stopped="source_unavailable")
    if binding.generation != batch.generation:
        raise CoverageChanged("Source settings changed before capture")
    if is_revoked(snapshot, source_id):
        return ReadResult(None, stopped="revoked")
    if binding.blocked_reason == "message_copy_restricted":
        return ReadResult(None, stopped="copy_restricted")
    rule = SourceRule(
        binding.peer_id, binding.username, Role(binding.role), binding.since,
        binding.topic_id, binding.owner_id, frozenset(binding.allowed_authors), binding.paused,
    )
    stopped = peer_stop_reason(rule, batch.peer)
    if stopped is not None:
        if stopped != "paused":
            binding.blocked_reason = stopped
        return ReadResult(None, stopped=stopped)
    if binding.peer_kind != batch.peer.kind:
        binding.blocked_reason = "peer_mismatch"
        return ReadResult(None, stopped="peer_mismatch")
    if any(update.message.peer_id != batch.peer.id for update in batch.updates):
        return ReadResult(None, stopped="peer_mismatch")
    if binding.blocked_reason is not None:
        return ReadResult(None, stopped=binding.blocked_reason)
    scope = CaptureScope(workspace_id, source_id, binding.policy_ref)
    grant = load_grant(db, scope, source_kind="telegram")
    now = datetime.now(UTC)
    if admit(scope, AccessMode.REFERENCE, grant, now=now).denied:
        return ReadResult(None, stopped="grant_unavailable")
    mode = AccessMode.ANALYZE if not admit(scope, AccessMode.ANALYZE, grant, now=now).denied else AccessMode.REFERENCE
    cursor = db.get(Cursor, (workspace_id, source_id), populate_existing=True)
    if cursor is None or cursor.generation != binding.generation:
        raise CoverageChanged("Source requires a confirmed starting position")
    if cursor.confirmed_through is None and cursor.highest_seen is None and batch.start_after is not None:
        coverage = Coverage(batch.start_after, batch.start_after)
    elif cursor.confirmed_through is not None and cursor.highest_seen is not None:
        coverage = Coverage(
            int(cursor.confirmed_through), cursor.highest_seen,
            tuple(VerifiedRange(after, through) for after, through in cursor.verified_later or []),
        )
    else:
        raise CoverageChanged("Source requires a confirmed starting position")
    accepted = repeats = 0
    changes = []
    requires_reconciliation = False
    for event in batch.updates:
        coverage = coverage.observe(event.position)
        if event.copy_protected and normalize(replace(event, copy_protected=False), rule, batch.peer, mode):
            binding.blocked_reason = "message_copy_restricted"
            return ReadResult(None, stopped="copy_restricted")
        normalized = normalize(event, rule, batch.peer, mode)
        if normalized is not None:
            if normalized.intent is Intent.DELETE or normalized.grouped_id is not None:
                requires_reconciliation = True
            else:
                changes.append(normalized)
    if requires_reconciliation:
        # The adapter must keep these in its reconciliation window until they are applied.
        return ReadResult(None, stopped="requires_reconciliation")
    for item in changes:
        provenance = digest(
            item.intent.value, item.topic_id,
            item.original.peer_id if item.original else None,
            item.original.message_id if item.original else None,
            item.reply_to.message_id if item.reply_to else None,
        )
        result, duplicate = capture(
            db, workspace_id,
            Envelope(
                source_id=source_id, policy_ref=scope.policy_ref,
                external_key=f"telegram:{item.place.message_id}",
                delivery_key=f"telegram:{item.place.message_id}:{item.position}",
                source_order=item.position, occurred_at=item.occurred_at,
                origin=HttpUrl(item.address), owner_selected=rule.role is Role.COLLECTION,
                operation="analyze" if item.mode is AccessMode.ANALYZE else "reference",
                note=SecretStr(item.text) if item.text is not None else None,
            ),
            config, source_kind="telegram", delivery_provenance=provenance,
        )
        if result.capture_id is None:
            raise CoverageChanged("Source grant changed while applying the batch")
        db.flush()
        if item.intent in (Intent.SELECTION, Intent.COMMENT):
            original_source_id, original = read_original(db, config, workspace_id, originals, item.original)
            remember_observation(
                db, item, scope, result.capture_id, original_source_id, original,
                duplicate=duplicate, provenance=provenance,
            )
        if duplicate:
            repeats += 1
        else:
            accepted += 1
    if batch.verified is not None:
        coverage = coverage.reconcile(batch.verified)
        cursor.checked_at = now
    cursor.confirmed_through = str(coverage.through)
    cursor.highest_seen = coverage.highest_seen
    cursor.has_gap = coverage.gap is not None
    cursor.verified_later = [[span.after, span.through] for span in coverage.verified_later]
    return ReadResult(coverage, accepted, repeats)
