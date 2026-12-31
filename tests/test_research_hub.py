import asyncio
import json
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain import codex_turns
from second_brain.codex_context import Workspace
from second_brain.codex_projects import CodexDiscovery
from second_brain.codex_turns import Result
from second_brain.project_materials import Observation
from second_brain.research_library import identity
from second_brain.telegram import local_research as model
from second_brain.telegram import topic_photos
from second_brain.telegram.topic_analysis import process_once
from second_brain.telegram.topic_watch import watch_state, watch_target
from second_brain.telegram.topic_watch_models import (
    ManualFinding,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicRecheck,
)


@pytest.mark.parametrize("scenario", ["empty", "continued", "other", "active", "unowned", "error", "steer",
                                      "pinned", "renamed"])
def test_archive_one_completed_turn_only(tmp_path, monkeypatch, scenario):
    tid = str(uuid4())
    turn = {"id": "one", "status": "completed", "items": [{"type": "userMessage"}]}
    thread = {"id": tid, "turns": [turn], "projectId": "bound", "cwd": str(tmp_path),
              "originator": "second-brain", "ephemeral": False, "status": {"type": "idle"}}
    if scenario == "continued":
        thread["turns"].append(turn)
    if scenario == "other":
        thread["projectId"] = "changed"
    if scenario == "active":
        thread["status"]["type"] = "active"
    if scenario == "pinned":
        thread["isPinned"] = True
    if scenario == "renamed":
        thread["name"] = "Keep this result"
    if scenario == "unowned":
        thread.pop("originator")
    if scenario == "steer":
        turn["items"].append({"type": "userMessage"})
    archived = []

    async def rpc(method, params, number):
        if method == "account/read":
            return {"account": {"type": "chatgpt"}}
        if method == "thread/read":
            assert params == {"threadId": tid, "includeTurns": True}
            if scenario == "error":
                raise TimeoutError
            return {"thread": thread}
        assert method == "thread/archive"
        archived.append(params["threadId"])
        return {}

    @asynccontextmanager
    async def connect(config):
        yield rpc

    monkeypatch.setattr(codex_turns, "codex_session", connect)
    status = asyncio.run(codex_turns.archive_inapplicable(None, Result(tid, "", "one"), "bound", tmp_path))
    assert archived == ([tid] if scenario == "empty" else [])
    assert status == {"empty": "archived", "error": "unknown"}.get(scenario, "retained")


def test_filter_unsafe_search_hints_without_losing_an_eligible_project(monkeypatch):
    session = model.CodexResearch(lambda *_: nullcontext(), nullcontext)
    response = model.Routing(candidates=[model.Hypothesis(
        project=4, kind="direct", hypothesis="Check local skills", repeat=None,
        terms=["compatibility", "workflow", "registry", "SKILL.md", "https://example.org/plugins"],
    )])
    monkeypatch.setattr(model, "codex_generate", lambda *args: (response, Result(str(uuid4()), "")))
    result = model.route(None, session, {}, [{"project": 4, "decisions": []}])
    assert result[0].terms == ["compatibility", "workflow", "registry", "SKILL"]


def test_moved_workspace_invalidates_selection_but_keeps_unaffected_threads():
    key = str(uuid4())
    session = model.CodexResearch(lambda *_: nullcontext(), nullcontext)
    session.binding = "new portfolio"
    session.bindings = {key: "same location"}
    session.cached = {"route-0": {"binding": "old portfolio"}, f"deep-{key}": {"binding": "same location"}}
    assert session.restored("route-0") is None
    assert session.restored(f"deep-{key}")
    session.bindings[key] = "moved root"
    assert session.restored(f"deep-{key}") is None


def test_distinct_decisions_and_bounded_passports():
    sample = {"title": "Enable cold startup caching", "benefit": "Reduce search latency", "check": "Verify at 2 ms"}
    assert identity(sample) != identity({**sample, "title": "Do not enable cold startup caching"})
    assert identity(sample) != identity({**sample, "check": "Verify at 5 ms"})
    assert identity(sample) == identity({**sample, "benefit": "Reduce search latency Основания — tests.py"})
    rows = [{"project": i, "constraints": ["word " * 1000] * 4} for i in range(20)]
    pages = list(model.routing_pages(rows, 20, {}))
    assert len(pages) > 1 and [row for batch in pages for row in batch] == rows


