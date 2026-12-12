from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from second_brain.capture_models import Grant, Source
from second_brain.policy import AccessMode, CaptureScope, SourceGrant


def lock_source(db: Session, workspace_id: UUID, source_id: UUID) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:source:{workspace_id}:{source_id}"},
    ).close()


def load_grant(
    db: Session, scope: CaptureScope, *, manual_only: bool = False
) -> SourceGrant | None:
    source = db.get(Source, (scope.workspace_id, scope.source_id), populate_existing=True)
    if source is None or (manual_only and source.kind != "manual"):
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
