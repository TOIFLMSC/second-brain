import asyncio
import json
from contextlib import contextmanager, nullcontext
from uuid import uuid4

import pytest
from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.codex_context import Workspace, fragments, history, overview, search_project
from second_brain.codex_projects import CodexDiscovery, Connection
from second_brain.codex_turns import Result, finish, run_turn
from second_brain.project_materials import Observation
from second_brain.telegram import local_research as research
from second_brain.telegram import publication, topic_assets
from second_brain.telegram.topic_analysis import process_once
from second_brain.telegram.topic_watch import watch_state, watch_target
from second_brain.telegram.topic_watch_models import ResearchTurn, TopicFinding


@pytest.mark.parametrize("path", ["history", "recent"])
def test_research_only_reads_permitted_threads(path, tmp_path, codex_memory):
    from second_brain.project_research import recent_requests

    allowed, disabled, moved, reused, foreign, ephemeral, missing = [str(uuid4()) for _ in range(7)]
    for tid in (allowed, foreign, ephemeral):
        codex_memory(tid, tmp_path)
    codex_memory(disabled, tmp_path, mode="disabled")
    codex_memory(moved, tmp_path.parent)
    codex_memory(reused, tmp_path, project="other")
    threads = [
        {"id": tid, "cwd": str(tmp_path), "projectId": "bound", "source": "cli"}
        for tid in (disabled, moved, reused, foreign, ephemeral, missing, allowed)
    ]
    threads[3]["projectId"] = "other"
    threads[4]["ephemeral"] = True
    reads = []

    async def rpc(method, params, _):
        if method == "thread/list":
            return {"data": [] if params["archived"] else threads}
        reads.append(params["threadId"])
        return {"data": [{"startedAt": 1800000000, "status": "completed", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "Measure search latency."}]},
        ]}]}

    pid = uuid4()
    if path == "history":
        rows = asyncio.run(history(rpc, tmp_path, pid, "bound"))
    else:
        rows = asyncio.run(recent_requests(rpc, tmp_path, pid, "search latency", identifier="bound"))
    assert reads == ([allowed] if path == "history" else [])
    assert [r.text for r in rows] == (["Measure search latency."] if path == "history" else [])


def test_ignore_automation_other_projects_and_multiline_credentials(tmp_path, codex_memory):
    project = uuid4()
    good = str(uuid4())
    codex_memory(good, tmp_path)
    item = {"type": "userMessage", "content": [
        {"type": "text", "text": "password:"}, {"type": "text", "text": "SyntheticExampleAaBb"},
    ]}
    assert not fragments(item)
    for prefix in ["Пароль:", "passphrase:", "token="]:
        assert not fragments({"type": "agentMessage", "text": prefix + "\nSyntheticExampleAaBb"})

    async def rpc(method, params, _):
        if method == "thread/list":
            base = {"cwd": str(tmp_path), "source": "vscode", "id": str(uuid4())}
            return {"data": [dict(base, originator="second-brain"), dict(base, projectId="other"),
                             dict(base, id=good, projectId="bound")]}
        assert params["threadId"] == good
        return {"data": [{"status": "completed", "items": [
            item, {"type": "agentMessage", "text": "Index already exists."},
            {"type": "agentMessage", "phase": "commentary", "text": "This will be skipped."},
            {"type": "userMessage", "content": [{"type": "text", "text": "Please measure latency."}]},
        ]}]}

    rows = asyncio.run(history(rpc, tmp_path, project, "bound"))
    space = Workspace("bound", tmp_path, frozenset(), rows)
    assert overview(space, "unrelated") == [
        {"role": "request", "text": "Please measure latency."},
        {"role": "agent", "text": "Index already exists."},
    ]
    context = []
    first = search_project(space, project, 1, context, "index")
    assert first[0]["ref"] == 1 and first[0]["kind"] == "agent"
    assert first == search_project(space, project, 1, context, "index")
    assert len(context) == 1


class Stream:
    def __init__(self, frames):
        self.events = list(frames)
        self.rejected = []
        self.sent = []

    async def reject(self, frame):
        self.rejected.append(frame["id"])

    async def send(self, frame):
        self.sent.append(frame)


def test_scoped_tool_revalidates_before_each_delivery():
    def tool(n, tid):
        return {"id": n, "method": "item/tool/call", "params": {
            "threadId": tid, "turnId": "a", "tool": "project_search", "arguments": {"query": "lookup"},
        }}

    rpc = Stream([tool(1, "other"), tool(2, "t"), tool(3, "t")])

    @contextmanager
    def guard():
        if rpc.sent:
            raise PermissionError
        yield

    with pytest.raises(PermissionError):
        asyncio.run(finish(rpc, "t", "a", lambda q: [{"ref": 1}], guard))
    assert rpc.rejected == [1] and [f["id"] for f in rpc.sent] == [2]