def test_manual_findings_leave_the_review_and_future_slot_untouched(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    scope = {"source_id": source, "workspace_id": target.workspace_id}
    result = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Measure lookup",
              "benefit": "Reduce cost", "check": "Check latency", "uncertainty": "", "citations": []}
    body = {"message_ids": [12], "conclusion": "Cold lookup", "results": [result]}
    with factory.begin() as db:
        db.add(TopicFinding(**scope, anchor_id=11, body={"message_ids": [11], "conclusion": "Earlier", "results": []}))
        watch_state(db, target).analyzed_through = 11
        db.add(ManualFinding(**scope, anchor_id=12, body=body))
    board = client.get("/research?kanban=true").json()
    assert board["incoming"] == 0 and board["counts"] == {pid: 1}
    assert board["items"][0]["anchor"] == 12 and board["detail"] is None
    assert client.get("/research?kanban=true&state=accepted").json()["counts"] == {pid: 1}
    detail = client.get("/research").json()["detail"]
    assert client.get("/research", params={"q": "№12"}).json()["detail"]["id"] == detail["id"]
    assert client.get("/research", params={"q": "№1"}).json()["total"] == 0
    from second_brain.research_library import trial_binding
    from second_brain.revoke import checked_journal
    url = f"/research?id={detail['id']}"
    card = client.get(url).json()["detail"]
    assert "chat" not in detail
    assert card["chat"]["name"] and card["chat"]["topic"] == target.scope.topic_id
    assert set(card["chat"]) == {"name", "topic"}
    trial = {"kind": "concept", "rows": [], "scenario": "Example", "requirement": "Show time", "basis": "brief.md"}
    with factory.begin() as db:
        _, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
        signature = trial_binding(card, card["events"][0], snapshot.epoch)
        for attempt, key in enumerate((signature, "a" * 64)):
            tid = uuid4()
            db.add(ResearchTurn(**scope, anchor_id=12, thread_id=tid, generation=target.generation, project_id=UUID(pid),
                                edition=-1, attempt=attempt, budget_day=datetime.now(UTC).date()))
            db.flush()
            db.add(ResearchStep(thread_id=tid, fingerprint=key, slot="trial:" + card["id"],
                                body={"trial": trial if not attempt else {"scenario": "Stale"}}))
    updated = client.get(url).json()["detail"]
    assert updated["events"][0]["supplement"] == trial
    assert updated["events"][0]["result"] == result and updated["version"] == 0
    assert "supplement" not in client.get("/research").json()["detail"]["events"][0]
    action = {"version": 0, "state": "accepted", "source": str(source), "anchor": 12, "edition": 0}
    client.post(f"/research/{detail['id']}/decision", headers=headers, json=action).raise_for_status()
    assert client.get(f"/telegram-topic-watch/{source}").json()["current"]["anchor_id"] == 11
    with factory.begin() as db:
        assert watch_state(db, target).analyzed_through == 11
        assert db.get(TopicFinding, (target.workspace_id, source, 12)) is None
        db.add(TopicFinding(**scope, anchor_id=12, body=body))
    after = client.get("/research").json()["detail"]
    assert after["state"] == "accepted" and after["id"] == detail["id"]
    assert [event["edition"] for event in after["events"]] == [0, 1]
    assert all("supplement" not in e for e in client.get(url).json()["detail"]["events"])
    client.post(f"/sources/{source}/revoke", headers=headers).raise_for_status()
    assert client.get("/research").json()["total"] == 0
    revoked = client.get("/research?kanban=true").json()
    assert not any(revoked[k] for k in ("counts", "pending", "processing", "checks", "items"))


