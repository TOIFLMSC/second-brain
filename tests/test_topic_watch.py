import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from telethon import functions, types

from second_brain.db import Owner
from second_brain.sources import insert_source
from second_brain.telegram.catalog import (
    CatalogError,
    PrivateHistory,
    PrivateHistoryMessage,
    PrivateHistoryPage,
    PrivateHistoryRequest,
    TelegramCatalog,
)
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Peer, PeerKind, Role
from second_brain.telegram.topic_analysis import TopicReviewProvider, process_once
from second_brain.telegram.topic_watch import (
    commit_page,
    scan_state,
    watch_state,
    watch_target,
)
from second_brain.telegram.topic_watch_models import TopicFinding, TopicMessage

PEER = 456
READER = 789
STAMP = datetime(2026, 12, 13, 12, tzinfo=UTC)
EVIDENCE = "parallel indexing improves lookup"


@pytest.fixture
def watch_context(capture_context, monkeypatch):
    client, headers, engine, _ = capture_context
    with Session(engine) as db, db.begin():
        workspace = db.scalar(select(Owner.workspace_id))
        assert workspace is not None
        forum = ResolvedSource(Peer(PEER, "", PeerKind.SUPERGROUP, public=False, forum=True),
                               "Fixture forum", (Role.COLLECTION,))
        source_id = insert_source(db, workspace, forum, Role.COLLECTION, 1, [])
    monkeypatch.setenv("SECOND_BRAIN_TELEGRAM_WATCH_SOURCE", str(source_id))
    monkeypatch.setenv("SECOND_BRAIN_TOPIC_HOSTED_SOURCE", str(source_id))
    return client, headers, sessionmaker(engine), source_id, client.app.state.settings


def notice(key, *, forwarded=False, reply=None, body=EVIDENCE):
    return PrivateHistoryMessage(
        id=key, occurred_at=STAMP + timedelta(seconds=key % 100),
        origin=f"https://t.me/c/{PEER}/1/{key}", body=body,
        forwarded=forwarded, reply_to=reply,
        reply_origin=f"https://t.me/c/{PEER}/1/{reply}" if reply else None,
    )


def page(*items, newest=None, oldest=None):
    return PrivateHistoryPage(
        history=PrivateHistory(items=list(items)),
        newest=newest if newest is not None else max((item.id for item in items), default=None),
        oldest=oldest if oldest is not None else min((item.id for item in items), default=None),
    )


def commit(factory, settings, target, previous, response, *, reader_id=READER):
    with factory() as db:
        return commit_page(db, settings, target, reader_id, previous, response)


def cursor(factory, target):
    with factory() as db:
        state = watch_state(db, target)
        assert state is not None
        return scan_state(state)


def test_forbidden_history_page_preserves_archive_boundary(watch_context, monkeypatch):
    _, _, factory, source_id, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, source_id)
    assert commit(factory, settings, target, None, page(notice(141), newest=142, oldest=140))
    before = cursor(factory, target)
    denied = PEER

    async def rpc(request):
        assert isinstance(request, functions.messages.SearchRequest)
        assert (request.min_id, request.offset_id) == (before.through, before.before)
        row = types.Message(139, types.PeerChannel(PEER), STAMP, EVIDENCE)
        return types.messages.Messages([row], [], [types.ChannelForbidden(denied, 77, "Fixture")], [])

    async def address(scope):
        assert scope == target.scope
        return types.InputChannel(PEER, 77)

    catalog = TelegramCatalog(MtprotoDirectory(rpc, READER))
    monkeypatch.setattr(catalog, "private_address", address)

    def resume():
        response = asyncio.run(catalog.private_history_page(
            target.scope, after=before.through, before=before.before, include_media=True,
        ))
        return commit(factory, settings, target, before, response)

    with pytest.raises(CatalogError, match="telegram_topic_unavailable"):
        resume()
    assert cursor(factory, target) == before
    with factory() as db:
        assert db.scalars(select(TopicMessage.message_id)).all() == [141]
    denied = PEER + 1
    assert resume()
    assert cursor(factory, target).before == 139


