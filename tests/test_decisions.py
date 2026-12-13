import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session
from test_access import PROJECT
from test_capture import send
from test_revocation import journal_for, revoke, stored_reference

from second_brain import decisions, ideas
from second_brain.capture_models import Grant
from second_brain.db import Project
from second_brain.restore import replay
from second_brain.source_access import lock_source


def new_project(context):
    client, headers, *_ = context
    result = client.post("/projects", json=PROJECT, headers=headers)
    assert result.status_code == 201
    project_id = result.json()["id"]
    assert client.post(f"/projects/{project_id}/confirm", headers=headers).status_code == 201
    return project_id


def publish(context, project_id, *, idea_id=None, source_order=1, **change):
    client, headers, *_ = context
    capture = send(
        context,
        source_order=source_order,
        delivery_key=f"delivery-{source_order}",
        note=f"Evidence for synthetic edition {source_order}.",
    )
    assert capture.status_code == 201, capture.text
    request = {
        **proposal_body(capture.json()["capture_id"], project_id),
        "idea_id": idea_id,
        "title": f"Reminder export, edition {source_order}",
        **change,
    }
    published = client.post("/testing/proposals", headers=headers, json=request)
    assert published.status_code == 201, published.text
    return published.json()


def proposal_body(capture_id, project_id):
    return {
        "capture_id": capture_id,
        "project_id": project_id,
        "title": "Synthetic reminder export",
        "summary": "Check the format on synthetic schedules.",
        "next_step": "Compare local reminder time after import.",
    }


def refusal(proposal, **changes):
    return {
        "proposal_id": proposal["proposal_id"],
        "expected_version": proposal["version"],
        "action_key": str(uuid4()),
        "reason": "Исходная зона не сохраняется.",
        "return_condition": "Экспорт включает зону IANA.",
        **changes,
    }


def test_decision_routes_and_testing_switch(capture_context):
    client, headers, *_ = capture_context
    empty = client.get("/decisions")
    assert empty.status_code == 200 and empty.json() == []
    assert client.post("/testing/proposals", headers=headers, json={}).status_code == 404
    assert client.post("/decisions", json={}).status_code == 403
    assert client.delete("/session", headers=headers).status_code == 204
    assert client.get("/decisions").status_code == 401


def test_stale_proposal_and_immutable_reason(decision_context):
    client, headers, *_ = decision_context
    project_id = new_project(decision_context)
    first = publish(decision_context, project_id)
    path = f"/ideas/{first['idea_id']}"
    assert client.get(path).json() == first
    original = refusal(first)
    saved = client.post("/decisions", json=original, headers=headers)
    assert saved.status_code == 201
    cutoff = datetime.now(UTC)
    second = publish(decision_context, project_id, idea_id=first["idea_id"], source_order=2)
    assert client.get(path).json()["version"] == 2
    as_of = client.get(path, params={"as_of": cutoff.isoformat()})
    assert as_of.status_code == 200 and as_of.json()["proposal_id"] == first["proposal_id"]
    assert as_of.json()["current_version"] == 2
    stale = client.post("/decisions", json=refusal(first), headers=headers)
    assert stale.status_code == 409 and stale.json()["detail"]["current_version"] == 2
    duplicate = client.post("/decisions", json=original, headers=headers)
    assert duplicate.status_code == 200 and duplicate.json() == saved.json()
    altered = {**original, "reason": "Изменённый текст"}
    assert client.post("/decisions", json=altered, headers=headers).status_code == 409
    assert client.get("/decisions").json() == [saved.json()]
    day = datetime.fromisoformat(saved.json()["decided_at"]).astimezone(UTC).date().isoformat()
    assert client.get("/decisions", params={"q": "ИСХОДНАЯ", "date": day}).json() == [saved.json()]
    assert client.get("/decisions", params={"date": "2000-01-01"}).json() == []
    later = client.post(
        "/decisions",
        json=refusal(second, reason="Нет проверки перехода времени."),
        headers=headers,
    )
    assert later.status_code == 201
    assert client.get(f"/decisions/{saved.json()['id']}").json() == saved.json()
    assert len(client.get("/decisions").json()) == 2


def test_concurrent_retries_return_one_receipt(decision_context):
    client, headers, *_ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    payload = refusal(proposal)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: client.post("/decisions", json=payload, headers=headers), range(2)
        ))
    assert sorted(result.status_code for result in results) == [200, 201]
    assert results[0].json() == results[1].json()
    assert client.get("/decisions").json() == [results[0].json()]