def test_board_projects_and_current_lease(watch_context):  # noqa: F811
    from second_brain.revoke import checked_journal
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(13, reply=11), notice(12, forwarded=True),
                                                   notice(11, forwarded=True)))
    commit(factory, settings, target, cursor(factory, target), page())

    def read():
        return client.get("/research?kanban=true").json()

    data = read()
    assert data["projects"] == {pid: "Search"} and data["counts"] == {}
    assert [p["count"] for p in data["pending"]] == [2, 1]
    assert data["incoming"] == 2
    now = datetime.now(UTC)
    lease = now + timedelta(minutes=2)
    with factory.begin() as db:
        row = watch_state(db, target)
        row.analysis_state, row.retry_after = "processing", lease
    assert read()["processing"][0]["anchor"] == 11
    with factory.begin() as db:
        _, snap = checked_journal(db, settings.revocations, target.workspace_id)
        watch_state(db, target).research_progress = {
            "lease": lease.isoformat(), "epoch": snap.epoch, "attempt": 0, "anchor": 11, "edition": 0,
            "projects": [{"id": pid, "revision": 1, "title": "Check load", "kind": "direct", "cached": False}],
        }
    assert read()["checks"][0]["project_id"] == pid and not read()["processing"]
    with factory.begin() as db:
        watch_state(db, target).retry_after = lease + timedelta(seconds=1)
    assert not read()["checks"]
    with factory.begin() as db:
        watch_state(db, target).retry_after = now - timedelta(seconds=1)
    assert read()["incoming"] == 2 and not read()["processing"]
    with factory() as db:
        assert watch_state(db, target).analyzed_through == 0


def test_prior_queue_repeat_keeps_manual_identity(watch_context):  # noqa: F811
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
        db.add(TopicFinding(**scope, anchor_id=12, body={"message_ids": [12], "conclusion": "Repeat",
            "results": [], "investigations": {pid: {**result, "repeat": first["id"]}}}))
    group = client.get("/research", params={"id": first["id"]}).json()["detail"]
    assert group["state"] == "accepted" and [e["anchor"] for e in group["events"]] == [11, 12, 20]


def test_recheck_supersedes_pending_decision(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(11)))
    base = {"message_ids": [11], "conclusion": "Check cold lookup."}
    project = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Measure lookup"}
    with factory.begin() as db:
        db.add(TopicFinding(workspace_id=target.workspace_id, source_id=source, anchor_id=11,
                            body={**base, "results": [{**project, "benefit": "Reduce cost", "check": "Check latency"}]}))
    prior = client.get("/research").json()["detail"]
    with factory.begin() as db:
        db.add(TopicRecheck(workspace_id=target.workspace_id, source_id=source, anchor_id=11, edition=1, body={
            **base, "results": [], "investigations": {pid: {**project, "verdict": "inapplicable", "kind": "unexpected"}},
        }))
    assert client.get("/research?kind=direct").json()["total"] == 0
    updated = client.get("/research?kind=unexpected").json()["detail"]
    assert updated["id"] == prior["id"] and updated["state"] == "inapplicable" and len(updated["events"]) == 2
    from second_brain.research_library import recall, scenario_focus
    remembered = recall([updated])[UUID(pid)]
    assert scenario_focus(remembered, 11, "")[0]["check"] == "Check latency"
    path = f"/research/{prior['id']}/decision"
    action = {"state": "accepted", "source": str(source), "anchor": 11, "version": 0}
    for edition in (0, 1):
        assert client.post(path, headers=headers, json={**action, "edition": edition}).status_code == 409
    with factory.begin() as db:
        db.add(TopicRecheck(workspace_id=target.workspace_id, source_id=source, anchor_id=11, edition=2,
                            body={**base, "results": [], "investigations": {}}))
    omitted = client.get("/research").json()["detail"]
    assert omitted["state"] == "superseded"
    assert scenario_focus(recall([omitted])[UUID(pid)], 11, "")[0]["check"] == "Check latency"


