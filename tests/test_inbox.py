import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_capture import send
from test_decisions import new_project, publish, refusal
from test_revocation import journal_for, revoke, stored_reference

from second_brain import inbox
from second_brain.capture_models import Capture, Grant, Job, Source
from second_brain.db import Owner, grant_runtime_privileges
from second_brain.jobs import claim, settle


def manual(project_id=None):
    return {
        "request_id": str(uuid4()),
        "title": "Сохранить часовой пояс",
        "origin": "https://example.test/format",
        "note": "Сверить исходную зону в учебном примере.",
        "project_id": project_id,
    }


def fixture_admin(context):
    admin = make_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    return create_engine(
        context[2].url.set(username=admin.username, password=admin.password), hide_parameters=True
    )


def add_source(context):
    source_id, grant_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    engine = fixture_admin(context)
    try:
        with Session(engine) as db, db.begin():
            workspace_id = db.scalars(select(Owner.workspace_id)).one()
            db.add(Source(
                workspace_id=workspace_id, id=source_id, kind="manual", is_public=True, enabled=True,
            ))
            db.flush()
            db.add(Grant(
                workspace_id=workspace_id, source_id=source_id, id=grant_id, mode="analyze",
                starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=1),
            ))
    finally:
        engine.dispose()
    return {"source_id": str(source_id), "policy_ref": str(grant_id)}


def test_manual_capture_is_visible_after_retry(capture_context):
    client, headers, _, _ = capture_context
    project_id = new_project(capture_context)
    request = manual(project_id)
    endpoint = "/inbox/captures"
    assert client.post(endpoint, json=request).status_code == 403
    result = client.post(endpoint, json=request, headers=headers)
    assert result.status_code == 201
    repeated = client.post(endpoint, json=request, headers=headers)
    assert repeated.status_code == 200 and repeated.json() == result.json()
    assert client.post(
        endpoint, json={**request, "title": "Изменено"}, headers=headers
    ).status_code == 409
    capture_id = result.json()["capture_id"]
    items = client.get("/inbox", params={"project_id": project_id}).json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == capture_id and items[0]["status"] == "pending"
    assert items[0]["title"] == request["title"]
    detail = client.get(f"{endpoint}/{capture_id}")
    assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
    assert detail.json()["note"] == request["note"]


def test_failed_capture_is_requeued_in_place(capture_context):
    client, headers, engine, _ = capture_context
    response = client.post("/inbox/captures", headers=headers, json=manual())
    assert response.status_code == 201
    path = f"/inbox/captures/{response.json()['capture_id']}"
    now = datetime.now(UTC) + timedelta(seconds=1)
    with Session(engine) as db, db.begin():
        lease = claim(db, now=now)
        assert lease is not None
        assert settle(db, lease, now=now, state="failed", reason="retry_limit")
    assert client.get(path).json()["status"] == "failed"
    assert client.post(f"{path}/retry", headers=headers).json()["status"] == "pending"
    assert client.post(f"{path}/retry", headers=headers).json()["status"] == "pending"
    with Session(engine) as db, db.begin():
        job = db.scalars(select(Job)).one()
        assert job.id == lease.job_id and job.attempts == 0
        next_lease = claim(db, now=datetime.now(UTC) + timedelta(seconds=1))
        assert next_lease and settle(db, next_lease, state="done")
    assert client.get(path).json()["status"] == "prepared"


def test_inbox_uses_latest_proposal_and_lists_reference_separately(decision_context):
    client, headers, _, _ = decision_context
    project_id = new_project(decision_context)
    first = publish(decision_context, project_id)
    saved = client.post("/decisions", json=refusal(first), headers=headers)
    assert saved.status_code == 201
    older = client.get("/inbox", params={"project_id": project_id}).json()["items"]
    assert [(row["id"], row["status"]) for row in older] == [(first["idea_id"], "decided")]
    second = publish(decision_context, project_id, idea_id=first["idea_id"], source_order=3)
    assert send(decision_context, source_order=2, delivery_key="late", note="Late edition").status_code == 201
    reference = send(
        decision_context, external_key="reference", delivery_key="reference", operation="reference"
    )
    assert reference.status_code == 201
    items = client.get("/inbox").json()["items"]
    assert len(items) == 2
    assert {row["status"] for row in items} == {"reference_only", "needs_decision"}
    assert client.get(f"/ideas/{second['idea_id']}", params={"version": 1}).json()["version"] == 1
    assert client.get(
        f"/ideas/{second['idea_id']}",
        params={"version": 1, "as_of": datetime.now(UTC).isoformat()},
    ).status_code == 422


def test_revoked_inbox_never_returns_dependent_text(capture_context):
    client, headers, _, _ = capture_context
    request = manual()
    posted = client.post("/inbox/captures", headers=headers, json=request)
    assert posted.status_code == 201
    path = "/inbox/captures/" + posted.json()["capture_id"]
    ref = stored_reference(capture_context)
    journal_for(capture_context, ref.scope.workspace_id).record(
        ref.scope.source_id, now=datetime.now(UTC)
    )
    for read in (client.get("/inbox"), client.get(path)):
        assert request["title"] not in read.text and request["note"] not in read.text
    assert client.get("/inbox").json()["items"] == []
    assert client.get(path).status_code == 404
    assert client.post(f"{path}/retry", headers=headers).status_code == 404
    assert revoke(capture_context).status_code == 200
    assert client.get(path).status_code == 404
    assert client.delete("/session", headers=headers).status_code == 204
    assert client.get("/inbox").status_code == 401


