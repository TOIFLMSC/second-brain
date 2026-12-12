import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from test_access import bind, client_for

from second_brain import worker
from second_brain.capture_models import Capture, Grant, Job, Revision, Source
from second_brain.captures import predecessor_as_of
from second_brain.db import Owner
from second_brain.jobs import LEASE_TIME, MAX_ATTEMPTS, claim, complete, retry


@pytest.fixture
def capture_context(database_url):
    source_id, grant_id = uuid4(), uuid4()
    runtime = create_engine(database_url, hide_parameters=True)
    admin_url = make_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    admin = create_engine(
        make_url(database_url).set(username=admin_url.username, password=admin_url.password),
        hide_parameters=True,
    )
    try:
        with client_for(database_url) as client:
            headers = bind(client)
            with Session(admin) as db, db.begin():
                workspace_id = db.scalars(select(Owner.workspace_id)).one()
                db.add(
                    Source(
                        workspace_id=workspace_id,
                        id=source_id,
                        kind="manual",
                        is_public=True,
                        enabled=True,
                    )
                )
                db.flush()
                db.add(
                    Grant(
                        workspace_id=workspace_id,
                        source_id=source_id,
                        id=grant_id,
                        mode="analyze",
                        starts_at=datetime.now(UTC) - timedelta(days=1),
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                    )
                )
            yield (
                client,
                headers,
                runtime,
                {
                    "source_id": str(source_id),
                    "policy_ref": str(grant_id),
                    "external_key": "item-1",
                    "delivery_key": "delivery-1",
                    "source_order": 1,
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "origin": "https://example.test/item-1",
                    "owner_selected": True,
                    "operation": "analyze",
                    "note": "Allowed synthetic body",
                },
            )
    finally:
        runtime.dispose()
        admin.dispose()


def send(context, **changes):
    client, headers, _, payload = context
    return client.post("/captures", headers=headers, json={**payload, **changes})


def test_no_body_on_deny(capture_context, caplog, capsys):
    marker = "denied-test-marker-730"
    response = send(capture_context, policy_ref=str(uuid4()), note=marker)
    assert response.status_code == 403
    assert response.json()["status"] == "denied"
    assert marker not in response.text + caplog.text + capsys.readouterr().out
    with Session(capture_context[2]) as db:
        for model in (Capture, Revision, Job):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_commit_then_crash(capture_context):
    # Discard the first response as if the caller lost the connection after commit.
    send(capture_context)
    second = send(capture_context)
    assert second.status_code == 200
    with Session(capture_context[2]) as db:
        receipt = db.scalars(select(Capture)).one()
        assert second.json()["capture_id"] == str(receipt.id)
        assert db.scalar(select(func.count()).select_from(Job)) == 1
    conflict = send(capture_context, note="Changed body on same delivery")
    assert conflict.status_code == 409


def test_a_b_a(capture_context):
    for order, body in enumerate(("A", "B", "A"), 1):
        response = send(capture_context, source_order=order, delivery_key=f"d-{order}", note=body)
        assert response.status_code == 201
    with Session(capture_context[2]) as db:
        revisions = db.scalars(select(Revision).order_by(Revision.source_order)).all()
        assert [row.body for row in revisions] == ["A", "B", "A"]
        assert [row.observed_predecessor_id for row in revisions] == [
            None,
            revisions[0].id,
            revisions[1].id,
        ]


def test_late_event_keeps_latest_revision_and_reference_skips_job(capture_context):
    for order, body in ((1, "A"), (3, "C"), (2, "B")):
        reply = send(capture_context, source_order=order, delivery_key=f"d-{order}", note=body)
        assert reply.status_code == 201
    assert reply.json()["late"] is True
    repeated = send(capture_context, source_order=4, delivery_key="d-4", note="C")
    assert repeated.json()["status"] == "unchanged"
    link = send(
        capture_context,
        external_key="reference",
        delivery_key="reference",
        operation="reference",
        note="excluded-reference-test-marker",
    )
    assert link.status_code == 201
    with Session(capture_context[2]) as db:
        assert db.scalar(select(func.count()).select_from(Job)) == 3
        references = db.scalars(select(Revision).where(Revision.mode == "reference")).all()
        assert len(references) == 1 and references[0].body is None


