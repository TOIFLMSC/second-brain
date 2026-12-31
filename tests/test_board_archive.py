import json
from datetime import date
from uuid import uuid4

from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.research_library import card_key, library, owner_view, snapshot_path
from second_brain.revoke import checked_journal
from second_brain.telegram.topic_watch import watch_target
from second_brain.telegram.topic_watch_models import (
    ManualFinding,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicRecheck,
)


def test_snapshot_hides_prior_cards_without_decisions_or_cursor_changes(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Map", "question": "Delay?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    scope = {"source_id": source, "workspace_id": target.workspace_id, "anchor_id": 11}
    result = {"project_id": pid, "project_revision": 1, "project": "Map", "title": "Check delay",
              "benefit": "Avoid repeat", "check": "Measure", "uncertainty": "", "citations": []}
    body = {"message_ids": [11], "conclusion": "Lookup", "results": [result]}
    with factory.begin() as db:
        db.add(ManualFinding(**scope, body=body))
    original = client.get("/research").json()["detail"]
    key = card_key(original, original["events"][0])
    wid = target.workspace_id
    path = snapshot_path(settings.revocations, wid)
    path.write_text(json.dumps({"version": 1, "workspace": str(wid), "events": [key]}))
    board = client.get("/research?kanban=true").json()
    assert board["items"] == [] and not board["counts"] and not board["prospective_counts"] and board["incoming"] == 1
    assert client.get("/research?q=delay").json()["total"] == 0
    assert client.get(f"/research?id={original['id']}").status_code == 404
    assert client.get(f"/research/{original['id']}/media?source={source}").status_code == 404
    action = {"version": 0, "state": "accepted", "source": str(source), "anchor": 11, "edition": 0}
    assert client.post(f"/research/{original['id']}/decision", headers=headers, json=action).status_code == 404
    with factory.begin() as db:
        _, snap = checked_journal(db, settings.revocations, wid)
        groups = library(db, target, snap, {(pid, 1)})
        assert len(groups) == 1 and not groups[0]["decisions"]
        assert owner_view(groups)[0]["id"] == original["id"]
        db.add(TopicFinding(**scope, body=body))
    fresh = client.get("/research").json()["detail"]
    assert fresh["id"] == original["id"]
    assert [e["edition"] for e in fresh["events"]] == [1]
    path.unlink()
    assert len(client.get("/research").json()["detail"]["events"]) == 2



def test_recheck_of_older_anchor_after_archive(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(20), notice(12), notice(11)))
    scope = {"source_id": source, "workspace_id": target.workspace_id}
    result = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Measure lookup",
              "benefit": "Reduce cost", "check": "Check latency", "uncertainty": "", "citations": []}
    with factory.begin() as db:
        db.add(ManualFinding(**scope, anchor_id=20, body={"message_ids": [20], "conclusion": "Use cache",
                                                        "results": [result]}))
    first = client.get("/research").json()["detail"]
    action = {"version": 0, "state": "accepted", "source": str(source), "anchor": 20, "edition": 0}
    client.post(f"/research/{first['id']}/decision", headers=headers, json=action).raise_for_status()
    with factory.begin() as db:
        db.add(TopicFinding(**scope, anchor_id=11, body={"message_ids": [11], "conclusion": "Use cache",
                                                       "results": [result]}))
    old = client.get("/research").json()["detail"]
    assert len(old["events"]) == 2
    path = snapshot_path(settings.revocations, target.workspace_id)
    path.write_text(json.dumps({"version": 1, "workspace": str(target.workspace_id),
                                "events": [card_key(old, e) for e in old["events"]]}))
    assert not client.get("/research").json()["items"]
    with factory.begin() as db:
        db.add(TopicRecheck(**scope, anchor_id=11, edition=1, body={
            "message_ids": [11], "conclusion": "New", "results": [{**result, "title": "Check eviction"}],
        }))
    fresh = client.get("/research").json()["detail"]
    assert fresh and fresh["title"] == "Check eviction"
    assert fresh["version"] == 1 and not fresh["decisions"] and fresh["state"] == "open"
    assert [(e["anchor"], e["edition"]) for e in fresh["events"]] == [(11, 1)]
    action.update(anchor=11, edition=1, version=1)
    client.post(f"/research/{fresh['id']}/decision", headers=headers, json=action).raise_for_status()
    assert client.get("/research").json()["detail"]["state"] == "accepted"


