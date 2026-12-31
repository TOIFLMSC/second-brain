from dataclasses import replace
from datetime import UTC, datetime
from json import dumps
from typing import cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import Revision, Source
from second_brain.db import Db
from second_brain.decision_models import ProposalContent
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.retention_access import evidence_retained, proposal_retained
from second_brain.retention_policy import RetentionUse
from second_brain.revocation_journal import (
    Journal,
    JournalConfig,
    JournalSnapshot,
    JournalUnavailable,
    PublicationDeletion,
    Tombstone,
)
from second_brain.revocation_models import (
    PublicationDeletionReceipt,
    RetentionApprovalReceipt,
    RetentionSweepReceipt,
    RevocationReceipt,
)
from second_brain.settings import Settings
from second_brain.source_access import load_grant, lock_source, telegram_scope_id
from second_brain.telegram.models import TelegramBinding

router = APIRouter()


class RevocationResult(BaseModel):
    receipt_id: UUID
    epoch: int
    postgres: str
    external_copies: str = "unknown"


class EvidenceView(BaseModel):
    revision_id: UUID
    origin: str
    body: str | None
    observed_at: datetime


def trusted_snapshot(db: Session, journal: Journal, *, minimum_epoch: int = 0) -> JournalSnapshot:
    recorded = db.execute(
        select(
            RevocationReceipt.journal_id,
            RevocationReceipt.source_id,
            RevocationReceipt.receipt_id,
            RevocationReceipt.epoch,
            RevocationReceipt.revoked_at,
        ).where(RevocationReceipt.workspace_id == journal.workspace_id)
    ).all()
    publications = db.scalars(select(PublicationDeletionReceipt).where(
        PublicationDeletionReceipt.workspace_id == journal.workspace_id,
    )).all()
    retention = db.scalars(select(RetentionApprovalReceipt).where(
        RetentionApprovalReceipt.workspace_id == journal.workspace_id,
    )).all()
    sweep = db.get(RetentionSweepReceipt, journal.workspace_id, populate_existing=True)
    required = max(minimum_epoch, max((row.epoch for row in recorded), default=0),
                   max((row.epoch for row in publications), default=0),
                   max((row.epoch for row in retention), default=0), sweep.epoch if sweep is not None else 0)
    snapshot = journal.snapshot(minimum_epoch=required)
    entries = {entry.epoch: replace(entry, source_scope_id=None) for entry in snapshot.entries}
    if any(
        row.journal_id != journal.journal_id
        or entries.get(row.epoch)
        != Tombstone(
            row.source_id,
            row.receipt_id,
            row.epoch,
            row.revoked_at,
        )
        for row in recorded
    ):
        raise JournalUnavailable("Revocation journal differs from recorded receipts")
    deletions = {entry.epoch: entry for entry in snapshot.deletions}
    if any(
        row.journal_id != journal.journal_id or not set(row.grouped_ids) <= set(row.affected_groups)
        or deletions.get(row.epoch) != PublicationDeletion(
            row.peer_kind, row.peer_id, row.message_id, tuple(row.grouped_ids),
            row.receipt_id, row.epoch, row.revoked_at, row.standalone,
        )
        for row in publications
    ):
        raise JournalUnavailable("Revocation journal differs from recorded publication deletions")
    retention_by_version = {
        entry.version: (entry.receipt_id, entry.epoch, entry.approved_at, entry.rules.digest)
        for entry in snapshot.retention
    }
    if any(row.journal_id != journal.journal_id or retention_by_version.get(row.version) != (
        row.receipt_id, row.epoch, row.approved_at, row.rules_digest,
    ) for row in retention):
        raise JournalUnavailable("Revocation journal differs from recorded retention approvals")
    if sweep is not None and (
        sweep.journal_id != journal.journal_id or snapshot.removals_digest(sweep.epoch) != sweep.removals_digest
    ):
        raise JournalUnavailable("Revocation journal differs from recorded retention removals")
    return snapshot


def record_retention_receipts(db: Session, journal: Journal, snapshot: JournalSnapshot) -> None:
    if snapshot.retention:
        db.execute(insert(RetentionApprovalReceipt).values([
            {
                "workspace_id": journal.workspace_id, "version": entry.version, "receipt_id": entry.receipt_id,
                "journal_id": journal.journal_id, "epoch": entry.epoch, "approved_at": entry.approved_at,
                "rules_digest": entry.rules.digest,
            }
            for entry in snapshot.retention
        ]).on_conflict_do_nothing(index_elements=["workspace_id", "version"])).close()
    if snapshot.removals:
        epoch = snapshot.removals[-1].epoch
        statement = insert(RetentionSweepReceipt).values(
            workspace_id=journal.workspace_id, epoch=epoch, journal_id=journal.journal_id,
            removals_digest=snapshot.removals_digest(epoch),
        )
        db.execute(statement.on_conflict_do_update(
            index_elements=[RetentionSweepReceipt.workspace_id],
            set_={"epoch": statement.excluded.epoch, "removals_digest": statement.excluded.removals_digest},
            where=RetentionSweepReceipt.epoch < statement.excluded.epoch,
        )).close()