def test_decision_service_uses_callers_transaction(decision_context):
    client, headers, engine, _ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    payload = refusal(proposal)
    body = decisions.DeclineRequest.model_validate(payload)
    workspace_id = stored_reference(decision_context).scope.workspace_id
    config = client.app.state.settings.revocations

    with Session(engine) as db:
        discarded, created = decisions.record_decline(db, config, workspace_id, body)
        assert created
        db.rollback()

    assert client.get("/decisions").json() == []
    with Session(engine) as db, db.begin():
        saved, created = decisions.record_decline(db, config, workspace_id, body)
        assert created and saved.id != discarded.id

    retry = client.post("/decisions", json=payload, headers=headers)
    assert retry.status_code == 200 and retry.headers["cache-control"] == "no-store"
    assert retry.json() == saved.model_dump(mode="json")
    assert client.get("/decisions").json() == [retry.json()]


def test_decision_service_rechecks_a_preloaded_project_under_lock(decision_context):
    client, headers, engine, _ = decision_context
    project_id = new_project(decision_context)
    proposal = publish(decision_context, project_id)
    workspace_id = stored_reference(decision_context).scope.workspace_id
    body = decisions.DeclineRequest.model_validate(refusal(proposal))
    config = client.app.state.settings.revocations

    with Session(engine) as db:
        project = db.get(Project, (workspace_id, UUID(project_id)))
        assert project is not None and project.archived_at is None
        archived = client.post(f"/projects/{project_id}/archive", headers=headers)
        assert archived.status_code == 200 and archived.json()["archived_at"]
        with pytest.raises(HTTPException) as error:
            decisions.record_decline(db, config, workspace_id, body)
        assert error.value.status_code == 409 and error.value.detail == {"code": "project_archived"}

    assert client.get("/decisions").json() == []


def test_revocation_hides_and_purges_dependent_data(decision_context):
    client, headers, engine, _ = decision_context
    first = publish(decision_context, new_project(decision_context))
    payload = refusal(first)
    saved = client.post("/decisions", json=payload, headers=headers).json()
    path = f"/ideas/{first['idea_id']}"
    journal = journal_for(decision_context, stored_reference(decision_context).scope.workspace_id)
    cutoff = datetime.now(UTC)
    journal.record(stored_reference(decision_context).scope.source_id, now=cutoff)
    assert client.get(path, params={"as_of": cutoff.isoformat()}).status_code == 404
    assert client.get("/decisions", params={"q": "исходная"}).json() == []
    detail = client.get(f"/decisions/{saved['id']}").json()
    assert detail["id"] == saved["id"] and detail["decided_at"] == saved["decided_at"]
    assert detail["reason"] is None and detail["return_condition"] is None
    assert detail["title"] is None and detail["evidence_status"] == "unavailable"
    assert client.post("/decisions", json=payload, headers=headers).status_code == 404
    with Session(engine) as db, db.begin():
        assert replay(db, journal, minimum_epoch=1, reset_sessions=False) == 1
    assert revoke(decision_context).status_code == 200
    assert client.get("/decisions").json() == [detail]
    with Session(engine) as db:
        assert db.scalar(text("SELECT count(*) FROM proposal_contents")) == 0
        assert db.scalar(text("SELECT count(*) FROM decision_details")) == 0
        assert db.scalar(text("SELECT count(*) FROM decisions")) == 1
    updates = {
        "ideas": "project_revision", "proposals": "published_at", "proposal_contents": "title",
        "decisions": "decided_at", "decision_details": "reason",
    }
    for sql in (
        *(f"UPDATE {table} SET {field} = {field}" for table, field in updates.items()),
        *(f"DELETE FROM {table}" for table in updates),
    ):
        with Session(engine) as db, pytest.raises(ProgrammingError) as error:
            db.execute(text(sql))
        assert error.value.orig.sqlstate == "42501"


def test_unavailable_revocation_journal_blocks_decisions(decision_context):
    client, headers, *_ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    ref = stored_reference(decision_context)
    journal_for(decision_context, ref.scope.workspace_id).path.unlink()
    assert client.get(f"/ideas/{proposal['idea_id']}").status_code == 503
    assert client.get("/decisions").status_code == 503
    assert client.post("/decisions", json=refusal(proposal), headers=headers).status_code == 503


def test_archived_project_keeps_decision_history(decision_context):
    client, headers, *_ = decision_context
    project_id = new_project(decision_context)
    first = publish(decision_context, project_id)
    original = refusal(first)
    saved = client.post("/decisions", json=original, headers=headers)
    next_idea = publish(decision_context, project_id, idea_id=first["idea_id"], source_order=2)
    archive_path = f"/projects/{project_id}/archive"
    archived = client.post(archive_path, headers=headers)
    assert archived.status_code == 200 and archived.json()["archived_at"]
    assert client.post(archive_path, headers=headers).json() == archived.json()
    view = client.get(f"/ideas/{first['idea_id']}").json()
    assert view["project_archived"] is True
    blocked = client.post("/decisions", json=refusal(next_idea), headers=headers)
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "project_archived"
    assert client.post("/decisions", json=original, headers=headers).json() == saved.json()
    assert client.get("/decisions").json() == [saved.json()]
    capture = send(decision_context, source_order=3, delivery_key="new-after-archive")
    assert capture.status_code == 201
    assert client.post(
        "/testing/proposals", headers=headers,
        json=proposal_body(capture.json()["capture_id"], project_id),
    ).status_code == 409


