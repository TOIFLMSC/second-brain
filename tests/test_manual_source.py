from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_inbox import fixture_admin

from second_brain.capture_models import Grant
from second_brain.db import Owner
from second_brain.manual_source import ManualSourceUnavailable, provision


@pytest.mark.parametrize("revoked", [True, False])
def test_provisioned_manual_source_enables_inbox_without_reusing_ended_access(capture_context, revoked):
    client, headers, _, original = capture_context
    journal = client.app.state.settings.revocations
    expiry = datetime.now(UTC) + timedelta(days=7)
    admin = fixture_admin(capture_context)

    def configure():
        with Session(admin) as db:
            return provision(db, journal, expiry)

    try:
        already_active = configure()
        assert already_active["source_id"] == original["source_id"]
        assert already_active["policy_ref"] == original["policy_ref"]
        assert datetime.fromisoformat(already_active["expires_at"]) < expiry
        if revoked:
            reply = client.post(f"/sources/{original['source_id']}/revoke", headers=headers)
            assert reply.status_code == 200, reply.text
        else:
            with Session(admin) as db, db.begin():
                workspace = db.scalar(select(Owner.workspace_id))
                grant = db.get(Grant, (workspace, UUID(original["source_id"]), UUID(original["policy_ref"])))
                grant.expires_at = datetime.now(UTC) - timedelta(hours=1)
        note = {"request_id": str(uuid4()), "title": "Synthetic first launch", "note": "Owner fixture note.",
                "origin": "https://example.test/first-launch"}
        missing = client.post("/inbox/captures", headers=headers, json=note)
        assert missing.status_code == 409 and missing.json()["detail"]["code"] == "manual_source_unavailable"

        with ThreadPoolExecutor(max_workers=2) as pool, Session(admin) as db, db.begin():
            # Another writer can hold the owner key while it records evidence.
            db.scalar(select(Owner.id).with_for_update(read=True, key_share=True))
            first, second = pool.submit(configure), pool.submit(configure)
            one, two = first.result(timeout=5), second.result(timeout=5)
        assert one == two and one["source_id"] != original["source_id"]
        assert datetime.fromisoformat(one["expires_at"]) == expiry
        assert client.post("/inbox/captures", headers=headers, json=note).status_code == 201
    finally:
        admin.dispose()


def test_provision_does_not_overlap_a_scheduled_manual_grant(capture_context):
    client, _, _, original = capture_context
    journal = client.app.state.settings.revocations
    now = datetime.now(UTC)
    begins = now + timedelta(hours=2)
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            owner = db.get(Owner, 1)
            grant = db.get(Grant, (owner.workspace_id, UUID(original["source_id"]), UUID(original["policy_ref"])))
            grant.starts_at, grant.expires_at = begins, begins + timedelta(days=1)
        with Session(admin) as db, pytest.raises(ManualSourceUnavailable, match="overlap"):
            provision(db, journal, begins + timedelta(minutes=1))
        with Session(admin) as db:
            assert provision(db, journal, begins)["source_id"] != original["source_id"]
    finally:
        admin.dispose()