def test_explicit_repeat_has_own_identity_when_manual_and_queue_are_archived(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Map", "question": "Delay?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    wid = target.workspace_id
    scope = {"source_id": source, "workspace_id": wid, "anchor_id": 11}
    result = {"project_id": pid, "project_revision": 1, "project": "Map", "title": "Measure delay",
              "benefit": "Save time", "check": "Compare", "uncertainty": "", "citations": []}
    body = {"message_ids": [11], "conclusion": "Check", "results": [result]}
    with factory.begin() as db:
        db.add(ManualFinding(**scope, body=body))
        db.add(TopicFinding(**scope, body=body))
    prior = client.get("/research").json()["detail"]
    snapshot_path(settings.revocations, wid).write_text(json.dumps({
        "workspace": str(wid), "version": 1, "events": [card_key(prior, e) for e in prior["events"]],
    }))
    with factory.begin() as db:
        _, snap = checked_journal(db, settings.revocations, wid)
        tid = uuid4()
        db.add(ResearchTurn(**scope, thread_id=tid, generation=target.generation, edition=-1,
                            attempt=1, project_id=None, budget_day=date.today()))
        db.flush()
        db.add(ResearchStep(thread_id=tid, slot="benchmark-complete", fingerprint="x"*64,
                            body={**body, "epoch": snap.epoch, "saved": True, "benchmark_revision": 2,
                                  "results": [{**result, "title": "Run again"}]}))
    detail = client.get("/research").json()["detail"]
    assert detail["title"] == "Run again" and detail["id"] != prior["id"]
    assert detail["events"][0]["edition"] == 2
    assert client.get(f"/research?id={prior['id']}").status_code == 404


def test_sibling_ideas_move_independently_and_preserve_review_count(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Map", "question": "Delay?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    scope = {"source_id": source, "workspace_id": target.workspace_id, "anchor_id": 11}
    result = {"project_id": pid, "project_revision": 1, "project": "Map", "title": "Check delay",
              "benefit": "Avoid repeat", "check": "Measure", "uncertainty": "", "citations": []}
    def idea(title, level):
        return {"idea_id": title, "project_id": pid, "result": {**result, "title": title},
                "info": {"verdict": "applicable", "prospective": level == "investigate",
                         "relevance": {"title": title, "level": level, "reason": "Check", "trigger": "When"}}}
    body = {"message_ids": [11], "conclusion": "Lookup", "results": [result],
            "ideas": [idea("Compare", "review"), idea("Measure", "investigate"), idea("Wait", "memory")]}
    with factory.begin() as db:
        db.add(ManualFinding(**scope, body=body))

    def board():
        return client.get("/research?kanban=true").json()

    cards = {item["lane"]: item["id"] for item in board()["items"]}
    assert len(set(cards.values())) == 2 and board()["counts"] == {pid: 1}
    assert board()["prospective_counts"] == {pid: 1}
    filtered = client.get("/research?kanban=true&state=open").json()
    assert len(filtered["items"]) == 1 and filtered["prospective_counts"] == {pid: 1}
    data = {"source": str(source), "anchor": 11, "edition": 0, "version": 0, "state": "prospective", "reason": "", "return_condition": ""}
    assert client.post(f"/research/{cards['open']}/decision", headers=headers, json=data).status_code == 409
    url = f"/research/{cards['prospective']}/decision"
    client.post(url, headers=headers, json=dict(data, state="open")).raise_for_status()
    assert board()["counts"] == {pid: 2} and board()["prospective_counts"] == {}
    client.post(url, headers=headers, json=dict(data, version=1)).raise_for_status()
    assert board()["counts"] == {pid: 1} and board()["prospective_counts"] == {pid: 1}
    assert cards == {item["lane"]: item["id"] for item in board()["items"]}

    # Empty comments remain valid for both choices, including retries and undo.
    action = {k: v for k, v in data.items() if k not in ("reason", "return_condition")}
    action.update(version=2, state="declined")
    for _ in range(2):
        assert client.post(url, headers=headers, json=action).json() == {"version": 3}
    detail = client.get("/research", params={"id": cards["prospective"]}).json()["detail"]
    assert detail["state"] == "declined" and detail["decisions"][-1]["reason"] == ""
    assert board()["prospective_counts"] == {}
    client.post(url, headers=headers, json=dict(action, version=3, state="prospective")).raise_for_status()
    client.post(url, headers=headers, json=dict(action, version=4, state="deferred", reason="   ")).raise_for_status()
    detail = client.get("/research", params={"id": cards["prospective"]}).json()["detail"]
    assert detail["state"] == "deferred" and detail["decisions"][-1]["reason"] == ""
    assert detail["decisions"][-1]["return_condition"] == ""
    client.post(url, headers=headers, json=dict(action, version=5, state="prospective")).raise_for_status()
    assert board()["prospective_counts"] == {pid: 1}
