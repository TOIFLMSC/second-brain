"""Decide whether a registered source may be used for a capture operation."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class AccessMode(StrEnum):
    DENY = "deny"
    REFERENCE = "reference"
    ANALYZE = "analyze"


@dataclass(frozen=True)
class CaptureScope:
    workspace_id: UUID
    source_id: UUID
    policy_ref: UUID


@dataclass(frozen=True)
class EvidenceRef:
    scope: CaptureScope
    revision_id: UUID


@dataclass(frozen=True)
class SourceGrant:
    scope: CaptureScope
    is_public: bool
    source_enabled: bool
    mode: AccessMode
    starts_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    private_pilot_only: bool = False


@dataclass(frozen=True)
class Admission:
    mode: AccessMode
    reason: str | None = None

    @property
    def denied(self) -> bool:
        return self.mode is AccessMode.DENY


def admit(
    scope: CaptureScope, operation: AccessMode, grant: SourceGrant | None, *, now: datetime
) -> Admission:
    """Evaluate trusted grant metadata without inspecting the captured body."""
    if grant is None or grant.scope != scope:
        return Admission(AccessMode.DENY, "grant_unavailable")
    if not (grant.is_public or grant.private_pilot_only) or not grant.source_enabled or grant.revoked_at is not None:
        return Admission(AccessMode.DENY, "source_unavailable")
    if any(value.utcoffset() is None for value in (now, grant.starts_at, grant.expires_at)):
        return Admission(AccessMode.DENY, "grant_time_invalid")
    if not grant.starts_at <= now < grant.expires_at:
        return Admission(AccessMode.DENY, "grant_inactive")
    if operation is AccessMode.REFERENCE and grant.mode in (AccessMode.REFERENCE, AccessMode.ANALYZE):
        return Admission(AccessMode.REFERENCE)
    if operation is AccessMode.ANALYZE and grant.mode is AccessMode.ANALYZE:
        return Admission(AccessMode.ANALYZE)
    return Admission(AccessMode.DENY, "operation_not_allowed")