def test_watch_backfills_multiple_pages_with_a_frozen_boundary(watch_context):
    _, _, factory, source_id, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, source_id)
    assert target.scope == PrivateHistoryRequest(peer_id=str(PEER), topic_id=1)

    # A non-text message can be the newest raw result. The first page must
    # preserve its ID even though there is no corresponding message to store.
    assert commit(factory, settings, target, None, page(notice(141), newest=142, oldest=140))
    assert not commit(factory, settings, target, None, page(notice(139)))
    resumed = cursor(factory, target)
    assert (resumed.through, resumed.upper, resumed.before) == (0, 142, 140)
    assert commit(factory, settings, target, resumed, page(*(notice(key) for key in range(139, 119, -1))))
    resumed = cursor(factory, target)
    assert (resumed.through, resumed.upper, resumed.before) == (0, 142, 120)
    assert commit(factory, settings, target, resumed,
                  page(*(notice(key) for key in range(119, 101, -1)), notice(100), notice(21)))
    assert not commit(factory, settings, target, cursor(factory, target), page())
    finished = cursor(factory, target)
    assert (finished.through, finished.upper, finished.before) == (142, None, None)

    with factory() as db:
        state = watch_state(db, target)
        assert state is not None and state.history_ready
        assert state.analyzed_through == 0
        ids = db.scalars(select(TopicMessage.message_id).where(
            TopicMessage.source_id == source_id,
        ).order_by(TopicMessage.message_id)).all()
    assert ids == [21, 100, *range(102, 140), 141]


def test_watch_rejects_stale_generation_and_a_different_reader(watch_context):
    client, headers, factory, source_id, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, source_id)
    commit(factory, settings, target, None, page(notice(100)))
    previous = cursor(factory, target)

    with pytest.raises(CatalogError, match="telegram_topic_changed"):
        commit(factory, settings, replace(target, generation=target.generation + 1),
               previous, page(notice(99)))
    with pytest.raises(CatalogError, match="telegram_topic_reader_changed"):
        commit(factory, settings, target, previous, page(notice(99)), reader_id=READER + 1)

    assert client.post(f"/sources/{source_id}/revoke", headers=headers).status_code == 200
    with pytest.raises(CatalogError, match="telegram_topic_unavailable"):
        commit(factory, settings, target, previous, page(notice(99)))
    with factory() as db:
        assert watch_state(db, target) is None


