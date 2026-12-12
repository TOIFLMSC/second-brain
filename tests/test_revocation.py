import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker
from test_capture import send

from second_brain import worker
from second_brain.capture_models import Capture, Grant, Job, Revision
from second_brain.jobs import claim
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.restore import replay
from second_brain.revoke import can_publish


def stored_reference(context):
    with Session(context[2]) as db:
        row = db.scalars(select(Revision)).one()
        return EvidenceRef(CaptureScope(row.workspace_id, row.source_id, row.policy_ref), row.id)


def journal_for(context, workspace_id):
    return context[0].app.state.settings.revocations.open(workspace_id)


def revoke(context):
    return context[0].post(f"/sources/{context[3]['source_id']}/revoke", headers=context[1])


def test_revoke_during_lease(capture_context):
    assert send(capture_context).status_code == 201
    factory = sessionmaker(bind=capture_context[2], expire_on_commit=False)
    with factory.begin() as db:
        lease = claim(db, now=datetime.now(UTC))
    assert lease
    ref = stored_reference(capture_context)
    entry = journal_for(capture_context, ref.scope.workspace_id).record(
        ref.scope.source_id,
        now=datetime.now(UTC),
    )
    worker.prepare(factory, lease, capture_context[0].app.state.settings.revocations)
    with factory() as db:
        assert db.scalar(select(Job.state)) == "failed"
    first = revoke(capture_context)
    assert first.status_code == 200 and first.json()["postgres"] == "purged"
    assert first.json()["receipt_id"] == str(entry.receipt_id)
    worker.prepare(factory, lease, capture_context[0].app.state.settings.revocations)
    assert revoke(capture_context).json() == first.json()
    with factory() as db:
        for model in (Capture, Revision, Job):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_revoked_as_of(capture_context):
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    as_of = datetime.now(UTC)
    location = f"/evidence/{ref.scope.source_id}/{ref.revision_id}"
    before = capture_context[0].get(location, params={"as_of": as_of.isoformat()})
    assert before.status_code == 200
    assert before.headers["cache-control"] == "no-store"
    assert before.json()["body"] == capture_context[3]["note"]
    # SQLite committed and PostgreSQL did not, so the old body is still physically present.
    journal_for(capture_context, ref.scope.workspace_id).record(ref.scope.source_id, now=as_of)
    with Session(capture_context[2]) as db:
        assert db.scalar(select(func.count()).select_from(Revision)) == 1
        assert not can_publish(
            db,
            capture_context[0].app.state.settings.revocations,
            [ref],
            AccessMode.ANALYZE,
            epoch=0,
        )
    after = capture_context[0].get(location, params={"as_of": as_of.isoformat()})
    assert after.status_code == 404 and capture_context[3]["note"] not in after.text
    assert send(capture_context, delivery_key="new-delivery").status_code == 403


def test_replay_tombstone(capture_context):
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    journal = journal_for(capture_context, ref.scope.workspace_id)
    entry = journal.record(ref.scope.source_id, now=datetime.now(UTC))
    for _ in range(2):
        with Session(capture_context[2]) as db, db.begin():
            assert replay(db, journal, minimum_epoch=entry.epoch, reset_sessions=False) == 1
    response = revoke(capture_context)
    assert response.json()["receipt_id"] == str(entry.receipt_id)
    assert response.json()["external_copies"] == "unknown"
    with Session(capture_context[2]) as db:
        assert db.scalar(select(func.count()).select_from(Revision)) == 0


def test_missing_journal_blocks_capture_and_current_lookup(capture_context):
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    journal = journal_for(capture_context, ref.scope.workspace_id)
    journal.path.unlink()
    denied = send(capture_context, delivery_key="new-after-journal-loss")
    assert denied.status_code == 503
    location = f"/evidence/{ref.scope.source_id}/{ref.revision_id}"
    assert capture_context[0].get(location).status_code == 503
    assert revoke(capture_context).status_code == 503


def test_journal_loss_does_not_consume_job_attempts(capture_context):
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    config = capture_context[0].app.state.settings.revocations
    journal_for(capture_context, ref.scope.workspace_id).path.unlink()
    factory = sessionmaker(bind=capture_context[2], expire_on_commit=False)
    assert not worker.run_once(factory)
    assert worker.run_once(factory, config)
    with factory() as db:
        job = db.scalars(select(Job)).one()
        assert job.state == "ready" and job.attempts == 0
        assert job.last_error == "journal_unavailable"


def test_raw_runtime_delete_requires_a_registered_revocation(capture_context):
    assert send(capture_context).status_code == 201
    with Session(capture_context[2]) as db, pytest.raises(ProgrammingError) as denied:
        db.execute(delete(Revision))
    assert denied.value.orig.sqlstate == "42501"
    assert (
        capture_context[0]
        .post(f"/sources/{uuid4()}/revoke", headers=capture_context[1])
        .status_code
        == 404
    )
    assert revoke(capture_context).status_code == 200


def test_expired_evidence_cannot_be_read_using_a_past_date(capture_context):
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    location = f"/evidence/{ref.scope.source_id}/{ref.revision_id}"
    before = datetime.now(UTC)
    assert capture_context[0].get(location, params={"as_of": before.isoformat()}).status_code == 200
    admin = make_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    url = capture_context[2].url.set(username=admin.username, password=admin.password)
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.begin() as conn:
            conn.execute(update(Grant).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    finally:
        engine.dispose()
    assert capture_context[0].get(location, params={"as_of": before.isoformat()}).status_code == 404
    assert UUID(revoke(capture_context).json()["receipt_id"])