def test_retry_cannot_rebind_an_already_accepted_note_after_revocation(capture_context):
    client, headers, engine, _ = capture_context
    entry = manual()
    assert client.post("/inbox/captures", headers=headers, json=entry).status_code == 201
    add_source(capture_context)
    assert revoke(capture_context).status_code == 200
    assert client.post("/inbox/captures", headers=headers, json=entry).status_code == 403
    with Session(engine) as db:
        assert db.scalars(select(Capture)).all() == []
        assert db.scalars(select(Job)).all() == []


def test_inbox_reselects_a_page_when_the_initial_sources_are_revoked(capture_context, monkeypatch):
    client, _, _, _ = capture_context
    old = send(capture_context, **add_source(capture_context), external_key="still-available")
    assert old.status_code == 201
    assert send(capture_context, external_key="gone-1").status_code == 201
    assert send(capture_context, external_key="gone-2", delivery_key="gone-2").status_code == 201
    ref = stored_reference_for_initial_source(capture_context)
    original = inbox.inbox_candidates
    changed = False

    def candidates(*args):
        nonlocal changed
        rows = original(*args)
        if not changed:
            changed = True
            journal_for(capture_context, ref[0]).record(ref[1], now=datetime.now(UTC))
        return rows

    monkeypatch.setattr(inbox, "inbox_candidates", candidates)
    page = client.get("/inbox", params={"limit": 1})
    assert page.status_code == 200
    assert [item["id"] for item in page.json()["items"]] == [old.json()["capture_id"]]


def stored_reference_for_initial_source(context):
    with Session(context[2]) as db:
        source_id = db.scalar(select(Source.id).where(Source.id == context[3]["source_id"]))
        workspace_id = db.scalars(select(Owner.workspace_id)).one()
        return workspace_id, source_id


def test_inbox_paginates_and_downgrade_masks_material(capture_context):
    client, headers, _, _ = capture_context
    first = client.post("/inbox/captures", headers=headers, json=manual())
    second = client.post("/inbox/captures", headers=headers, json=manual())
    assert first.status_code == second.status_code == 201
    page = client.get("/inbox", params={"limit": 1}).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    following = client.get("/inbox", params={"limit": 1, "cursor": page["next_cursor"]}).json()
    assert following["items"][0]["id"] != page["items"][0]["id"]
    assert following["next_cursor"] is None
    engine = fixture_admin(capture_context)
    try:
        with engine.begin() as conn:
            conn.execute(update(Grant).values(mode="reference"))
    finally:
        engine.dispose()
    path = "/inbox/captures/" + first.json()["capture_id"]
    detail = client.get(path).json()
    assert detail["status"] == "reference_only"
    assert detail["title"] is None and detail["note"] is None and detail["origin"]


def test_unchanged_observation_does_not_duplicate_a_visible_proposal(decision_context):
    client, _, _, _ = decision_context
    first = publish(decision_context, new_project(decision_context))
    repeated = send(
        decision_context, source_order=2, delivery_key="new-observation",
        note="Evidence for synthetic edition 1.",
    )
    assert repeated.status_code == 201 and repeated.json()["status"] == "unchanged"
    items = client.get("/inbox").json()["items"]
    assert [(row["id"], row["kind"]) for row in items] == [(first["idea_id"], "idea")]
from alembic import command
from alembic.config import Config


def test_existing_capture_receipt_is_stable_across_inbox_migration(capture_context):
    original = send(capture_context)
    assert original.status_code == 201
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    engine = fixture_admin(capture_context)
    try:
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.downgrade(config, "004_decisions")
            command.upgrade(config, "head")
            command.check(config)
            schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
            grant_runtime_privileges(conn, "sb_runtime", schema)
    finally:
        engine.dispose()
    retry = send(capture_context)
    assert retry.status_code == 200 and retry.json() == original.json()


def test_unchanged_delivery_keeps_a_failed_return_transition_retryable(decision_context):
    client, headers, engine, _ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    changed = send(decision_context, source_order=2, delivery_key="middle", note="Changed content")
    reverted = send(
        decision_context, source_order=3, delivery_key="returned",
        note="Evidence for synthetic edition 1.",
    )
    repeated = send(
        decision_context, source_order=4, delivery_key="identical-return",
        note="Evidence for synthetic edition 1.",
    )
    assert changed.status_code == reverted.status_code == repeated.status_code == 201
    with Session(engine) as db, db.begin():
        return_revision = db.scalar(
            select(Capture.revision_id).where(Capture.id == UUID(reverted.json()["capture_id"]))
        )
        db.execute(update(Job).where(Job.revision_id == return_revision).values(state="failed"))
    capture_id = repeated.json()["capture_id"]
    items = client.get("/inbox").json()["items"]
    assert {(row["id"], row["status"]) for row in items} == {
        (proposal["idea_id"], "needs_decision"), (capture_id, "failed"),
    }
    retry = client.post(f"/inbox/captures/{capture_id}/retry", headers=headers)
    assert retry.status_code == 200 and retry.json()["status"] == "pending"


def test_insufficient_evidence_is_visible_without_an_available_decision(decision_context):
    client, headers, _, _ = decision_context
    gap = "Нужен пример с исключением для одной даты."
    proposal = publish(decision_context, new_project(decision_context), missing_evidence=gap)
    assert proposal["missing_evidence"] == gap
    [item] = client.get("/inbox").json()["items"]
    assert item["status"] == "insufficient"
    attempt = client.post("/decisions", json=refusal(proposal), headers=headers)
    assert attempt.status_code == 409 and attempt.json()["detail"]["code"] == "insufficient_evidence"
    assert client.get("/decisions").json() == []
    assert revoke(decision_context).status_code == 200
    assert gap not in client.get(f"/ideas/{proposal['idea_id']}").text