def test_topic_worker_analyzes_one_record_at_a_time_and_waits_for_review(watch_context):
    client, headers, factory, source_id, settings = watch_context
    projects = {}
    for label in ("Indexing", "Search", "Draft"):
        result = client.post("/projects", headers=headers, json={"name": label, "question": "Investigate the idea."})
        assert result.status_code == 201
        projects[label] = result.json()["id"]
        if label != "Draft":
            assert client.post(f"/projects/{projects[label]}/confirm", headers=headers).status_code == 201

    with factory() as db:
        target = watch_target(db, settings, source_id)
    text_by_id = {101: EVIDENCE, 102: "measure index disk reads", 103: "hold index size constant"}
    conclusion = "Сначала стоит проверить задержку поиска."
    commit(factory, settings, target, None, page(
        notice(103, reply=102, body=text_by_id[103]),
        notice(102, forwarded=True, body=text_by_id[102]),
        notice(101, forwarded=True, body=text_by_id[101]),
    ))
    # Do not analyze pages before their chronological window has finished loading.
    provider_calls = []

    def completion(request):
        body = json.loads(request.content)
        assert body["store"] is False
        payload = json.loads(body["input"])
        assert {project["id"] for project in payload["projects"]} == {projects["Indexing"], projects["Search"]}
        expected = ((101,), (102,), (102, 103))[len(provider_calls)]
        assert [row["message"] for row in payload["fragments"]] == list(range(1, len(expected) + 1))
        assert [row["text"] for row in payload["fragments"]] == [text_by_id[key] for key in expected]
        assert payload.get("owner_review_notes") == ("Proceed." if provider_calls else None)
        provider_calls.append(body)
        source = {
            "project_revision": 1,
            "title": "Evaluate indexing",
            "benefit": "This may improve retrieval.",
            "counterargument": "Validate under typical workloads.",
            "check": "Measure lookup latency.",
            "uncertainty": "The example workload may differ.",
            "missing_evidence": None,
        }
        proposals = [
            {**source, "project_id": projects["Indexing"],
             "evidence": [{"fragment": len(expected), "quote": text_by_id[expected[-1]]}]},
            {**source, "project_id": projects["Search"], "evidence": [{"fragment": 1, "quote": "invented citation"}]},
        ] if expected != (102,) else []
        return httpx.Response(200, json={
            "status": "completed", "model": "fixture",
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps({
                            "proposals": proposals, "conclusion": conclusion,
                        })}]}],
        })

    provider = TopicReviewProvider("fixture-key", "fixture", transport=httpx.MockTransport(completion))
    assert not process_once(factory, settings, source_id, provider)
    assert provider_calls == []
    commit(factory, settings, target, cursor(factory, target), page())
    report_route = f"/telegram-topic-watch/{source_id}"
    for anchor in (101, 102, 103):
        assert process_once(factory, settings, source_id, provider)
        assert not process_once(factory, settings, source_id, provider)
        assert len(provider_calls) == anchor - 100
        with factory() as db:
            result = db.get(TopicFinding, (target.workspace_id, source_id, anchor))
            assert result is not None and result.reviewed_at is None
            assert result.body["conclusion"] == conclusion
            assert len(result.body["results"]) == int(anchor != 102)
        report = client.get(report_route, headers=headers)
        assert report.status_code == 200
        assert report.headers["Cache-Control"] == "no-store"
        result_view = report.json()["current"]
        assert result_view["anchor_id"] == anchor
        assert result_view["conclusion"] == conclusion and result_view["reviewed"] is False
        if anchor == 102:
            assert result_view["findings"] == []
        else:
            [finding] = result_view["findings"]
            assert finding["project_id"] == projects["Indexing"]
            assert finding["citations"][0]["message_id"] == anchor
        response = client.post(f"{report_route}/{anchor}/review", headers=headers, json={"feedback": "Proceed."})
        assert response.status_code == 200, response.text

    finished = client.get(report_route, headers=headers).json()
    assert finished["state"] == "complete" and finished["done"] == finished["total"] == 3
    assert not process_once(factory, settings, source_id, provider)
    assert client.get(f"/telegram-topic-watch/{uuid4()}", headers=headers).json()["state"] == "disabled"


