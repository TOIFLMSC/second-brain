"""Persist and validate private Telegram batch versions under the source lock."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session

from second_brain.capture_models import Capture, Document, PilotSourceGrant, Revision
from second_brain.pilot_approval import private_origin
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.proposal_store import current_evidence
from second_brain.retention_access import retention_observed
from second_brain.retention_policy import RemovalKey, deadline
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import is_revoked, publication_deleted
from second_brain.source_access import private_pilot_grant
from second_brain.telegram.batch_models import BatchMember, BatchVersion
from second_brain.telegram.batch_planning import BatchMessage, Member, form_batches
from second_brain.telegram.models import TelegramBinding, TelegramPilotMessage
from second_brain.telegram.normalize import Intent


@dataclass
class BatchScope:
    grant: PilotSourceGrant
    binding: TelegramBinding
    topic_id: int
    snapshot: JournalSnapshot
    now: datetime
    read_until: datetime

    @property
    def key(self) -> tuple[UUID, UUID]:
        return self.grant.workspace_id, self.grant.source_id

    @property
    def scope(self) -> CaptureScope:
        return CaptureScope(*self.key, self.grant.policy_ref)

    def protect(self, members: Iterable[Member]) -> None:
        for member in members:
            limit = member.message.retained_until
            if limit is not None and limit < self.read_until:
                self.read_until = limit


def open_scope(db: Session, workspace_id: UUID, source_id: UUID, snapshot: JournalSnapshot) -> BatchScope | None:
    if is_revoked(snapshot, source_id):
        return None
    key = workspace_id, source_id
    pilot = db.get(PilotSourceGrant, key, populate_existing=True)
    binding = db.get(TelegramBinding, key, populate_existing=True)
    if pilot is None or binding is None or pilot.private_topic_id is None:
        return None
    result = BatchScope(pilot, binding, pilot.private_topic_id, snapshot, datetime.now(UTC), pilot.expires_at)
    if admit(result.scope, AccessMode.ANALYZE, private_pilot_grant(db, result.scope, pilot, binding), now=result.now).denied:
        return None
    return result


def messages_for(
    db: Session, scope: BatchScope, *, current: bool, capture_ids: set[UUID] | None = None, derived: bool = False,
) -> dict[UUID, BatchMessage]:
    """Historical versions revalidate all exact material without substituting a newer edition."""
    pilot, snapshot = scope.grant, scope.snapshot
    item = TelegramPilotMessage
    observed = retention_observed(snapshot, Revision).label("oldest_observation")
    query = select(item, Capture, Revision, Document.external_key, observed).join(Capture, and_(
        Capture.workspace_id == item.workspace_id, Capture.source_id == item.source_id, Capture.id == item.capture_id,
    )).join(Revision, and_(
        Revision.workspace_id == Capture.workspace_id, Revision.source_id == Capture.source_id,
        Revision.id == Capture.revision_id, Revision.policy_ref == Capture.policy_ref, Revision.document_id == Capture.document_id,
    )).join(Document, and_(
        Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id, Document.id == Revision.document_id,
    )).where(
        item.workspace_id == pilot.workspace_id, item.source_id == pilot.source_id,
        item.topic_id == scope.topic_id, item.message_id.in_(pilot.message_ids),
        Capture.policy_ref == pilot.policy_ref, Capture.project_id == pilot.project_id,
        Revision.local_only, Revision.mode == AccessMode.ANALYZE.value,
        Revision.telegram_topic_id == scope.topic_id, Revision.body.is_not(None),
    )
    if capture_ids is not None:
        query = query.where(item.capture_id.in_(capture_ids))
    result: dict[UUID, BatchMessage] = {}
    for metadata, capture, revision, external_key, oldest_observation in db.execute(query):
        message_id, source_id = metadata.message_id, pilot.source_id
        expected_origin = private_origin(pilot.peer_id, metadata.topic_id, message_id)
        edition = RemovalKey.for_value(source_id, "edition", external_key, revision.source_order)
        delivery = RemovalKey.for_value(source_id, "delivery", capture.delivery_key)
        retained_until = deadline(snapshot.retention, oldest_observation, "telegram", "material")
        if derived:
            derived_until = deadline(snapshot.retention, oldest_observation, "telegram", "derived")
            if derived_until is not None and (retained_until is None or derived_until < retained_until):
                retained_until = derived_until
        if (
            external_key != f"telegram:{message_id}" or capture.delivery_key != f"telegram:{message_id}:{revision.source_order}"
            or revision.origin != expected_origin or not revision.body or not revision.body.strip()
            or publication_deleted(snapshot, pilot.peer_kind, pilot.peer_id, message_id, metadata.grouped_id)
            or (source_id, revision.document_id) in snapshot.document_denials
            or edition in snapshot.removed or delivery in snapshot.removed
            or retained_until is not None and retained_until <= scope.now
            or current and any(snapshot.removal_bounds.get((source_id, kind, edition.digest), -1) > revision.source_order
                               for kind in ("edition", "observation"))
            or current and not current_evidence(db, pilot.workspace_id, source_id, revision.id, exact=True)
        ):
            continue
        result[capture.id] = BatchMessage(
            message_id, capture.id, revision.document_id, revision.id, revision.occurred_at.astimezone(UTC), Intent(metadata.intent),
            metadata.reply_to_message_id, metadata.grouped_id, expected_origin, revision.body, retained_until,
        )
    return result


def latest_versions(db: Session, scope: BatchScope) -> dict[UUID, BatchVersion]:
    rows = db.scalars(select(BatchVersion).where(
        BatchVersion.workspace_id == scope.key[0], BatchVersion.source_id == scope.key[1],
        BatchVersion.policy_ref == scope.grant.policy_ref,
    ).distinct(BatchVersion.batch_id).order_by(BatchVersion.batch_id, BatchVersion.version.desc()))
    return {row.batch_id: row for row in rows}


def member_rows(
    db: Session, scope: BatchScope, versions: list[BatchVersion],
) -> dict[tuple[UUID, int], list[BatchMember]]:
    if not versions:
        return {}
    rows = db.scalars(select(BatchMember).where(
        BatchMember.workspace_id == scope.key[0], BatchMember.source_id == scope.key[1],
        tuple_(BatchMember.batch_id, BatchMember.version).in_([(row.batch_id, row.version) for row in versions]),
    ).order_by(BatchMember.batch_id, BatchMember.version, BatchMember.ordinal))
    grouped: dict[tuple[UUID, int], list[BatchMember]] = defaultdict(list)
    for row in rows:
        grouped[row.batch_id, row.version].append(row)
    return grouped


def exact_members(row: BatchVersion, members: list[BatchMember], messages: dict[UUID, BatchMessage]) -> list[Member] | None:
    if row.member_count != len(members) or any(
        member.capture_id not in messages or messages[member.capture_id].document_id != member.document_id for member in members
    ):
        return None
    return [Member(messages[member.capture_id], member.series_id) for member in members]


def append_version(
    db: Session, scope: BatchScope, batch_id: UUID, version: int, members: list[Member], *,
    merged_into: UUID | None = None, manual: bool = False,
) -> BatchVersion:
    row = BatchVersion(
        workspace_id=scope.key[0], source_id=scope.key[1], batch_id=batch_id, version=version,
        policy_ref=scope.grant.policy_ref, member_count=len(members), merged_into=merged_into, created_at=scope.now, manual=manual,
    )
    db.add(row)
    db.flush()
    db.add_all(BatchMember(
        workspace_id=row.workspace_id, source_id=row.source_id, batch_id=batch_id, version=version,
        ordinal=index, capture_id=member.message.capture_id, document_id=member.message.document_id, series_id=member.series_id,
    ) for index, member in enumerate(members))
    return row


def retained_manual_assignments(
    db: Session, scope: BatchScope, versions: dict[UUID, BatchVersion],
    documents: dict[UUID, int], assigned: dict[int, tuple[UUID, int]],
) -> None:
    # A member can go missing between two revisions while its document and manual choice remain.
    missing = {document for document, message in documents.items() if message not in assigned}
    if not missing:
        return
    member, version = BatchMember, BatchVersion
    rows = db.scalars(select(member).join(version, and_(
        version.workspace_id == member.workspace_id, version.source_id == member.source_id,
        version.batch_id == member.batch_id, version.version == member.version,
    )).where(
        member.workspace_id == scope.key[0], member.source_id == scope.key[1], member.document_id.in_(missing),
        version.policy_ref == scope.grant.policy_ref, version.manual,
    ).distinct(member.document_id).order_by(member.document_id, version.created_at.desc(), version.version.desc()))
    for row in rows:
        batch_id = row.batch_id
        while (latest := versions.get(batch_id)) is not None and latest.merged_into is not None:
            batch_id = latest.merged_into
        if latest is not None:
            assigned[documents[row.document_id]] = batch_id, row.series_id


def refresh_batches(db: Session, scope: BatchScope) -> None:
    versions = latest_versions(db, scope)
    active = [row for row in versions.values() if row.merged_into is None]
    stored = member_rows(db, scope, active)
    rows = {row.batch_id: stored.get((row.batch_id, row.version), []) for row in active}
    new_messages = list(messages_for(db, scope, current=True).values())
    current_documents = {message.document_id: message.id for message in new_messages}
    assigned = {
        current_documents[row.document_id]: (batch_id, row.series_id)
        for batch_id, members in rows.items() for row in members
        if row.document_id in current_documents
    }
    retained_manual_assignments(db, scope, versions, current_documents, assigned)
    manual = {batch_id for batch_id, row in versions.items() if row.manual}
    planned = form_batches(scope.grant.policy_ref, new_messages, assigned, manual)
    for batch_id, members in planned.items():
        previous = versions.get(batch_id)
        old = [(row.capture_id, row.series_id) for row in rows.get(batch_id, [])]
        new = [(member.message.capture_id, member.series_id) for member in members]
        if previous is not None and old == new and previous.member_count == len(new):
            continue
        append_version(db, scope, batch_id, 1 if previous is None else previous.version + 1, members, manual=batch_id in manual)
    destinations = {member.message.document_id: batch_id for batch_id, members in planned.items() for member in members}
    for batch_id in rows.keys() - planned.keys():
        targets = {destinations[row.document_id] for row in rows[batch_id] if row.document_id in destinations}
        if targets:
            previous = versions[batch_id]
            append_version(db, scope, batch_id, previous.version + 1, [],
                           merged_into=next(iter(targets)) if len(targets) == 1 else None, manual=previous.manual)