def checked_journal(
    db: Session, config: JournalConfig | None, workspace_id: UUID
) -> tuple[Journal, JournalSnapshot]:
    if config is None:
        raise JournalUnavailable("Revocation journal is not configured")
    journal = config.open(workspace_id)
    snapshot = trusted_snapshot(db, journal, minimum_epoch=config.minimum_epoch)
    aliases = {entry.source_scope_id for entry in snapshot.entries if entry.source_scope_id is not None}
    if aliases:
        # A restored copy can contain a different, older registration of the same scope.
        rows = db.execute(select(
            TelegramBinding.source_id, TelegramBinding.peer_kind, TelegramBinding.peer_id, TelegramBinding.topic_id,
        ).where(TelegramBinding.workspace_id == workspace_id))
        snapshot = replace(snapshot, scope_denials=frozenset(
            row.source_id for row in rows
            if telegram_scope_id(workspace_id, row.peer_kind, row.peer_id, row.topic_id) in aliases
        ))
    if snapshot.deletions:
        denied = db.execute(text("""
            SELECT event.peer_kind, event.peer_id, resolved.groups, target.source_id, target.document_id
            FROM jsonb_to_recordset(CAST(:entries AS jsonb)) AS event(
                peer_kind text, peer_id bigint, message_id bigint, grouped_ids bigint[]
            )
            CROSS JOIN LATERAL (
                SELECT telegram_deletion_groups(
                    :workspace, event.peer_kind, event.peer_id, event.message_id, event.grouped_ids
                ) AS groups
            ) AS resolved
            LEFT JOIN LATERAL telegram_deletion_documents(
                :workspace, event.peer_kind, event.peer_id, event.message_id, resolved.groups
            ) AS target ON true
        """), {"workspace": workspace_id, "entries": dumps([
            {"peer_kind": entry.peer_kind, "peer_id": entry.peer_id, "message_id": entry.message_id,
             "grouped_ids": entry.grouped_ids}
            for entry in snapshot.deletions
        ])}).all()
        snapshot = replace(
            snapshot,
            document_denials=frozenset((row.source_id, row.document_id) for row in denied if row.document_id is not None),
            album_denials=frozenset((row.peer_kind, row.peer_id, group) for row in denied for group in row.groups),
        )
    return journal, snapshot


def is_revoked(snapshot: JournalSnapshot, source_id: UUID) -> bool:
    return source_id in snapshot.scope_denials or any(entry.source_id == source_id for entry in snapshot.entries)


def publication_deleted(
    snapshot: JournalSnapshot, peer_kind: str, peer_id: int, message_id: int, grouped_id: int | None = None,
) -> bool:
    return (grouped_id is not None and (peer_kind, peer_id, grouped_id) in snapshot.album_denials) or any(
        (entry.peer_kind, entry.peer_id, entry.message_id) == (peer_kind, peer_id, message_id)
        for entry in snapshot.deletions
    )


def can_publish(
    db: Session,
    config: JournalConfig | None,
    refs: list[EvidenceRef],
    operation: AccessMode,
    *,
    epoch: int | None = None,
    use: RetentionUse = "material",
) -> bool:
    """Check current rights and retain source locks until the caller's transaction ends."""
    if not refs:
        return False
    workspace_id = refs[0].scope.workspace_id
    if any(ref.scope.workspace_id != workspace_id for ref in refs):
        return False
    for source_id in sorted({ref.scope.source_id for ref in refs}):
        lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, config, workspace_id)
    if epoch is not None and snapshot.epoch != epoch:
        return False
    return evidence_available(db, snapshot, refs, operation, now=datetime.now(UTC), use=use)


def evidence_available(
    db: Session, snapshot: JournalSnapshot, refs: list[EvidenceRef], operation: AccessMode,
    *, now: datetime, use: RetentionUse = "material",
) -> bool:
    """Recheck exact revisions with their sources locked and an already verified journal."""
    for ref in refs:
        scope = ref.scope
        if is_revoked(snapshot, scope.source_id):
            return False
        if admit(scope, operation, load_grant(db, scope), now=now).denied:
            return False
        revision = db.execute(
            select(Revision.mode, Revision.document_id, Revision.local_only).where(
                Revision.workspace_id == scope.workspace_id,
                Revision.source_id == scope.source_id,
                Revision.id == ref.revision_id,
                Revision.policy_ref == scope.policy_ref,
            )
        ).one_or_none()
        if revision is None or (scope.source_id, revision.document_id) in snapshot.document_denials:
            return False
        if operation is AccessMode.ANALYZE and revision.mode != AccessMode.ANALYZE.value:
            return False
        if not evidence_retained(db, snapshot, ref, use, now=now):
            return False
        if remote := db.info.get("remote_owner"):
            remote.observe(db, snapshot, ref)
    return True