def test_recheck_uses_linked_project_and_keeps_review_pending(watch_context, monkeypatch, tmp_path):
    from uuid import UUID

    from second_brain.codex_projects import CodexDiscovery
    from second_brain.db import CodexProjectLink
    from second_brain.project_research import Observation
    from second_brain.telegram.local_research import Application, Report, Selection
    from second_brain.telegram.topic_watch_models import latest_edition

    client, headers, factory, source_id, settings = watch_context
    project = client.post("/projects", headers=headers, json={"name": "Search", "question": "Improve lookup?"}).json()
    key = UUID(project["id"])
    client.post(f"/projects/{key}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source_id)
        db.add(CodexProjectLink(workspace_id=target.workspace_id, codex_id="bound", project_id=key))
        db.commit()
    commit(factory, settings, target, None, page(notice(111), notice(122, body=EVIDENCE + " also offline")))
    commit(factory, settings, target, cursor(factory, target), page())
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "client", tmp_path, {}))
    item = "Test parallel indexing on offline partitions."
    calls = []

    async def collect(config, links, queries, chats):
        assert links == {"bound": key} and set(queries) == {key} and chats
        return [Observation(key, "rule", "AGENTS.md:4", item)]

    def generate(client, cls, instruction, data, limit):
        if cls is Selection:
            assert item not in str(data)
            assert data["previous"] == ((EVIDENCE,) if len(calls) == 2 else ())
            return Selection.model_validate({"candidates": [
                {"project": 1, "terms": ["parallel", "indexing", "lookup"]},
            ]})
        assert data["evidence"][0]["text"] == item
        if len(calls) == 1:
            stale = owner.post(f"{route}/111/review", headers=headers, json={"feedback": ""})
            assert stale.status_code == 409
        calls.append(data)
        return Report(conclusion="Initial edition" if len(calls) == 1 else "New edition", applications=[Application(
            project=1, primary=1, references=[], excerpt=1, title="Offline index", practice=item,
            change="Test interrupted partitions.", effect="Avoid failed lookups.",
            test="Disconnect a partition during a lookup.", caveat="Offline workload varies.",
        )])

    from contextlib import nullcontext

    monkeypatch.setattr("second_brain.telegram.local_research.investigate", collect)
    monkeypatch.setattr("second_brain.telegram.local_research.offline_model", nullcontext)
    monkeypatch.setattr("second_brain.telegram.local_research.generate", generate)
    provider = None
    owner = client
    route = f"/telegram-topic-watch/{source_id}"
    assert not process_once(factory, settings, source_id, provider, recheck=111)
    assert process_once(factory, settings, source_id, provider)
    assert not process_once(factory, settings, source_id, provider, recheck=122)
    assert process_once(factory, settings, source_id, provider, recheck=111)
    assert not process_once(factory, settings, source_id, provider)
    report = client.get(route).json()
    assert report["done"] == 1 and report["current"]["reviewed"] is False
    assert report["current"]["conclusion"] == "New edition"
    assert item in report["findings"][0]["benefit"]
    with factory() as db:
        record = db.get(TopicFinding, (target.workspace_id, source_id, 111))
        assert record.body["conclusion"] == "Initial edition"
        assert latest_edition(db, record)[0] == 1
        assert watch_state(db, target).requests_today == 0
    assert client.post(f"{route}/111/review", headers=headers, json={"feedback": ""}).status_code == 409
    assert client.post(f"{route}/111/review", headers=headers, json={"feedback": "", "edition": 1}).status_code == 200
    assert not process_once(factory, settings, source_id, provider, recheck=111)
    assert process_once(factory, settings, source_id, provider)
    assert len(calls) == 3
    assert client.get(route).json()["current"]["anchor_id"] == 122


def test_archive_access_alone_does_not_enable_hosted_analysis(watch_context, monkeypatch):
    _, _, factory, source_id, settings = watch_context
    monkeypatch.delenv("SECOND_BRAIN_TOPIC_HOSTED_SOURCE")
    with factory() as db:
        target = watch_target(db, settings, source_id)
    commit(factory, settings, target, None, page(notice(17)))
    commit(factory, settings, target, cursor(factory, target), page())
    provider = TopicReviewProvider("fixture-key", "fixture", transport=httpx.MockTransport(
        lambda _: pytest.fail("Archive access is not hosted consent")
    ))
    assert not process_once(factory, settings, source_id, provider)
    with factory() as db:
        state = watch_state(db, target)
        assert state.analysis_state == "idle" and not state.requests_today


