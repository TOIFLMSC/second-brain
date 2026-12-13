from uuid import uuid4

import pytest
from test_access import PROJECT
from test_capture import send
from test_decisions import new_project, publish, refusal
from test_revocation import revoke


@pytest.fixture
def draft_case(decision_context):
    client, headers, *_ = decision_context
    project_id = new_project(decision_context)
    proposal = publish(decision_context, project_id, title="Untrusted synthetic source title")
    receipt = client.post("/decisions", headers=headers, json=refusal(proposal))
    assert receipt.status_code == 201, receipt.text
    body = {"decision_id": receipt.json()["id"], "snapshot_id": f"{project_id}:1", "mode": "draft"}
    return client, headers, body, proposal, project_id


def test_identical_copy_and_minimum_payload(draft_case):
    client, headers, body, _, _ = draft_case
    preview = client.post("/handoffs", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    assert preview.headers["cache-control"] == "no-store"
    draft = preview.json()
    response = client.post("/handoffs", headers=headers, json={**body, "expected_hash": draft["hash"]})
    assert response.status_code == 200, response.text
    assert response.json() == draft
    assert draft["markdown"] == "\n\n".join(
        f"## {section['title']}\n\n{section['body']}" for section in draft["sections"]
    )
    assert "Экспорт включает зону IANA." in draft["markdown"]
    assert "Исходная зона не сохраняется." in draft["markdown"]
    assert "Подтверждённый паспорт проекта редакции 1" in draft["markdown"]
    assert "Untrusted synthetic source title" not in draft["markdown"]
    assert "Check the format on synthetic schedules." not in draft["markdown"]
    assert "Evidence for synthetic edition" not in draft["markdown"]
    assert "Compare local reminder time after import." not in draft["markdown"]


def test_stale_copy(draft_case, decision_context):
    client, headers, body, proposal, project_id = draft_case
    preview = client.post("/handoffs", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    copy = {**body, "expected_hash": preview.json()["hash"]}
    assert client.post("/handoffs", headers=headers, json={**body, "expected_hash": "0" * 64}).json() == {
        "detail": {"code": "stale_draft"},
    }
    publish(decision_context, project_id, idea_id=proposal["idea_id"], source_order=2)
    response = client.post("/handoffs", headers=headers, json=copy)
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": {"code": "stale_proposal"}}


def test_removed_source(draft_case, decision_context):
    client, headers, body, _, _ = draft_case
    preview = client.post("/handoffs", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    response = revoke(decision_context)
    assert response.status_code == 200, response.text
    for payload in [body, {**body, "expected_hash": preview.json()["hash"]}]:
        response = client.post("/handoffs", headers=headers, json=payload)
        assert response.status_code == 404
        assert response.json() == {"detail": "Draft unavailable"}


def test_identical_source_observation_preserves_current_draft(draft_case, decision_context):
    client, headers, body, _, _ = draft_case
    preview = client.post("/handoffs", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    repeated = send(decision_context, source_order=2, delivery_key="reobserved", note="Evidence for synthetic edition 1.")
    assert repeated.status_code == 201 and repeated.json()["status"] == "unchanged", repeated.text
    copy = client.post("/handoffs", headers=headers, json={**body, "expected_hash": preview.json()["hash"]})
    assert copy.status_code == 200, copy.text
    assert copy.json() == preview.json()


def test_changed_passport(draft_case):
    client, headers, body, _, project_id = draft_case
    preview = client.post("/handoffs", headers=headers, json=body)
    assert preview.status_code == 200, preview.text
    copy = {**body, "expected_hash": preview.json()["hash"]}
    updated = client.put(f"/projects/{project_id}", headers=headers, json={**PROJECT, "question": "Changed question"})
    assert updated.status_code == 200, updated.text
    response = client.post("/handoffs", headers=headers, json=copy)
    assert response.json() == {"detail": {"code": "passport_unconfirmed"}}
    confirmed = client.post(f"/projects/{project_id}/confirm", headers=headers)
    assert confirmed.status_code == 201, confirmed.text
    response = client.post("/handoffs", headers=headers, json=copy)
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "stale_passport"}}


def test_draft_requires_owner_and_current_project(draft_case):
    client, headers, body, _, _ = draft_case
    assert client.post("/handoffs", json=body).status_code == 403
    assert client.post("/handoffs", headers=headers, json={**body, "decision_id": str(uuid4())}).status_code == 404
    response = client.post("/handoffs", headers=headers, json={**body, "snapshot_id": f"{uuid4()}:1"})
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": "stale_passport"}}
    assert client.post("/handoffs", headers=headers, json={**body, "mode": "execute"}).status_code == 422
