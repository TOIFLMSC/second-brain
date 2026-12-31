from dataclasses import replace

from fastapi.testclient import TestClient
from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.auth import digest
from second_brain.research_library import dot_revision
from second_brain.telegram.topic_watch import watch_target
from second_brain.telegram.topic_watch_models import ManualFinding


def test_dot_revision_changes_when_card_returns_to_review():
    group = {"id": "family", "version": 3, "state": "deferred", "events": [
        {"anchor": 12, "edition": 0, "revision": 1, "current_revision": 1,
         "repeat": False, "result": {"title": "Example"}},
    ]}
    assert dot_revision(group, 1) != dot_revision({**group, "state": "open", "return_reason": "New data"}, 1)
    assert dot_revision(group, 1) != dot_revision({**group, "state": "superseded"}, 1)


def test_dot_review_is_revision_bound_and_does_not_decide(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12)))
    commit(factory, settings, target, cursor(factory, target), page())
    result = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Measure lookup",
              "benefit": "Reduce cost", "check": "Check latency", "uncertainty": "", "citations": []}
    with factory.begin() as db:
        db.add(ManualFinding(workspace_id=target.workspace_id, source_id=source, anchor_id=12,
                             body={"message_ids": [12], "conclusion": "Cold lookup", "results": [result]}))
    auth = {"Authorization": "Bearer synthetic-dot-credential"}
    assert client.get("/dot/reviews", headers=auth).status_code == 401
    client.app.state.settings = replace(settings, dot_token_digest=digest("synthetic-dot-credential"))
    dot = TestClient(client.app, base_url=str(client.base_url))
    assert dot.get("/dot/reviews").status_code == 401
    assert dot.get("/session", headers=auth).status_code == 401
    assert dot.get("/research", headers=auth).status_code == 401
    listing = dot.get("/dot/reviews", headers=auth).json()
    assert listing["total"] == 1
    row = listing["items"][0]
    path = f"/dot/reviews/{row['id']}"
    params = {"source": str(source), "revision": row["revision"]}
    detail = dot.get(path, headers=auth, params=params)
    assert detail.status_code == 200 and detail.json()["result"]["title"] == "Measure lookup"
    body = {**params, "recommendation": "decline", "explanation": "The experiment does not establish benefit.",
            "next_step": "Measure existing latency", "expected_effect": "Establish the time saved",
            "evidence": ["Synthetic lookup"], "needs_codex": True}
    first = dot.post(path, headers=auth, json=body)
    assert first.status_code == 200 and first.json()["reviewer"] == "dot"
    assert client.post(path, headers=auth, json={**body, "evidence": ["bad\x00value"]}).status_code == 422
    assert client.post(path, headers=auth, json=body).json() == first.json()
    assert client.post(path, headers=auth, json={**body, "recommendation": "review"}).status_code == 409
    assert client.get("/dot/reviews", headers=auth).json()["total"] == 0
    detail = client.get(path, headers=auth, params=params).json()
    assert detail["dot_review"]["recommendation"] == "decline"
    group = client.get(f"/research?id={row['id']}").json()["detail"]
    assert group["state"] == "open" and group["decisions"] == []
    assert group["dot_review"] == first.json()
    decision = {"source": str(source), "version": group["version"], "anchor": 12,
                "edition": group["events"][-1]["edition"], "state": "accepted"}
    assert dot.post(f"/research/{row['id']}/decision", headers=auth, json=decision).status_code == 401
    response = client.post(f"/research/{row['id']}/decision", headers=headers, json=decision)
    assert response.status_code == 200
    assert client.post(path, headers=auth, json=body).status_code == 409
    assert "dot_review" not in client.get(f"/research?id={row['id']}").json()["detail"]
    client.post(f"/sources/{source}/revoke", headers=headers).raise_for_status()
    assert dot.get("/dot/reviews", headers=auth, params={"pending": False}).json()["total"] == 0
    assert dot.get(path, headers=auth, params=params).status_code == 404
