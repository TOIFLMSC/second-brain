from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import Select, or_, select, text
from sqlalchemy.orm import Session

from second_brain.capture_models import Grant, PilotSourceGrant, Source
from second_brain.policy import AccessMode, CaptureScope, SourceGrant
from second_brain.revocation_journal import JournalSnapshot
from second_brain.telegram.models import TelegramBinding


@dataclass(frozen=True)
class PilotIntake:
    message_id: int
    approval_digest: str


def manual_analysis_grants(
    workspace: UUID, snapshot: JournalSnapshot, now: datetime, *, before: datetime | None = None,
) -> Select[tuple[Grant]]:
    return select(Grant).join(Source, (Source.workspace_id == Grant.workspace_id) & (Source.id == Grant.source_id)).where(
        Grant.workspace_id == workspace, Source.kind == "manual", Source.enabled, Source.is_public,
        Grant.mode == AccessMode.ANALYZE.value, Grant.revoked_at.is_(None), Grant.expires_at > now,
        Grant.starts_at <= now if before is None else Grant.starts_at < before,
        Grant.source_id.not_in({entry.source_id for entry in snapshot.entries} | snapshot.scope_denials),
    )


def pilot_restriction(db: Session, binding: TelegramBinding) -> PilotSourceGrant | None:
    return db.scalar(select(PilotSourceGrant).where(
        PilotSourceGrant.workspace_id == binding.workspace_id,
        or_(PilotSourceGrant.source_id == binding.source_id,
            (PilotSourceGrant.peer_kind == binding.peer_kind) & (PilotSourceGrant.peer_id == binding.peer_id)),
    ))


def load_telegram_intake_grant(
    db: Session, scope: CaptureScope, *, pilot: PilotIntake | None = None, project_id: UUID | None = None,
) -> SourceGrant | None:
    """Keep pilot permissions out of the ordinary Telegram intake path."""
    binding = db.get(TelegramBinding, (scope.workspace_id, scope.source_id), populate_existing=True)
    if binding is None or binding.paused or binding.policy_ref != scope.policy_ref:
        return None
    restricted = pilot_restriction(db, binding)
    if restricted is None and pilot is None:
        return load_grant(db, scope, source_kind="telegram")
    if restricted is None or pilot is None or (
        restricted.source_id != scope.source_id or restricted.policy_ref != scope.policy_ref
        or restricted.generation != binding.generation or restricted.project_id != project_id
        or (restricted.peer_kind, restricted.peer_id) != (binding.peer_kind, binding.peer_id)
        or restricted.approval_digest != pilot.approval_digest or pilot.message_id not in restricted.message_ids
    ):
        return None
    if restricted.private_topic_id is not None:
        return private_pilot_grant(db, scope, restricted, binding)
    return load_grant(db, scope, source_kind="telegram")


def private_pilot_grant(
    db: Session, scope: CaptureScope, pilot: PilotSourceGrant, binding: TelegramBinding,
) -> SourceGrant | None:
    """Use only from the exact-post pilot after its selection or revision has been verified."""
    if (
        pilot.private_topic_id is None or not pilot.private_reader_id
        or (pilot.workspace_id, pilot.source_id, pilot.policy_ref)
        != (scope.workspace_id, scope.source_id, scope.policy_ref)
        or (binding.workspace_id, binding.source_id, binding.policy_ref) != (scope.workspace_id, scope.source_id, scope.policy_ref)
        or (binding.peer_kind, binding.peer_id, binding.topic_id, binding.generation)
        != (pilot.peer_kind, pilot.peer_id, pilot.private_topic_id, pilot.generation)
        or binding.username is not None or not binding.forum or binding.role != "collection" or binding.owner_id is not None
        or binding.paused or binding.blocked_reason is not None
    ):
        return None
    source = db.get(Source, (scope.workspace_id, scope.source_id), populate_existing=True)
    grant = db.get(Grant, (scope.workspace_id, scope.source_id, scope.policy_ref), populate_existing=True)
    if (source is None or source.kind != "telegram" or source.is_public or not source.enabled
            or grant is None or grant.mode != AccessMode.DENY or grant.expires_at != pilot.expires_at):
        return None
    return SourceGrant(scope, False, source.enabled, AccessMode.ANALYZE, grant.starts_at, grant.expires_at,
                       grant.revoked_at, private_pilot_only=True)


def lock_source(db: Session, workspace_id: UUID, source_id: UUID) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:source:{workspace_id}:{source_id}"},
    ).close()


def try_lock_source(db: Session, workspace_id: UUID, source_id: UUID) -> bool:
    return bool(db.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:source:{workspace_id}:{source_id}"},
    ))


def lock_telegram_peer(db: Session, workspace_id: UUID, peer_kind: str, peer_id: int) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:telegram-peer:{workspace_id}:{peer_kind}:{peer_id}"},
    ).close()


def telegram_scope_id(workspace_id: UUID, peer_kind: str, peer_id: int, topic_id: int | None) -> UUID:
    return uuid5(workspace_id, f"telegram:{peer_kind}:{peer_id}:{topic_id or 0}")


def current_binding(db: Session, scope: CaptureScope) -> bool:
    """Run after locking the source when starting new evidence processing."""
    binding = db.get(TelegramBinding, (scope.workspace_id, scope.source_id), populate_existing=True)
    return binding is None or binding.policy_ref == scope.policy_ref


def load_grant(
    db: Session, scope: CaptureScope, *, source_kind: str | None = None
) -> SourceGrant | None:
    source = db.get(Source, (scope.workspace_id, scope.source_id), populate_existing=True)
    if source is None or (source_kind is not None and source.kind != source_kind):
        return None
    if source.kind == "telegram":
        binding = db.get(TelegramBinding, (scope.workspace_id, scope.source_id), populate_existing=True)
        if binding is None or binding.username is None or binding.blocked_reason is not None:
            return None
        if source_kind == "telegram" and binding.policy_ref != scope.policy_ref:
            return None
    grant = db.get(
        Grant, (scope.workspace_id, scope.source_id, scope.policy_ref), populate_existing=True
    )
    if grant is None:
        return None
    pilot = db.get(PilotSourceGrant, (scope.workspace_id, scope.source_id)) if source.kind == "telegram" else None
    mode, expires_at = AccessMode(grant.mode), grant.expires_at
    if pilot is not None and pilot.policy_ref == scope.policy_ref:
        if mode is not AccessMode.DENY:
            return None
        mode, expires_at = AccessMode.ANALYZE, min(expires_at, pilot.expires_at)
    return SourceGrant(
        scope,
        source.is_public,
        source.enabled,
        mode,
        grant.starts_at,
        expires_at,
        grant.revoked_at,
    )
