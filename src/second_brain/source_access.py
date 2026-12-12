from uuid import UUID, uuid5

from sqlalchemy import text
from sqlalchemy.orm import Session

from second_brain.capture_models import Grant, Source
from second_brain.policy import AccessMode, CaptureScope, SourceGrant
from second_brain.telegram.models import TelegramBinding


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
        if binding is None or binding.blocked_reason is not None:
            return None
        if source_kind == "telegram" and binding.policy_ref != scope.policy_ref:
            return None
    grant = db.get(
        Grant, (scope.workspace_id, scope.source_id, scope.policy_ref), populate_existing=True
    )
    if grant is None:
        return None
    return SourceGrant(
        scope,
        source.is_public,
        source.enabled,
        AccessMode(grant.mode),
        grant.starts_at,
        grant.expires_at,
        grant.revoked_at,
    )