def proposal_available(db: Session, snapshot: JournalSnapshot, content: ProposalContent, *, now: datetime) -> bool:
    scope = CaptureScope(content.workspace_id, content.source_id, content.policy_ref)
    return evidence_available(
        db, snapshot, [EvidenceRef(scope, content.revision_id)], AccessMode.ANALYZE, now=now,
    ) and proposal_retained(db, snapshot, content, now=now)


def apply_tombstone(db: Session, journal: Journal, entry: Tombstone) -> RevocationResult:
    status = db.scalar(
        text("SELECT purge_capture_source(:workspace, :source, :receipt, :journal, :epoch, :when)"),
        {
            "workspace": journal.workspace_id,
            "source": entry.source_id,
            "receipt": entry.receipt_id,
            "journal": journal.journal_id,
            "epoch": entry.epoch,
            "when": entry.revoked_at,
        },
    )
    if status not in ("purged", "absent"):
        raise RuntimeError("Unexpected revocation purge status")
    return RevocationResult(receipt_id=entry.receipt_id, epoch=entry.epoch, postgres=status)


def apply_publication_deletion(db: Session, journal: Journal, entry: PublicationDeletion) -> None:
    db.execute(text("""
        SELECT purge_telegram_publication(
            :workspace, :kind, :peer, :message, CAST(:groups AS bigint[]), :receipt, :journal, :epoch, :when, :standalone
        )
    """), {
        "workspace": journal.workspace_id, "kind": entry.peer_kind, "peer": entry.peer_id,
        "message": entry.message_id, "groups": list(entry.grouped_ids), "receipt": entry.receipt_id,
        "journal": journal.journal_id, "epoch": entry.epoch, "when": entry.revoked_at, "standalone": entry.standalone,
    }).close()


@router.post("/sources/{source_id}/revoke")
def revoke_source(
    source_id: UUID,
    db: Db,
    identity: MutationIdentity,
    request: Request,
) -> RevocationResult:
    config = cast(Settings, request.app.state.settings).revocations
    workspace_id = identity.workspace_id
    lock_source(db, workspace_id, source_id)
    journal, snapshot = checked_journal(db, config, workspace_id)
    if not is_revoked(snapshot, source_id) and db.get(Source, (workspace_id, source_id)) is None:
        raise HTTPException(404, "Source unavailable")
    binding = db.get(TelegramBinding, (workspace_id, source_id))
    scope_id = telegram_scope_id(workspace_id, binding.peer_kind, binding.peer_id, binding.topic_id) if binding else None
    if (remote := db.info.get("remote_owner")) and not remote.current():
        raise HTTPException(401, "Window closed")
    entry = journal.record(source_id, now=datetime.now(UTC), source_scope_id=scope_id)
    result = apply_tombstone(db, journal, entry)
    db.commit()
    return result


@router.get("/evidence/{source_id}/{revision_id}")
def get_evidence(
    source_id: UUID,
    revision_id: UUID,
    db: Db,
    identity: OwnerIdentity,
    request: Request,
    response: Response,
    as_of: AwareDatetime | None = None,
) -> EvidenceView:
    config = cast(Settings, request.app.state.settings).revocations
    workspace_id = identity.workspace_id
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, config, workspace_id)
    if is_revoked(snapshot, source_id):
        raise HTTPException(404, "Evidence unavailable")
    criteria = (
        Revision.workspace_id == workspace_id,
        Revision.source_id == source_id,
        Revision.id == revision_id,
        Revision.observed_at <= (as_of or datetime.now(UTC)),
    )
    metadata = db.execute(
        select(Revision.policy_ref, Revision.mode, Revision.observed_at, Revision.document_id,
               Revision.local_only).where(*criteria)
    ).one_or_none()
    if metadata is None or (source_id, metadata.document_id) in snapshot.document_denials:
        raise HTTPException(404, "Evidence unavailable")
    scope = CaptureScope(workspace_id, source_id, metadata.policy_ref)
    mode = AccessMode(metadata.mode)
    grant = load_grant(db, scope)
    now = datetime.now(UTC)
    if admit(scope, AccessMode.REFERENCE, grant, now=now).denied:
        raise HTTPException(404, "Evidence unavailable")
    if not evidence_retained(db, snapshot, EvidenceRef(scope, revision_id), "material", now=now):
        raise HTTPException(404, "Evidence unavailable")
    if remote := db.info.get("remote_owner"):
        remote.observe(db, snapshot, EvidenceRef(scope, revision_id))
    include_body = (
        mode is AccessMode.ANALYZE and not admit(scope, AccessMode.ANALYZE, grant, now=now).denied
    )
    origin = db.scalar(select(Revision.origin).where(*criteria))
    if origin is None:
        raise HTTPException(404, "Evidence unavailable")
    body = db.scalar(select(Revision.body).where(*criteria)) if include_body else None
    response.headers["Cache-Control"] = "no-store"
    return EvidenceView(
        revision_id=revision_id,
        origin=origin,
        body=body,
        observed_at=metadata.observed_at,
    )