def test_hosted_investigation_checks_each_request_and_reserves_budget(watch_context, tmp_path, monkeypatch):
    from uuid import UUID

    from second_brain.codex_projects import CodexDiscovery
    from second_brain.project_materials import Observation
    from second_brain.telegram.topic_analysis import DAILY_REQUESTS

    client, headers, factory, source_id, settings = watch_context
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "codex", tmp_path, {}))
    project_keys = []
    for name in ("Planner", "Schedule"):
        result = client.post("/projects", headers=headers, json={"name": name, "question": "Improve lookup?"})
        key = UUID(result.json()["id"])
        project_keys.append(key)
        client.post(f"/projects/{key}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source_id)
    commit(factory, settings, target, None, page(notice(11), notice(15)))
    commit(factory, settings, target, cursor(factory, target), page())
    calls = []

    async def collect(config, links, queries, chats):
        return [Observation(key, "test", "tests/check.py:7–8", f"test for {key}") for key in project_keys]

    def respond(request):
        body = json.loads(request.content)
        data = json.loads(body["input"])
        assert body["store"] is False and not body["tools"]
        calls.append(data)
        if "evidence" not in data:
            assert "check.py" not in str(data)
            result = {"candidates": [{"project": 1, "terms": ["lookup", "latency", "test"]}]}
        else:
            [project] = data["catalog"]
            [fact] = data["evidence"]
            fields = body["text"]["format"]["schema"]["$defs"]["Application"]["properties"]
            assert fields["primary"]["enum"] == data["primary_choices"] == [1]
            expected = project_keys[int(project["name"] == "Schedule")]
            assert fact["text"] == f"test for {expected}"
            assert str(next(k for k in project_keys if k != expected)) not in body["input"]
            result = {"conclusion": "Lookups may be faster.", "applications": [{
                "project": 1, "primary": 1, "references": [], "excerpt": 1, "title": "Measure latency",
                "practice": "Lookup tests exist.", "change": "Add cold lookup.", "effect": "Spot stalls.",
                "test": "Lookup immediately after restart.", "caveat": "Inputs may vary.",
            }]}
        return httpx.Response(200, json={
            "status": "completed", "model": "fixture",
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps(result)}]}],
        })

    monkeypatch.setattr("second_brain.telegram.local_research.investigate", collect)
    provider = TopicReviewProvider("fixture", "fixture", transport=httpx.MockTransport(respond))
    monkeypatch.delenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", raising=False)
    assert not process_once(factory, settings, source_id, provider)
    assert not calls
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(source_id))
    assert process_once(factory, settings, source_id, provider)
    assert len(calls) == 2
    route = f"/telegram-topic-watch/{source_id}"
    first = client.get(route).json()["current"]
    assert "tests/check.py:7–8" in first["findings"][0]["benefit"]
    assert first["anchor_id"] == 11 and not first["reviewed"]

    monkeypatch.setenv("SECOND_BRAIN_RECHECK_SAME_PROJECTS", "1")
    assert process_once(factory, settings, source_id, provider, recheck=11)
    assert len(calls) == 3 and "evidence" in calls[-1]
    first = client.get(route).json()["current"]
    assert first["edition"] == 1 and first["anchor_id"] == 11 and not first["reviewed"]
    monkeypatch.delenv("SECOND_BRAIN_RECHECK_SAME_PROJECTS")

    async def withdraw(*args, **kwargs):
        monkeypatch.delenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE")
        return await collect(*args, **kwargs)

    def unavailable(request):
        raise httpx.ConnectError("Fixture not listening")

    offline = TopicReviewProvider("fixture", "fixture", transport=httpx.MockTransport(unavailable))
    assert not process_once(factory, settings, source_id, offline, recheck=11)
    with factory() as db:
        assert watch_state(db, target).requests_today == 3

    monkeypatch.setattr("second_brain.telegram.local_research.investigate", withdraw)
    assert not process_once(factory, settings, source_id, provider, recheck=11)
    assert len(calls) == 4
    assert client.get(route).json()["current"] == first
    with factory() as db:
        state = watch_state(db, target)
        assert state.requests_today == 4 and state.analysis_state == "review"
        assert DAILY_REQUESTS == 300
        state.requests_today = 297
        db.commit()
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(source_id))
    monkeypatch.setattr("second_brain.telegram.local_research.investigate", collect)
    assert process_once(factory, settings, source_id, provider, recheck=11)
    with factory() as db:
        assert watch_state(db, target).requests_today == 299
    latest = client.get(route).json()["current"]
    assert not process_once(factory, settings, source_id, provider, recheck=11)
    assert len(calls) == 6
    assert client.get(route).json()["current"] == latest


