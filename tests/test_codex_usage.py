import asyncio
import json
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.codex_projects import Connection
from second_brain.codex_usage import budget_reached, limits, recorder, summarize, tokens
from second_brain.telegram.topic_watch import watch_target
from second_brain.telegram.topic_watch_models import ResearchTurn, TopicFinding


def payload(thread="thread", turn="turn", count=200):
    return {"threadId": thread, "turnId": turn, "tokenUsage": {"total": {
        "totalTokens": count, "inputTokens": count-20, "cachedInputTokens": 60,
        "outputTokens": 20, "reasoningOutputTokens": 7, "cacheWriteInputTokens": 0,
    }}}


def snapshot(percent, reset=1800000000):
    return limits({"rateLimitsByLimitId": {"codex": {"primary": {
        "usedPercent": percent, "windowDurationMins": 10080, "resetsAt": reset}}}}, "account")


def receipt(count=200, status="completed"):
    return {"tokens": tokens(payload(count=count)), "stage": "deep", "model": "gpt-6.2-sol", "effort": "high",
            "started": "2026-12-21T20:00:00+00:00", "ended": "2026-12-21T20:01:00+00:00",
            "status": status, "before": snapshot(30), "after": snapshot(31)}


def test_capture_cumulative_updates_before_rpc_response():
    async def run():
        class Pipe:
            def write(self, data):
                pass

            async def drain(self):
                pass

        reader = asyncio.StreamReader()
        connection = Connection(Pipe(), reader)
        connection.collect = True
        for p in (payload(count=200), payload(turn="other", count=400), payload(count=250)):
            reader.feed_data((json.dumps({"method": "thread/tokenUsage/updated", "params": p})+"\n").encode())
        reader.feed_data(b'{"id":1,"result":{}}\n')
        assert await connection("turn/start", {}, 1) == {}
        assert tokens(connection.usage_events["thread", "turn"])["total"] == 250
        assert not connection.events

    asyncio.run(run())


def test_partial_counts_and_account_reset():
    a = receipt()
    b = receipt(350, "interrupted")
    b["ended"] = "2026-12-21T20:02:00+00:00"
    b["after"] = snapshot(1, 1800604800)
    summary = summarize([SimpleNamespace(usage=x) for x in (a, b, None)])
    assert summary["totals"]["total"] == 550
    assert summary["totals"]["cached"] == 120
    assert (summary["calls"], summary["measured"], summary["completed"]) == (3, 2, 1)
    assert summary["limits"][0]["delta"] is None
    assert summarize([SimpleNamespace(usage=None)])["totals"]["total"] is None


def test_usage_history_owner_scope_budget_and_zero_recommendations(watch_context):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    wid = target.workspace_id
    common = {"workspace_id": wid, "source_id": source, "generation": target.generation,
              "anchor_id": 11, "edition": 0, "project_id": None, "budget_day": date.today(), "attempt": 0}
    tid = uuid4()
    with factory.begin() as db:
        db.add_all([ResearchTurn(thread_id=tid, **common),
                    ResearchTurn(thread_id=uuid4(), **{**common, "attempt": 1})])
        db.add(TopicFinding(workspace_id=wid, source_id=source, anchor_id=11,
                            body={"message_ids": [11], "conclusion": "Done", "results": []}))
    recorder(factory)(str(tid), receipt())
    with factory() as db:
        args = (db, wid, source, target.generation, 11, 0)
        assert budget_reached(*args, 2, 0)
        assert budget_reached(*args, 0, 200)
        assert not budget_reached(*args, 3, 201)
    rows = client.get("/research/usage").json()["items"]
    assert len(rows) == 1
    row = rows[0]
    assert row["recommendations"] == 0 and row["per_recommendation"] is None
    assert row["calls"] == 2 and row["measured"] == 1 and row["totals"]["total"] == 200
    assert row["limits"][0]["delta"] == 1
    assert client.get("/research/usage", params={"anchor": 12}).json()["items"] == []
    assert client.get("/research/usage", params={"source": str(uuid4())}).json()["items"] == []
    pref = client.get("/research/settings").json()
    pref["settings"].update(call_budget=20, token_budget=1000000)
    client.post("/research/settings", headers=headers, json=pref).raise_for_status()
    assert client.get("/research/settings").json()["settings"]["call_budget"] == 20
    client.post(f"/sources/{source}/revoke", headers=headers).raise_for_status()
    assert client.get("/research/usage").json()["items"] == []