def test_all_projects_multiple_surprises_budget_resume_and_owner_memory(
    watch_context, monkeypatch, tmp_path,  # noqa: F811
):
    client, headers, factory, source, settings = watch_context
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "client", tmp_path, {}))
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(source))
    monkeypatch.setenv("SECOND_BRAIN_TOPIC_OCR_SOURCE", str(source))
    photos = []

    def fetch(request):
        photos.append(request.message_ids)
        return {11: "fixture"} if len(photos) == 1 else None

    def recognize(hosted, images):
        with hosted.permit():
            return {11: "Cold lookup under load."}

    monkeypatch.setattr(topic_photos, "fetch_photos", fetch)
    monkeypatch.setattr(topic_photos, "recognize", recognize)
    keys = []
    for i in range(19):
        item = client.post("/projects", headers=headers, json={"name": f"Search {i}", "question": "Speed?"}).json()
        key = UUID(item["id"])
        client.post(f"/projects/{key}/confirm", headers=headers).raise_for_status()
        keys.append(key)
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12).model_copy(update={"photo_id": 0}), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    prefs = client.get("/research/settings").json()
    assert prefs["settings"]["selection"] == "astra-medium" and prefs["settings"]["batch_size"] == 10
    prefs["settings"]["second_opinion"] = True
    assert client.post("/research/settings", json=prefs).status_code == 403
    client.post("/research/settings", headers=headers, json=prefs).raise_for_status()
    prefs["settings"]["batch_size"] = 3
    assert client.post("/research/settings", headers=headers, json=prefs).status_code == 409
    assert client.get("/research").json()["total"] == 0
    routes, deep, opinions, archived = [], [], [], []
    again = False

    async def portfolio(*args):
        return {k: Workspace(str(k), tmp_path, frozenset(), ()) for k in keys}

    async def collect(config, links, queries, chats):
        return [Observation(k, "test", "test_lookup.py", "Test 'Lookup' latency after restart.") for k in queries]

    async def archive(config, result, project_id, root):
        archived.append(result.thread_id)
        return "archived"

    async def turn(config, **kwargs):
        tid = str(uuid4())
        kwargs["on_start"](tid)
        with kwargs["permit"]():
            pass
        data = json.loads(kwargs["prompt"].split("\n\n", 1)[1])
        if kwargs["schema"]["title"] == "Routing":
            assert kwargs["model"] == "gpt-6.3-astra" and kwargs["effort"] == "medium"
            rows = data["catalog"]
            routes.append(len(rows))
            choices = []
            for r in rows:
                n = r["project"]
                if again and r["decisions"]:
                    assert r["decisions"][0]["work"]["subject"] == "Search"
                if again and n == 18:
                    assert r["decisions"][0]["state"] == "inapplicable"
                if again and (not r["decisions"] or r["decisions"][0]["state"] != "deferred"):
                    continue
                if again:
                    assert r["decisions"][0]["reason"] == "Wait for test data"
                choices.append({"project": n, "priority": "strong" if n == 12 else "plausible",
                                "kind": "unexpected" if n in (2, 4, 19) else "direct",
                                "terms": ["speed", "test", "lookup"], "hypothesis": "Latency under load",
                                "repeat": 1 if again else None})
            return Result(tid, json.dumps({"candidates": choices}))
        n = data["catalog"][0]["project"]
        if kwargs["schema"]["title"] == "Opinion":
            assert kwargs["model"] == "gpt-6.3-astra" and kwargs["effort"] == "high" and not kwargs["title"]
            opinions.append(n)
            return Result(tid, json.dumps({"agrees": n not in (4, 19), "comment": "Check the evidence."}))
        assert kwargs["model"] == "gpt-6.2-sol" and kwargs["effort"] == "high" and kwargs["title"]
        if n in (1, 2):
            progress = client.get("/research?kanban=true").json()
            assert len(progress["checks"]) == 19 and not progress["processing"]
            assert any(card["progress"] == "checking" for card in progress["checks"])
        deep.append(n)
        app = {"kind": "implementation", "project": n, "primary": 1, "references": [], "excerpt": 1, "title": "Measure latency",
               "practice": "Lookup tests exist.", "change": "Add cold lookup.", "effect": "Spot stalls.",
               "test": "Lookup immediately after restart.", "caveat": "Inputs may vary."}
        return Result(tid, json.dumps({"work": {"stage": "unknown", "subject": "Search",
            "references": [], "relation": "different", "difference": "Cold lookup"},
            "trial": {"kind": "screen", "scenario": "Lookup", "ref": 1,
                      "evidence": "Test 'Lookup' latency after restart.",
                      "rows": [{"before": "Lookup", "after": "Cold lookup", "hint": None}]}, "conclusion": "Compare latency.", "applications": [app] if n <= 17 else [],
                                       "verdict": "applicable" if n <= 17 else "inapplicable"}), "original")

    monkeypatch.setattr(model, "run_turn", turn)
    monkeypatch.setattr(model, "portfolio", portfolio)
    monkeypatch.setattr(model, "investigate", collect)
    monkeypatch.setattr(model, "archive_inapplicable", archive)
    assert not process_once(factory, settings, source, object(), codex_limit=3)
    assert routes == [10, 9] and deep == [12]
    with factory() as db:
        assert watch_state(db, target).analysis_state == "limit"
        assert watch_state(db, target).analyzed_through == 0
    assert not process_once(factory, settings, source, object(), codex_limit=22)
    assert len(archived) == 1
    assert process_once(factory, settings, source, object(), codex_limit=40)
    assert photos == [[11]]
    assert routes == [10, 9] and deep == [12, *range(1, 12), *range(13, 20)]
    assert opinions == [2, 4, 19] and len(archived) == 1
    with factory() as db:
        assert len(db.get(TopicFinding, (target.workspace_id, source, 11)).body["results"]) == 17
    report = client.get("/research?kind=unexpected&state=open&q=latency")
    assert report.headers["cache-control"] == "no-store"
    assert report.json()["total"] == 1
    assert client.get("/research?state=inapplicable").json()["detail"]["events"][0]["archive"] == "archived"
    assert client.get("/research?state=uncertain").json()["total"] == 2
    disputed = client.get("/research?kanban=true&state=uncertain").json()["items"]
    assert sorted(item["lane"] for item in disputed) == ["open", "uncertain"]
    candidate = next(item for item in disputed if item["lane"] == "open")
    restore = f"/research/{candidate['id']}/decision"
    for version, state in enumerate(("accepted", "uncertain")):
        client.post(restore, headers=headers, json={"source": str(source), "anchor": 11, "edition": 0,
                                                   "version": version, "state": state}).raise_for_status()
    detail = report.json()["detail"]
    assert "source_entries" not in detail["events"][0]
    full = client.get("/research", params={"id": detail["id"]}).json()["detail"]["events"][0]
    assert full["brief"]["trial"]["rows"][0]["after"] == "Cold lookup"
    assert full["source_entries"][0]["message_id"] == 11
    assert full["priority"] == "plausible"
    work = detail["events"][0]["work"]
    assert work["subject"] == "Search" and work["observed_at"] and work["stage"] == "unknown"
    path = f"/research/{detail['id']}/decision"
    action = {"version": 0, "source": str(source), "anchor": 11, "edition": 0, "state": "deferred"}
    action.update(reason="Wait for test data", return_condition="After trial")
    for _ in range(2):
        assert client.post(path, headers=headers, json=action).json() == {"version": 1}
    assert client.post(path, headers=headers, json={**action, "state": "accepted"}).status_code == 409
    assert not process_once(factory, settings, source, object(), codex_limit=40)
    with factory() as db:
        assert watch_state(db, target).analyzed_through == 11
        assert db.get(TopicFinding, (target.workspace_id, source, 11)).reviewed_at is None
    client.post(f"/telegram-topic-watch/{source}/11/review", headers=headers, json={"feedback": "OK"}).raise_for_status()
    again = True
    assert process_once(factory, settings, source, object(), codex_limit=40)
    assert len(deep) == 19
    merged = client.get("/research?state=deferred").json()["detail"]
    assert len(merged["events"]) == 2 and merged["events"][1]["repeat"] and len(merged["decisions"]) == 1
    assert merged["events"][0]["thread"] and not merged["events"][1]["thread"]
    assert merged["events"][1]["citations"][0]["message_id"] == 12
    pid = merged["project_id"]
    client.put(f"/projects/{pid}", headers=headers, json={"name": "New search", "question": "Speed?"}).raise_for_status()
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    updated = client.get(f"/research?id={detail['id']}").json()["detail"]
    assert updated["state"] == "deferred" and updated["events"][0]["current_revision"] == 2
    client.post(f"/sources/{source}/revoke", headers=headers).raise_for_status()
    assert client.get(f"/research?id={detail['id']}").status_code == 404
    assert client.post(path, headers=headers, json=action).status_code == 404
