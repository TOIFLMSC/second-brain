from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import Revision, Source
from second_brain.db import Db
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.revocation_journal import (
    Journal,
    JournalConfig,
    JournalSnapshot,
    JournalUnavailable,
    Tombstone,
)
from second_brain.revocation_models import RevocationReceipt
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
    required = max(minimum_epoch, max((row.epoch for row in recorded), default=0))
    snapshot = journal.snapshot(minimum_epoch=required)
    if any(
        row.journal_id != journal.journal_id
        or replace(snapshot.entries[row.epoch - 1], source_scope_id=None)
        != Tombstone(
            row.source_id,
            row.receipt_id,
            row.epoch,
            row.revoked_at,
        )
        for row in recorded
    ):
        raise JournalUnavailable("Revocation journal differs from recorded receipts")
    return snapshot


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
    return journal, snapshot


def is_revoked(snapshot: JournalSnapshot, source_id: UUID) -> bool:
    return source_id in snapshot.scope_denials or any(entry.source_id == source_id for entry in snapshot.entries)


def can_publish(
    db: Session,
    config: JournalConfig | None,
    refs: list[EvidenceRef],
    operation: AccessMode,
    *,
    epoch: int | None = None,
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
    now = datetime.now(UTC)
    for ref in refs:
        scope = ref.scope
        if is_revoked(snapshot, scope.source_id):
            return False
        if admit(scope, operation, load_grant(db, scope), now=now).denied:
            return False
        mode = db.scalar(
            select(Revision.mode).where(
                Revision.workspace_id == workspace_id,
                Revision.source_id == scope.source_id,
                Revision.id == ref.revision_id,
                Revision.policy_ref == scope.policy_ref,
            )
        )
        if mode is None or (operation is AccessMode.ANALYZE and mode != AccessMode.ANALYZE.value):
            return False
    return True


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
        select(Revision.policy_ref, Revision.mode, Revision.observed_at).where(*criteria)
    ).one_or_none()
    if metadata is None:
        raise HTTPException(404, "Evidence unavailable")
    scope = CaptureScope(workspace_id, source_id, metadata.policy_ref)
    mode = AccessMode(metadata.mode)
    grant = load_grant(db, scope)
    now = datetime.now(UTC)
    if admit(scope, AccessMode.REFERENCE, grant, now=now).denied:
        raise HTTPException(404, "Evidence unavailable")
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
