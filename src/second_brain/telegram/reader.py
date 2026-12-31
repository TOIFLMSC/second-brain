"""Commit observations and verified coverage from a trusted Telegram adapter."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

from pydantic import HttpUrl, SecretStr
from sqlalchemy import and_, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.capture_models import Capture, Cursor, Document, PendingAlbumMember
from second_brain.captures import Envelope, capture, digest
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.retention_access import operational_expired, positions_after
from second_brain.revocation_journal import Journal, JournalConfig, JournalSnapshot
from second_brain.revocation_models import PublicationDeletionReceipt
from second_brain.revoke import (
    apply_publication_deletion,
    can_publish,
    checked_journal,
    is_revoked,
    publication_deleted,
)
from second_brain.source_access import load_telegram_intake_grant, lock_source, lock_telegram_peer
from second_brain.telegram.album import AlbumProbe
from second_brain.telegram.album_store import (
    capture_album,
    remember_grouped_action,
    saturated_albums,
)
from second_brain.telegram.coverage import Coverage, VerifiedRange, VerifiedSnapshot
from second_brain.telegram.models import TelegramAlbumPart, TelegramBinding, TelegramObservation
from second_brain.telegram.normalize import (
    EventKind,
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
    closed_albums: frozenset[int] = frozenset()
    observed_through: int | None = None
    track_transport: bool = False
    requested_after: int | None = None
    deletions_only: bool = False
    has_more: bool = False
    album_probe: AlbumProbe | None = None
    snapshot: VerifiedSnapshot | None = None


@dataclass(frozen=True)
class ReadResult:
    coverage: Coverage | None
    accepted: int = 0
    repeats: int = 0
    stopped: str | None = None


def remember_verified_window(
    db: Session, binding: TelegramBinding, batch: ReadBatch, coverage: Coverage, snapshot: JournalSnapshot, now: datetime,
) -> None:
    proof = batch.snapshot
    after = batch.requested_after
    if (
        proof is None or not batch.track_transport or after is None
        or batch.has_more or batch.album_probe is not None
        or coverage.gap is not None or proof.position != coverage.through
        or proof.position < after or proof.received_at > now
    ):
        return
    key = binding.workspace_id, binding.source_id, binding.generation
    window = db.get(TelegramVerifiedWindow, key)
    if window is None:
        # A first snapshot proves its position, but cannot date the older starting cursor.
        db.add(TelegramVerifiedWindow(
            workspace_id=key[0], source_id=key[1], generation=key[2], policy_ref=binding.policy_ref,
            covered_from=proof.received_at, covered_until=proof.received_at, confirmed_pts=proof.position,
        ))
    elif operational_expired(snapshot, window.covered_from, now=now):
        window.covered_from = window.covered_until = proof.received_at
        window.confirmed_pts = proof.position
    elif (
        window.policy_ref == binding.policy_ref and window.confirmed_pts <= after
        and window.covered_until <= proof.requested_at
    ):
        window.covered_until = proof.requested_at
        window.confirmed_pts = proof.position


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
    if is_revoked(snapshot, source_id) or publication_deleted(
        snapshot, binding.peer_kind, binding.peer_id, original.message_id,
    ) or admit(
        scope, AccessMode.REFERENCE, load_telegram_intake_grant(db, scope), now=datetime.now(UTC)
    ).denied:
        return None, None
    member_document = select(TelegramAlbumPart.document_id).where(
        TelegramAlbumPart.workspace_id == workspace_id, TelegramAlbumPart.source_id == source_id,
        TelegramAlbumPart.policy_ref == scope.policy_ref, TelegramAlbumPart.message_id == original.message_id,
        TelegramAlbumPart.intent == Intent.PUBLICATION,
    ).scalar_subquery()
    record = db.scalar(
        select(Capture).join(Document, and_(
            Document.workspace_id == Capture.workspace_id,
            Document.source_id == Capture.source_id,
            Document.id == Capture.document_id,
        )).where(
            Capture.workspace_id == workspace_id,
            Capture.source_id == source_id,
            Capture.policy_ref == binding.policy_ref,
            ~positions_after(workspace_id, source_id, Capture.document_id, Capture.source_order),
            or_(Document.external_key == f"telegram:{original.message_id}", Document.id == member_document),
        ).order_by(Capture.source_order.desc(), Capture.observed_at.desc(), Capture.id).limit(1)
    )
    if record is None:
        return source_id, None
    if not can_publish(db, config, [EvidenceRef(scope, record.revision_id)], AccessMode.REFERENCE):
        return None, None
    return source_id, record


def verify_membership(
    db: Session, scope: CaptureScope, pending: dict[str, dict[str, PendingAlbumMember]],
    changes: list[Observation],
) -> None:
    membership: dict[int, tuple[int | None, Intent]] = {}
    for item in changes:
        message = item.place.message_id
        membership_key = item.grouped_id, item.intent
        previous_group, previous_intent = membership.setdefault(message, membership_key)
        if previous_group != item.grouped_id or item.grouped_id is not None and previous_intent is not item.intent:
            raise CoverageChanged("A message changed album membership")
        if item.grouped_id is not None and item.position == 0:
            raise CoverageChanged("An album update has no positive position")
    if not membership:
        return
    for group, positions in pending.items():
        for key, mark in positions.items():
            known = membership.get(int(key))
            if known is not None and known != (int(group), mark["intent"]):
                raise CoverageChanged("A pending message changed album membership")
    known_members = set()
    for message, group, intent in db.execute(select(
        TelegramAlbumPart.message_id, TelegramAlbumPart.grouped_id, TelegramAlbumPart.intent,
    ).where(TelegramAlbumPart.workspace_id == scope.workspace_id, TelegramAlbumPart.source_id == scope.source_id,
            TelegramAlbumPart.message_id.in_(membership))):
        if membership[message] != (group, intent):
            raise CoverageChanged("A captured message changed album membership")
        known_members.add(message)
    new_members = {f"telegram:{message}" for message, (group, _) in membership.items()
                   if group is not None and message not in known_members}
    if new_members and db.scalar(select(Document.id).where(
        Document.workspace_id == scope.workspace_id, Document.source_id == scope.source_id,
        Document.external_key.in_(new_members),
    ).limit(1)) is not None:
        raise CoverageChanged("A captured publication joined an album")


def verified_group(
    grouped_id: int, observations: list[Observation], marker: dict[str, PendingAlbumMember], batch: ReadBatch,
) -> bool:
    span = batch.verified
    if span is None or grouped_id not in batch.closed_albums:
        return False
    positions: dict[str, int] = {}
    for item in observations:
        message = str(item.place.message_id)
        positions[message] = max(positions.get(message, 0), item.position)
    return all(
        span.after < member["first"] <= member["latest"] <= span.through
        and positions.get(message, -1) >= member["latest"]
        for message, member in marker.items()
    )


def check_album_replay(
    db: Session, scope: CaptureScope, cursor: Cursor, batch: ReadBatch, probe: AlbumProbe,
) -> None:
    if (
        not batch.track_transport or batch.verified is not None or probe.through != batch.requested_after
        or saturated_albums(db, scope, cursor, only_group=probe.grouped_id) != (probe,)
    ):
        raise CoverageChanged("Album membership changed during verification")
    pending = {item.message_id: item for item in probe.pending}
    if len(batch.updates) != len(pending) or {item.message.message_id for item in batch.updates} != pending.keys():
        raise CoverageChanged("Album verification did not replay the exact pending members")
    for update in batch.updates:
        expected = pending[update.message.message_id]
        if update.edited_at is not None and update.edited_at.utcoffset() is None:
            raise CoverageChanged("Album member revision time has no timezone")
        edited_at = update.edited_at.astimezone(UTC).isoformat() if update.edited_at is not None else None
        if (
            update.kind is EventKind.DELETE or update.grouped_id != probe.grouped_id
            or update.position != expected.latest or update.first_possible_position != expected.first
            or update.revision_order != (expected.revision_order or 1)
            or edited_at != expected.edited_at
        ):
            raise CoverageChanged("Album verification did not replay the recorded member revision")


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
    now: datetime,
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
                observation.original_linked_at = now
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
            original_linked_at=now if original else None,
            reply_to_message_id=reply_to,
        ).on_conflict_do_nothing(
            index_elements=["workspace_id", "source_id", "capture_id"]
        )
    )


def peer_sources(db: Session, workspace_id: UUID, peer: Peer) -> set[UUID]:
    return set(db.scalars(select(TelegramBinding.source_id).where(
        TelegramBinding.workspace_id == workspace_id, TelegramBinding.peer_kind == peer.kind,
        TelegramBinding.peer_id == peer.id,
    )))


def native_album_member(update: Update) -> bool:
    return (
        update.kind is EventKind.MESSAGE and update.grouped_id is not None
        and not update.forwarded and update.original is None
    )


def apply_deletions(
    db: Session, journal: Journal, snapshot: JournalSnapshot, batch: ReadBatch,
) -> bool:
    peer = batch.peer
    entries = [entry for entry in snapshot.deletions if (entry.peer_kind, entry.peer_id) == (peer.kind, peer.id)]
    latest = {entry.message_id: entry for entry in entries}
    messages: dict[int, set[int]] = {}
    for update in batch.updates:
        if update.kind is not EventKind.DELETE:
            continue
        if not 0 < update.position <= 2**63 - 1 or not 0 < update.message.message_id <= 2**63 - 1:
            raise CoverageChanged("Publication deletion has invalid identity or position")
        messages.setdefault(update.message.message_id, set())
    for update in batch.updates:
        message = update.message.message_id
        if native_album_member(update) and update.grouped_id is not None and (message in messages or message in latest):
            # A deletion update often has no group ID. A later replay can establish the association.
            messages.setdefault(message, set()).add(update.grouped_id)
    conflicting_group = False
    for message_id, groups in messages.items():
        previous = latest.get(message_id)
        if previous is not None and previous.standalone:
            continue
        known = db.scalar(text("""
            SELECT telegram_deletion_groups(:workspace, :kind, :peer, :message, '{}'::bigint[])
        """), {"workspace": journal.workspace_id, "kind": peer.kind.value, "peer": peer.id,
                "message": message_id}) or []
        standalone = not known and db.scalar(select(Document.id).join(TelegramBinding, and_(
            Document.workspace_id == TelegramBinding.workspace_id, Document.source_id == TelegramBinding.source_id,
        )).where(TelegramBinding.workspace_id == journal.workspace_id, TelegramBinding.peer_kind == peer.kind,
                 TelegramBinding.peer_id == peer.id, Document.external_key == f"telegram:{message_id}").limit(1)) is not None
        if not known and not standalone:
            if len(groups) > 1 or any(not -(2**63) <= group <= 2**63 - 1 for group in groups):
                conflicting_group = True
            elif groups:
                known = sorted(groups)
        if previous is None or not set(known) <= set(previous.grouped_ids) or standalone:
            entries.append(journal.record_publication(
                peer.kind.value, peer.id, message_id, tuple(known), now=datetime.now(UTC), standalone=standalone,
            ))
    if conflicting_group:
        raise CoverageChanged("Publication deletion has conflicting album identities")
    if not entries:
        return False
    applied = set(db.scalars(select(PublicationDeletionReceipt.receipt_id).where(
        PublicationDeletionReceipt.workspace_id == journal.workspace_id,
        PublicationDeletionReceipt.peer_kind == peer.kind, PublicationDeletionReceipt.peer_id == peer.id,
    )))
    remaining = sorted((entry for entry in entries if entry.receipt_id not in applied),
                       key=lambda entry: entry.epoch)
    for entry in remaining:
        apply_publication_deletion(db, journal, entry)
    return bool(remaining)


def read_batch(
    db: Session, workspace_id: UUID, source_id: UUID, config: JournalConfig | None, batch: ReadBatch
) -> ReadResult:
    """The caller commits the entire result or rolls it back on conflict."""
    lock_telegram_peer(db, workspace_id, batch.peer.kind, batch.peer.id)
    siblings = peer_sources(db, workspace_id, batch.peer)
    originals = original_bindings(db, workspace_id, batch)
    for participant in sorted({source_id, *siblings, *originals.values()}):
        lock_source(db, workspace_id, participant)
    journal, snapshot = checked_journal(db, config, workspace_id)
    binding = db.get(TelegramBinding, (workspace_id, source_id), populate_existing=True)
    if binding is None:
        return ReadResult(None, stopped="source_unavailable")
    if binding.username is None:
        return ReadResult(None, stopped="grant_unavailable")
    stale = binding.generation != batch.generation
    matching_peer = binding.peer_id == batch.peer.id and binding.peer_kind == batch.peer.kind
    if stale and not matching_peer:
        raise CoverageChanged("Source settings changed before capture")
    if binding.peer_id != batch.peer.id:
        if binding.blocked_reason != "message_copy_restricted":
            binding.blocked_reason = "address_reassigned"
        return ReadResult(None, stopped="address_reassigned")
    if binding.peer_kind != batch.peer.kind:
        if binding.blocked_reason != "message_copy_restricted":
            binding.blocked_reason = "peer_mismatch"
        return ReadResult(None, stopped="peer_mismatch")
    if any(update.message.peer_id != batch.peer.id for update in batch.updates):
        return ReadResult(None, stopped="peer_mismatch")
    # This durable denial precedes the PostgreSQL transaction, including eventual ingest rollback.
    # Album snapshots only rehydrate known members. They do not prove new deletion associations.
    deletion_batch = replace(batch, updates=()) if batch.album_probe is not None else batch
    cleaned = apply_deletions(db, journal, snapshot, deletion_batch)
    if stale:
        if cleaned:
            return ReadResult(None, stopped="settings_changed")
        raise CoverageChanged("Source settings changed before capture")
    if cleaned:
        _, snapshot = checked_journal(db, config, workspace_id)
    if batch.deletions_only:
        return ReadResult(None)
    if original_bindings(db, workspace_id, batch) != originals:
        raise CoverageChanged("Original bindings changed before capture")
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
    if binding.blocked_reason is not None:
        return ReadResult(None, stopped=binding.blocked_reason)
    scope = CaptureScope(workspace_id, source_id, binding.policy_ref)
    grant = load_telegram_intake_grant(db, scope)
    now = datetime.now(UTC)
    if admit(scope, AccessMode.REFERENCE, grant, now=now).denied:
        return ReadResult(None, stopped="grant_unavailable")
    mode = AccessMode.ANALYZE if not admit(scope, AccessMode.ANALYZE, grant, now=now).denied else AccessMode.REFERENCE
    cursor = db.get(Cursor, (workspace_id, source_id), populate_existing=True)
    if cursor is None or cursor.generation != binding.generation:
        raise CoverageChanged("Source requires a confirmed starting position")
    if batch.requested_after is not None:
        current_after = cursor.transport_through
        if current_after is None:
            current_after = int(cursor.confirmed_through) if cursor.confirmed_through is not None else cursor.initial_after
        if batch.requested_after != current_after:
            raise CoverageChanged("Source coverage advanced during verification")
    probe = batch.album_probe
    if probe is not None:
        check_album_replay(db, scope, cursor, batch, probe)
    unsettled: dict[str, dict[str, PendingAlbumMember]] = {}
    if cursor.confirmed_through is None and cursor.highest_seen is None and batch.start_after is not None:
        coverage = Coverage(batch.start_after, batch.start_after)
    elif cursor.confirmed_through is not None and cursor.highest_seen is not None:
        coverage = Coverage(
            int(cursor.confirmed_through), cursor.highest_seen,
            tuple(VerifiedRange(after, through) for after, through in cursor.verified_later or []),
        )
        unsettled = {group: positions.copy() for group, positions in (cursor.unsettled_albums or {}).items()}
    else:
        raise CoverageChanged("Source requires a confirmed starting position")
    if batch.observed_through is not None:
        coverage = coverage.observe(batch.observed_through)
    accepted = repeats = 0
    normalized_updates: list[Observation] = []
    for event in batch.updates:
        coverage = coverage.observe(event.position)
        if event.kind is EventKind.DELETE or publication_deleted(
            snapshot, binding.peer_kind, binding.peer_id, event.message.message_id,
            event.grouped_id if native_album_member(event) else None,
        ):
            continue
        if event.copy_protected and normalize(replace(event, copy_protected=False), rule, batch.peer, mode):
            binding.blocked_reason = "message_copy_restricted"
            return ReadResult(None, stopped="copy_restricted")
        normalized = normalize(event, rule, batch.peer, mode)
        if normalized is not None:
            normalized_updates.append(normalized)
    if probe is not None and len(normalized_updates) != len(probe.pending):
        raise CoverageChanged("An album member is no longer available for this scope")
    verify_membership(db, scope, unsettled, normalized_updates)
    changes = []
    groups: dict[int, list[Observation]] = {}
    for item in normalized_updates:
        if item.grouped_id is None:
            changes.append(item)
            continue
        groups.setdefault(item.grouped_id, []).append(item)
        marker = unsettled.setdefault(str(item.grouped_id), {})
        message = str(item.place.message_id)
        previous = marker.get(message)
        first = item.first_possible_position if item.first_possible_position is not None else item.position
        if not 0 < first <= item.position:
            raise CoverageChanged("Album observation has an invalid coverage window")
        details: PendingAlbumMember = previous.copy() if previous else {
            "first": first, "latest": item.position, "intent": item.intent.value,
        }
        details["first"] = min(details["first"], first)
        details["latest"] = max(details["latest"], item.position)
        if item.revision_order is not None and item.revision_order >= details.get("revision_order", 0):
            details["revision_order"] = item.revision_order
            details["edited_at"] = item.edited_at.astimezone(UTC).isoformat() if item.edited_at is not None else None
        marker[message] = details
    for grouped_id, observations in groups.items():
        marker = unsettled[str(grouped_id)]
        if (probe is None or probe.grouped_id != grouped_id) and not verified_group(
            grouped_id, observations, marker, batch,
        ):
            continue
        publications = [item for item in observations if item.intent is Intent.PUBLICATION]
        if publications:
            try:
                changed = capture_album(
                    db, config, scope, batch.peer, grouped_id, publications, mode,
                    owner_selected=rule.role is Role.COLLECTION,
                )
            except ValueError as exc:
                raise CoverageChanged("Album edition conflicts with its recorded parts") from exc
            accepted += int(changed)
            repeats += int(not changed)
        changes.extend(item for item in observations if item.intent is not Intent.PUBLICATION)
        del unsettled[str(grouped_id)]
    for item in changes:
        order = item.revision_order if item.revision_order is not None else item.position
        provenance = digest(
            item.intent.value, item.topic_id,
            item.original.peer_id if item.original else None,
            item.original.message_id if item.original else None,
            item.reply_to.message_id if item.reply_to else None,
        )
        if item.grouped_id is not None:
            provenance = digest(provenance, item.grouped_id)
        result, duplicate = capture(
            db, workspace_id,
            Envelope(
                source_id=source_id, policy_ref=scope.policy_ref,
                external_key=f"telegram:{item.place.message_id}",
                delivery_key=f"telegram:{item.place.message_id}:{order}",
                source_order=order, occurred_at=item.occurred_at,
                origin=HttpUrl(item.address), owner_selected=rule.role is Role.COLLECTION,
                operation="analyze" if item.mode is AccessMode.ANALYZE else "reference",
                note=SecretStr(item.text) if item.text is not None else None,
            ),
            config, source_kind="telegram", telegram_topic_id=item.topic_id, delivery_provenance=provenance,
            photos=(item.photo,) if item.photo is not None else (),
            pdfs=(item.pdf,) if item.pdf is not None else (),
        )
        if result.status == "expired":
            repeats += 1
            continue
        if result.capture_id is None:
            raise CoverageChanged("Source grant changed while applying the batch")
        db.flush()
        if item.intent in (Intent.SELECTION, Intent.COMMENT):
            original_source_id, original = read_original(db, config, workspace_id, originals, item.original)
            remember_observation(
                db, item, scope, result.capture_id, original_source_id, original,
                duplicate=duplicate, provenance=provenance, now=now,
            )
            if item.grouped_id is not None:
                receipt = db.get(Capture, (workspace_id, source_id, result.capture_id))
                if receipt is None:
                    raise CoverageChanged("Grouped action capture is missing")
                remember_grouped_action(db, scope, item.grouped_id, receipt.document_id, replace(item, position=order))
        if duplicate:
            repeats += 1
        else:
            accepted += 1
    if batch.verified is not None:
        coverage = coverage.reconcile(batch.verified)
    if batch.track_transport:
        transport = cursor.transport_through
        if transport is not None and coverage.through < transport:
            coverage = coverage.reconcile(VerifiedRange(coverage.through, transport))
        cursor.transport_through = coverage.through
    if unsettled:
        coverage = coverage.before(min(member["first"] for marker in unsettled.values() for member in marker.values()))
    if batch.verified is not None:
        cursor.checked_at = now
    cursor.confirmed_through = str(coverage.through)
    cursor.highest_seen = coverage.highest_seen
    cursor.has_gap = coverage.gap is not None
    cursor.verified_later = [[span.after, span.through] for span in coverage.verified_later]
    cursor.unsettled_albums = unsettled or None
    if cursor.album_attempts:
        cursor.album_attempts = {group: key for group, key in cursor.album_attempts.items() if group in unsettled} or None
    if not unsettled:
        remember_verified_window(db, binding, batch, coverage, snapshot, now)
    return ReadResult(coverage, accepted, repeats)