def expire_test_grant(context):
    admin = make_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    url = context[2].url.set(username=admin.username, password=admin.password)
    engine = create_engine(url, hide_parameters=True)
    try:
        with engine.begin() as conn:
            conn.execute(update(Grant).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    finally:
        engine.dispose()


@pytest.mark.parametrize("stage", [ideas, decisions])
def test_grant_rechecked_after_project_lock(decision_context, monkeypatch, stage):
    client, headers, _, _ = decision_context
    project_id = new_project(decision_context)
    proposal = publish(decision_context, project_id) if stage is decisions else None
    capture = send(decision_context, source_order=2, delivery_key="capture-after-first")
    assert capture.status_code == 201
    lock = stage.lock_project

    def lock_and_expire(db, workspace_id, active_project_id):
        project = lock(db, workspace_id, active_project_id)
        expire_test_grant(decision_context)
        return project

    monkeypatch.setattr(stage, "lock_project", lock_and_expire)
    path, body = (
        ("/decisions", refusal(proposal))
        if proposal is not None
        else ("/testing/proposals", proposal_body(capture.json()["capture_id"], project_id))
    )
    result = client.post(path, headers=headers, json=body)
    assert result.status_code == 404
    assert client.get("/decisions").json() == []


def test_invalid_text_fails_validation_before_a_write(decision_context):
    client, headers, *_ = decision_context
    project_id = new_project(decision_context)
    proposal = publish(decision_context, project_id)
    for field in ("reason", "return_condition"):
        response = client.post("/decisions", headers=headers, json=refusal(proposal, **{field: "a\0b"}))
        assert response.status_code == 422
    capture = send(decision_context, source_order=2, delivery_key="capture-for-validation")
    body = proposal_body(capture.json()["capture_id"], project_id)
    for field in ("title", "summary", "next_step"):
        response = client.post("/testing/proposals", headers=headers, json={**body, field: "a\0b"})
        assert response.status_code == 422
    assert client.get("/decisions").json() == []
    assert client.get(f"/ideas/{proposal['idea_id']}").json()["current_version"] == 1


def test_independent_project_constraint_survives_revocation(decision_context):
    client, headers, *_ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    payload = refusal(proposal, reason=None, project_constraint_index=0)
    assert client.post(
        "/decisions", json={**payload, "project_constraint_index": 1}, headers=headers
    ).status_code == 422
    assert client.post(
        "/decisions", json={**payload, "reason": "Two competing reasons"}, headers=headers
    ).status_code == 422
    saved = client.post("/decisions", json=payload, headers=headers)
    assert saved.status_code == 201
    assert saved.json()["reason"] == PROJECT["constraints"][0]
    assert client.post("/decisions", json=payload, headers=headers).json() == saved.json()
    assert revoke(decision_context).status_code == 200
    result = client.get(f"/decisions/{saved.json()['id']}").json()
    assert result["reason"] == PROJECT["constraints"][0] and result["return_condition"] is None
    assert result["evidence_status"] == "unavailable"
    assert client.get("/decisions", params={"q": "synthetic schedules"}).json() == [result]


def test_queued_requests_see_revocation_before_using_a_proposal(decision_context, monkeypatch):
    client, headers, engine, _ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    payload = refusal(proposal)
    ref = stored_reference(decision_context)
    read_waiting = Event()
    write_waiting = Event()

    def wait_on_source(ready):
        def lock(db, workspace_id, source_id):
            ready.set()
            lock_source(db, workspace_id, source_id)
        return lock

    monkeypatch.setattr(ideas, "lock_source", wait_on_source(read_waiting))
    monkeypatch.setattr(decisions, "lock_source", wait_on_source(write_waiting))
    with ThreadPoolExecutor(max_workers=2) as pool:
        with Session(engine) as db, db.begin():
            lock_source(db, ref.scope.workspace_id, ref.scope.source_id)
            reading = pool.submit(client.get, f"/ideas/{proposal['idea_id']}")
            writing = pool.submit(client.post, "/decisions", headers=headers, json=payload)
            assert read_waiting.wait(timeout=5) and write_waiting.wait(timeout=5)
            journal_for(decision_context, ref.scope.workspace_id).record(
                ref.scope.source_id, now=datetime.now(UTC)
            )
        assert reading.result(timeout=5).status_code == 404
        assert writing.result(timeout=5).status_code == 404
    assert client.get("/decisions").json() == []
