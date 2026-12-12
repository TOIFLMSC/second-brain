from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from second_brain.policy import AccessMode, CaptureScope, SourceGrant, admit

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
SCOPE = CaptureScope(workspace_id=uuid4(), source_id=uuid4(), policy_ref=uuid4())
GRANT = SourceGrant(
    scope=SCOPE,
    is_public=True,
    source_enabled=True,
    mode=AccessMode.ANALYZE,
    starts_at=NOW - timedelta(days=1),
    expires_at=NOW + timedelta(days=1),
)


def test_admit_matches_workspace_source_and_current_policy():
    assert admit(SCOPE, AccessMode.ANALYZE, GRANT, now=NOW).mode is AccessMode.ANALYZE
    for field in ("workspace_id", "source_id", "policy_ref"):
        assert admit(replace(SCOPE, **{field: uuid4()}), AccessMode.ANALYZE, GRANT, now=NOW).denied


@pytest.mark.parametrize(
    "change",
    [
        {"is_public": False},
        {"source_enabled": False},
        {"revoked_at": NOW},
        {"expires_at": NOW},
        {"starts_at": NOW + timedelta(seconds=1)},
    ],
)
def test_admit_denies_unavailable_or_outdated_source(change):
    assert admit(SCOPE, AccessMode.ANALYZE, replace(GRANT, **change), now=NOW).denied


def test_reference_does_not_authorize_analysis():
    reference = replace(GRANT, mode=AccessMode.REFERENCE)
    assert admit(SCOPE, AccessMode.ANALYZE, reference, now=NOW).denied
    assert admit(SCOPE, AccessMode.REFERENCE, reference, now=NOW).mode is AccessMode.REFERENCE
    assert admit(SCOPE, AccessMode.REFERENCE, GRANT, now=NOW).mode is AccessMode.REFERENCE


def test_missing_grant_and_naive_time_fail_closed():
    assert admit(SCOPE, AccessMode.REFERENCE, None, now=NOW).denied
    naive_grant = replace(GRANT, expires_at=NOW.replace(tzinfo=None))
    assert admit(SCOPE, AccessMode.ANALYZE, naive_grant, now=NOW).denied