def test_late_event_restores_a_return_to_the_same_text(capture_context):
    for order, body in ((1, "A"), (3, "A"), (2, "B")):
        reply = send(capture_context, source_order=order, delivery_key=f"d-{order}", note=body)
        assert reply.status_code == 201
        if order == 3:
            original_receipt = reply.json()
    retry_response = send(capture_context, source_order=3, delivery_key="d-3", note="A")
    assert retry_response.json() == original_receipt
    with Session(capture_context[2]) as db:
        jobs = db.scalars(select(Job)).all()
        assert len(jobs) == 3
        revisions = db.scalars(select(Revision).order_by(Revision.source_order)).all()
        assert [row.body for row in revisions] == ["A", "B", "A"]
        assert {job.revision_id for job in jobs} == {row.id for row in revisions}
        last = revisions[2]
        old = predecessor_as_of(db, last, as_of=last.observed_at)
        current = predecessor_as_of(db, last, as_of=datetime.now(UTC))
        assert old is not None and old.id == revisions[0].id
        assert current is not None and current.id == revisions[1].id


def test_two_workers(capture_context):
    assert send(capture_context).status_code == 201
    barrier = Barrier(2)
    now = datetime.now(UTC)

    def consume():
        with Session(capture_context[2]) as db, db.begin():
            barrier.wait(timeout=10)
            return claim(db, now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        consumers = [pool.submit(consume) for _ in range(2)]
        leases = [lease for future in consumers if (lease := future.result(timeout=15))]
    assert len(leases) == 1
    with Session(capture_context[2]) as db, db.begin():
        assert complete(db, leases[0], now=now)
        assert not complete(db, leases[0], now=now)
        assert db.scalar(select(Job.state)) == "done"


def test_retry_delay_and_stale_lease(capture_context):
    assert send(capture_context).status_code == 201
    now = datetime.now(UTC)
    with Session(capture_context[2]) as db:
        with db.begin():
            first = claim(db, now=now)
            assert first and retry(db, first, now=now)
            assert claim(db, now=now) is None
        with db.begin():
            second = claim(db, now=now + timedelta(seconds=10))
            assert second and second.token != first.token
            assert not complete(db, first, now=now + timedelta(seconds=10))
            assert complete(db, second, now=now + timedelta(seconds=10))
        with db.begin():
            assert db.scalar(text("SELECT attempts FROM capture_jobs")) == 2


def test_exhausted_job_is_visible(capture_context):
    assert send(capture_context).status_code == 201
    now = datetime.now(UTC)
    with Session(capture_context[2]) as db:
        for attempt in range(MAX_ATTEMPTS):
            with db.begin():
                lease = claim(db, now=now)
                assert lease and lease.attempts == attempt + 1
            now += LEASE_TIME
        with db.begin():
            assert claim(db, now=now) is None
    response = capture_context[0].get("/captures/jobs/failed")
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(lease.job_id),
            "stage": "prepare",
            "attempts": MAX_ATTEMPTS,
            "last_error": "lease_expired",
        }
    ]


def test_worker_records_retry_after_failed_processing(capture_context, monkeypatch):
    assert send(capture_context).status_code == 201

    def fail(_factory, _lease):
        raise OperationalError("read failed", None, RuntimeError("synthetic transport issue"))

    monkeypatch.setattr(worker, "prepare", fail)
    factory = sessionmaker(bind=capture_context[2], expire_on_commit=False)
    assert worker.run_once(factory)
    with factory() as db:
        job = db.scalars(select(Job)).one()
        assert job.state == "ready" and job.attempts == 1
        assert job.last_error == "transient_error"
        assert job.available_at > datetime.now(UTC)


def test_worker_cannot_commit_after_expiry_without_another_claim(capture_context):
    assert send(capture_context).status_code == 201
    with Session(capture_context[2]) as db, db.begin():
        lease = claim(db, now=datetime.now(UTC))
        assert lease
        db.execute(update(Job).values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        assert not complete(db, lease)
        assert db.scalar(select(Job.state)) == "running"