def test_photo_group_review_and_previous_advice(watch_context, tmp_path, monkeypatch):
    from uuid import UUID

    from second_brain.codex_projects import CodexDiscovery
    from second_brain.project_materials import Observation
    from second_brain.telegram import topic_photos

    client, headers, factory, source_id, settings = watch_context
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "codex", tmp_path, {}))
    for name in ("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", "SECOND_BRAIN_TOPIC_OCR_SOURCE"):
        monkeypatch.setenv(name, str(source_id))
    result = client.post("/projects", headers=headers, json={"name": "Planner", "question": "Improve lookup?"})
    key = UUID(result.json()["id"])
    client.post(f"/projects/{key}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source_id)
    commit(factory, settings, target, None, page(
        notice(10, forwarded=True), notice(11, forwarded=True, body=""),
        notice(12, reply=11, body="Try a second lookup"),
    ))
    commit(factory, settings, target, cursor(factory, target), page())

    def photos(request):
        with factory() as db:
            topic_photos.check_entry(db, settings, request, READER)
            with pytest.raises(CatalogError):
                topic_photos.check_entry(db, settings, request, READER + 1)
            with pytest.raises(CatalogError):
                topic_photos.check_entry(db, settings, request.model_copy(update={"message_ids": [11]}), READER)
        return {11: "aW1hZ2U="} if request.message_ids == [10, 11] else {}

    async def collect(*args, **kwargs):
        return [Observation(key, "code", "lookup.py", "lookup()"),
                Observation(key, "spec", "goal.md", "Lookup after restart")]

    history = []
    image_text = "Verify lookup after restart"

    def respond(request):
        body = json.loads(request.content)
        effort = body["reasoning"]["effort"]
        if isinstance(body["input"], list):
            assert (body["model"], effort) == ("gpt-5.4-mini", "low")
            result = {"items": [{"message_id": 11, "text": image_text}]}
        else:
            data = json.loads(body["input"])
            if "evidence" not in data:
                assert (body["model"], effort) == ("gpt-6.1-terra", "medium")
                assert "previous_proposals" not in data
                result = {"candidates": [{"project": 1, "terms": ["lookup", "latency", "test"]}]}
            else:
                assert (body["model"], effort) == ("gpt-6.2-sol", "high")
                history.append(data["previous_proposals"])
                result = {"conclusion": "Lookup after a restart.", "applications": [{
                    "kind": "spec", "project": 1, "primary": 2, "references": [],
                    "excerpt": len(data["post"]), "title": "Measure latency",
                    "practice": "Lookup is documented.", "change": "Specify cold lookup.",
                    "effect": "Spot stalls.", "test": "Search immediately after restart.", "caveat": "Inputs vary.",
                }]}
        return httpx.Response(200, json={
            "status": "completed", "model": body["model"],
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps(result)}]}],
        })

    monkeypatch.setattr(topic_photos, "fetch_photos", photos)
    monkeypatch.setattr("second_brain.telegram.local_research.investigate", collect)
    provider = TopicReviewProvider("fixture", "gpt-6.2-sol", transport=httpx.MockTransport(respond))
    route = f"/telegram-topic-watch/{source_id}"
    def revoke_photo_scope(request):
        result = photos(request)
        monkeypatch.delenv("SECOND_BRAIN_TOPIC_OCR_SOURCE")
        return result

    with monkeypatch.context() as change:
        change.setattr(topic_photos, "fetch_photos", revoke_photo_scope)
        assert not process_once(factory, settings, source_id, provider)
    with factory() as db:
        state = watch_state(db, target)
        assert state.requests_today == 0 and state.analyzed_through == 0
        state.retry_after = None
        db.commit()
    monkeypatch.setenv("SECOND_BRAIN_TOPIC_OCR_SOURCE", str(source_id))
    assert process_once(factory, settings, source_id, provider)
    summary = client.get(route).json()
    assert summary["done"] == 2
    current = summary["current"]
    assert [m["message_id"] for m in current["messages"]] == [10, 11]
    assert current["messages"][1]["transcript"] == image_text
    citation, = current["findings"][0]["citations"]
    assert citation["message_id"] == 11 and citation["quote"] == image_text
    assert not process_once(factory, settings, source_id, provider)
    assert process_once(factory, settings, source_id, provider, recheck=10)
    save = f"{route}/10/review"
    assert client.post(save, headers=headers, json={"edition": 0, "feedback": ""}).status_code == 409
    client.post(save, headers=headers, json={"edition": 1, "feedback": ""}).raise_for_status()
    assert process_once(factory, settings, source_id, provider)
    reply = client.get(route).json()["current"]
    assert reply["anchor_id"] == 12 and reply["findings"] == []
    assert history[:2] == [[], []] and "Measure latency" in history[2][0]
    with factory() as db:
        assert watch_state(db, target).requests_today == 8