def test_rpc_checks_direction_terminal_status_and_exact_turn():
    class Pipe:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(json.loads(data))

        async def drain(self):
            pass

    async def check(status):
        pipe, reader = Pipe(), asyncio.StreamReader()
        rpc = Connection(pipe, reader)
        rpc.collect = True
        for frame in [
            {"method": "item/commandExecution/requestApproval", "id": 1, "params": {}},
            {"method": "item/completed", "params": {"threadId": "t", "turnId": "a",
                "item": {"type": "agentMessage", "text": "correct"}}},
            {"id": 1, "result": {"turn": {"id": "a"}}},
            {"method": "item/completed", "params": {"threadId": "t", "turnId": "b",
                "item": {"type": "agentMessage", "text": "wrong"}}},
            {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "a", "status": status}}},
        ]:
            reader.feed_data((json.dumps(frame) + "\n").encode())
        reader.feed_eof()
        response = await rpc("turn/start", {}, 1)
        assert pipe.writes[-1]["error"]["code"] == -32601
        return await finish(rpc, "t", response["turn"]["id"], None, nullcontext)

    assert asyncio.run(check("completed")) == "correct"
    with pytest.raises(ValueError):
        asyncio.run(check("failed"))


def test_no_persistent_research_without_destination(tmp_path):
    with pytest.raises(ValueError, match="registered project"):
        asyncio.run(run_turn(CodexDiscovery(tmp_path / "codex", tmp_path, {}), prompt="note",
                             title="Task", permit=nullcontext))


@pytest.mark.parametrize("crash,media_on", [(True, True), (False, True), (True, False), (False, False)])
def test_codex_watch_lifecycle(watch_context, monkeypatch, tmp_path, crash, media_on):  # noqa: F811
    from dataclasses import replace
    from uuid import UUID

    from sqlalchemy import select

    client, headers, factory, source, settings = watch_context
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "client", tmp_path, {}))
    item = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()
    key = UUID(item["id"])
    client.post(f"/projects/{key}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(source))
    if media_on:
        monkeypatch.setenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE", str(source))

    async def portfolio(*args):
        return {key: Workspace("bound", tmp_path, frozenset(), (
            Observation(key, "agent", "Prior", "Tests used cold lookup."),
        ))}

    async def collect(config, links, queries, chats):
        assert not chats and set(queries) == {key}
        return [Observation(key, "test", "tests/test_search.py:2", "Test cold lookups.")]

    calls = []
    preflight = []

    def fetch(request):
        assert request.message_ids == [11]
        return []

    async def source_turn(config, **kwargs):
        tid = str(uuid4())
        kwargs["on_start"](tid)
        assert kwargs["model"] == "gpt-6.3-astra" and kwargs["effort"] == "high"
        assert not kwargs.get("title") and not kwargs["media"]
        with kwargs["permit"]():
            preflight.append(tid)
        return Result(tid, json.dumps({"summary": "Compare cold lookup", "mechanism": "Cache cold lookup",
                                        "observations": [], "transfer": ["Index"], "uncertainty": ""}))

    monkeypatch.setattr(topic_assets, "fetch_assets", fetch)
    monkeypatch.setattr(publication, "run_turn", source_turn)

    async def turn(config, **kwargs):
        data = json.loads(kwargs["prompt"].split("\n\n", 1)[1])
        if media_on:
            assert data["publication"]["transfer"] == ["Index"]
        else:
            assert "publication" not in data
        tid = str(uuid4())
        kwargs["on_start"](tid)
        with kwargs["permit"]():
            calls.append(tid)
        if not kwargs["project_id"]:
            assert not kwargs["title"] and "cold lookup" in kwargs["prompt"]
            return Result(tid, '{"candidates":[{"project":1,"kind":"direct","hypothesis":"Cold lookup",'
                               '"repeat":null,"terms":["search","test","cold"]}]}')
        assert kwargs["project_id"] == "bound" and kwargs["title"]
        with kwargs["guard"]():
            pass
        if crash and len(calls) == 2:
            raise TimeoutError
        return Result(tid, json.dumps({"work": {"stage": "unknown", "subject": "Search",
            "references": [], "relation": "different", "difference": "Cold lookup"}, "conclusion": "Compare lookup latency.", "verdict": "applicable",
                                       "applications": [{
            "kind": "implementation", "project": 1, "primary": 1, "references": [], "excerpt": 1, "title": "Measure latency",
            "practice": "Lookup tests exist.", "change": "Add cold lookup.", "effect": "Spot stalls.",
            "test": "Lookup immediately after restart.", "caveat": "Inputs may vary.",
        }]}))

    monkeypatch.setattr(research, "portfolio", portfolio)
    monkeypatch.setattr(research, "investigate", collect)
    monkeypatch.setattr(research, "run_turn", turn)
    assert not process_once(factory, settings, source, None, codex_limit=1)
    assert not calls
    assert process_once(factory, settings, source, None, codex_limit=4) == (not crash)
    if crash:
        with factory() as db:
            state = watch_state(db, target)
            state.retry_after = None
            db.commit()
        assert not process_once(factory, settings, source, None, codex_limit=4)
        assert len(calls) == 2
        monkeypatch.setenv("SECOND_BRAIN_RECOVER_CODEX_THREAD", calls[-1])
        assert process_once(factory, settings, source, None, codex_limit=4)
    with factory() as db:
        assert watch_state(db, target).requests_today == 0
        assert len(preflight) == int(media_on)
        assert len(db.scalars(select(ResearchTurn)).all()) == len(calls) + len(preflight)
        finding = db.get(TopicFinding, (target.workspace_id, source, 11))
        assert finding.body["research_threads"] == {str(key): calls[-1]}
        assert len(finding.body["results"]) == 1
    view = client.get(f"/telegram-topic-watch/{source}").json()
    assert view["current"]["findings"][0]["codex_thread_id"] == calls[-1]
    assert not process_once(factory, settings, source, None, codex_limit=4)
