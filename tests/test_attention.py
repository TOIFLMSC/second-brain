import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from test_topic_watch import commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain import relevance
from second_brain.analysis.extract import AnalysisInvalid
from second_brain.codex_projects import CodexDiscovery
from second_brain.codex_turns import Result
from second_brain.project_materials import Observation
from second_brain.research_library import library, owner_view, recall
from second_brain.revoke import checked_journal
from second_brain.telegram import research_return
from second_brain.telegram.local_research import CodexResearch, compact_decision
from second_brain.telegram.research_archive import Entry, history, plan
from second_brain.telegram.topic_analysis import claim
from second_brain.telegram.topic_watch import watch_state, watch_target
from second_brain.telegram.topic_watch_models import (
    ManualFinding,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
)

TITLE = "Показать этапы ожидания ответа"
WHY = "Задержка во время загрузки не измерена"
TRIGGER = "При новом замере задержки"
WHEN = "2026-06-01T10:00:11+00:00"


def rating(n, level="review"):
    return relevance.Rating(project=n, title=TITLE, level=level, reason=WHY, trigger=TRIGGER)


def test_no_quota_or_promotion_without_proof(monkeypatch):
    runner = CodexResearch(lambda *_: nullcontext(), nullcontext)
    assert relevance.evaluate(None, runner, "final", [], "", {}) == []
    results = []
    for i in range(25):
        pid = str(uuid4())
        results.append({"project_id": pid, "project": "Demo", "title": TITLE, "check": WHY, "benefit": WHY, "uncertainty": "",
                            "citations": [{"message_id": 1, "quote": WHY}]})
        runner.investigations[pid] = {"work": {"difference": WHY}, "verification": {"excerpt": WHY},
                                       "verdict": "applicable"}
    all_info = list(runner.investigations.values())
    all_info[0]["work"]["activity"] = {"relation": "continuation"}
    all_info[1]["opinion"] = {"agrees": False}
    all_info[2]["verification"] = {}
    all_info[3]["work"]["difference"] = ""
    monkeypatch.setattr(relevance, "evaluate", lambda *args: [rating(i) for i in range(25, 0, -1)])
    relevance.decide(None, runner, results, {})
    assert [row["relevance"]["level"] for row in all_info] == ["investigate"]*4 + ["review"]*21
    assert all(row["experiment"]["kind"] == "evidence_only" for row in all_info)
    for values in ([], [rating(1), rating(1)], [rating(1).model_copy(update={"title": "Ускорить на 90%"})]):
        with pytest.raises(AnalysisInvalid):
            relevance.validate(relevance.Verdicts(entries=values), [{"project": 1}])


def test_trials_distinguish_mockups_from_measurements(monkeypatch):
    from second_brain import research_trial
    trial = {"kind": "screen", "rows": [{"before": "a", "after": "b"}]}
    info = {"brief": {"trial": trial}}
    assert relevance.experiment({}, info)["changed_rows"] == 1
    trial.update(kind="lookup", measurement={"before_us": 10, "after_us": 5})
    monkeypatch.setattr(research_trial, "benchmark", lambda kind: {"before_us": 10, "after_us": 11})
    assert not relevance.experiment({}, info)["consistent_gain"]


def test_feedback_and_time_boundaries():
    row = {"title": TITLE, "check": WHY, "state": "deferred"}
    data = {"scenarios": [row]}
    assert not relevance.feedback([data]) and "decided_checks" not in compact_decision(data)
    row.update(owner_decided=True)
    assert relevance.feedback([data]) and compact_decision(data)["decided_checks"]
    project = uuid4()
    label = "Запрос · abc · 2026-06-01 10:00 UTC · key"
    stamp = datetime.fromisoformat(WHEN).timestamp()
    facts = (Observation(project, "request", label, "Раньше", stamp),
             Observation(project, "agent", label, "Ответ", stamp+5),
             Observation(uuid4(), "active", label, "Чужое", stamp+6),
             Observation(project, "active", label, WHY, stamp+2))
    assert research_return.fresh_requests(facts, project, WHEN) == {"key": WHY}
    prior = {"repeat": False, "relevance": {"level": "dismiss"}}
    later = {"repeat": False, "anchor": 42, "edition": 1}
    group = {"events": [prior | {"anchor": 10, "edition": 0}, later], "decisions": []}
    assert owner_view([group])[0]["events"] == [later]


def test_plan_keeps_interrupted_work_and_never_skips_the_gap():
    rows = [Entry((i,), ("queue:2",) if i == 1 else (), False, i == 2, str(i)) for i in range(1, 8)]
    rows.append(Entry((8, 9), (), True, False, "album"))
    assert [e.ids for e in plan(rows)] == [(2,), (3,), (8, 9)]
    assert plan([rows[4], rows[-1]]) == [rows[4], rows[-1]]


@pytest.mark.parametrize(("new_request", "early"), [(True, False), (False, False), (True, True)])
def test_memory_reactivation_is_idempotent(watch_context, monkeypatch, tmp_path, new_request, early):  # noqa: F811
    client, headers, factory, sid, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, sid)
    commit(factory, settings, target, None, page(notice(12), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    scope = {"workspace_id": target.workspace_id, "source_id": sid}
    result = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Initial",
                  "benefit": WHY, "check": TRIGGER, "uncertainty": "", "citations": []}
    info = {"work": {"observed_at": WHEN}, "verdict": "applicable",
                "relevance": relevance.disposition(rating(1, "memory"), "final")}
    body = {"message_ids": [11], "entry_ids": [11], "conclusion": WHY, "results": [result], "investigations": {pid: info}}
    if early:
        body["results"] = []
        info.update(project="Search", project_revision=1, verdict="uncertain", title=TITLE,
                    observed_at=WHEN, relevance=relevance.disposition(rating(1, "memory"), "screen"))
    with factory.begin() as db:
        db.add(ManualFinding(**scope, anchor_id=11, body=body))
    with factory() as db:
        _, snap = checked_journal(db, settings.revocations, target.workspace_id)
        groups = library(db, target, snap, {(pid, 1)})
        assert groups[0]["internal"] and not relevance.feedback(recall(groups)[UUID(pid)])
        assert [row.ids for row in plan(history(db, target, snap))] == [(12,)]
    assert client.get("/research").json()["total"] == 0
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "codex", tmp_path, {}))
    for suffix in ("PROJECT_RESEARCH_SOURCE", "RELEVANCE_SOURCE", "AUTO_ADVANCE_SOURCE"):
        monkeypatch.setenv("SECOND_BRAIN_"+suffix, str(sid))
    with factory() as db:
        assert claim(db, settings, sid, deep_hosted=True, codex_limit=50) is None
        assert watch_state(db, target).analyzed_through == 11
    calls = []

    async def portfolio(*_):
        fact = Observation(UUID(pid), "request", "Запрос · abc · 2026-06-03 12:00 UTC · key", WHY)
        return {UUID(pid): SimpleNamespace(history=(fact,))}

    async def run(config, **kwargs):
        thread = str(uuid4())
        kwargs["on_start"](thread)
        with kwargs["permit"]():
            calls.append(thread)
        return Result(thread, json.dumps({"request": 1 if new_request else None, "reason": WHY}))

    if early:
        def investigate(config, request, links, **kwargs):
            runner = kwargs["codex"]
            assert runner.transient and kwargs["revisit"] == (UUID(pid),)
            with runner.permit(UUID(pid), str(uuid4())):
                runner.investigations[pid] = {"project": "Search", "project_revision": 1, "title": TITLE,
                                               "verdict": "applicable", "verification": {"excerpt": WHY},
                                               "work": {"difference": WHY}}
            return WHY, [], {}

        def final(config, runner, *args):
            with runner.permit(None, str(uuid4())):
                return [rating(1)]

        result["citations"] = [{"message_id": 11, "quote": "Sample"}]
        monkeypatch.setattr(research_return, "research", investigate)
        monkeypatch.setattr(research_return, "verified_results", lambda *_: [result])
        monkeypatch.setattr(relevance, "evaluate", final)
        monkeypatch.setattr(relevance, "revalidate", lambda *_: None)

    monkeypatch.setattr(research_return, "run_turn", run)
    monkeypatch.setattr(research_return, "portfolio", portfolio)
    if early:
        prefs = client.get("/research/settings").json()
        prefs["settings"]["call_budget"] = 1
        client.post("/research/settings", headers=headers, json=prefs).raise_for_status()
        from second_brain.analysis.provider import SubmissionDenied
        with pytest.raises(SubmissionDenied):
            research_return.check_returns(factory, settings, sid, 50)
        assert len(calls) == 1
        research_return.check_returns(factory, settings, sid, 50)
        assert len(calls) == 1
        prefs = client.get("/research/settings").json()
        prefs["settings"]["call_budget"] = 3
        client.post("/research/settings", headers=headers, json=prefs).raise_for_status()
    for _ in range(2):
        research_return.check_returns(factory, settings, sid, 50)
    assert len(calls) == 1
    if new_request:
        detail = client.get("/research").json()["detail"]
        assert detail["title"] == TITLE
        if early:
            assert detail["events"][0]["relevance"]["level"] == "review"
        else:
            assert detail["return_reason"] == WHY
        with factory.begin() as db:
            repeat = {"project_revision": 1, "project": "Search", "title": "Initial", "repeat": detail["id"]}
            db.add(TopicFinding(**scope, anchor_id=12, body={
                "message_ids": [12], "results": [], "investigations": {pid: repeat}, "conclusion": WHY}))
        action = {"version": 0, "state": "accepted", "source": str(sid), "anchor": 12, "edition": 0}
        client.post(f"/research/{detail['id']}/decision", headers=headers, json=action).raise_for_status()
        assert client.get("/research").json()["detail"]["state"] == "accepted"
    else:
        assert client.get("/research").json()["total"] == 0
    client.post(f"/sources/{sid}/revoke", headers=headers).raise_for_status()
    assert not client.get("/research").json()["total"]


def test_benchmark_requires_exact_entry_and_saved_result(watch_context, monkeypatch):  # noqa: F811
    client, _, factory, sid, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, sid)
    commit(factory, settings, target, None, page(notice(12, forwarded=True), notice(11, forwarded=True)))
    commit(factory, settings, target, cursor(factory, target), page())
    with factory.begin() as db:
        _, snap = checked_journal(db, settings.revocations, target.workspace_id)
        entry, = history(db, target, snap, [(11,)])
        assert not entry.runs and entry.ids == (11, 12)
        tid = uuid4()
        db.add(ResearchTurn(thread_id=tid, workspace_id=target.workspace_id, source_id=sid,
                            generation=target.generation, anchor_id=11, edition=-60, project_id=None,
                            budget_day=datetime.now(UTC).date(), attempt=0))
        db.flush()
        assert plan(history(db, target, snap))[0].attempted
        db.add(ResearchStep(thread_id=tid, fingerprint=entry.digest, slot="benchmark-complete",
                            body={"policy": relevance.VERSION, "saved": False, "epoch": snap.epoch}))
    with factory() as db:
        assert not plan(history(db, target, snap))
        assert watch_state(db, target).analyzed_through < 11
    assert not client.get("/research").json()["total"]



@pytest.mark.parametrize(("automatic", "adaptive"), [(True, True), (False, True), (True, False)])
def test_advance_requires_both_switches(watch_context, monkeypatch, tmp_path, automatic, adaptive):  # noqa: F811
    from second_brain.telegram import topic_analysis

    client, headers, factory, sid, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, sid)
    commit(factory, settings, target, None, page(notice(12, body=""), notice(11)))
    commit(factory, settings, target, cursor(factory, target), page())
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "codex", tmp_path, {}))
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(sid))
    monkeypatch.setenv("SECOND_BRAIN_RELEVANCE_SOURCE", str(sid if adaptive else uuid4()))
    monkeypatch.setenv("SECOND_BRAIN_AUTO_ADVANCE_SOURCE", str(sid if automatic else uuid4()))

    def route(config, request, links, **kw):
        runner = kw["codex"]
        assert runner.adaptive is adaptive and runner.transient is adaptive
        if adaptive:
            runner.investigations[pid] = {
                "project": "Search", "project_revision": 1, "title": "Check",
                "verdict": "uncertain", "conclusion": WHY, "observed_at": WHEN,
                "relevance": relevance.disposition(rating(1, "memory"), "screen"),
            }
        return "No opportunity.", [], {}

    analyzed = []

    def analyze(_config, runner, originals, entry_ids, assets):
        assert runner.hybrid and not assets
        analyzed.extend(entry_ids)
        return {"observations": [], "summary": "One text post."}

    monkeypatch.setattr(topic_analysis.publication, "analyze", analyze)
    monkeypatch.setattr(topic_analysis, "research", route)
    assert topic_analysis.process_once(factory, settings, sid, None, codex_limit=6)
    assert analyzed == ([11] if adaptive else [])
    auto = automatic and adaptive
    with factory() as db:
        finding = db.get(TopicFinding, (target.workspace_id, sid, 11))
        assert (finding.reviewed_at is not None) is auto
        assert watch_state(db, target).analysis_state == ("idle" if auto else "review")
        if adaptive:
            _, snap = checked_journal(db, settings.revocations, target.workspace_id)
            tasks = library(db, target, snap, {(pid, 1)})
            assert research_return.deferred(tasks[0])["trigger"] == TRIGGER
            assert not owner_view(tasks)
    assert not topic_analysis.process_once(factory, settings, sid, None, codex_limit=6)
    with factory() as db:
        assert watch_state(db, target).analyzed_through == (12 if auto else 11)


def test_stale_activity_blocks_publication(tmp_path, monkeypatch):
    from second_brain.analysis.provider import ProviderUnavailable
    from second_brain.codex_context import Workspace

    pid = uuid4()
    client = CodexResearch(lambda *_: nullcontext(), nullcontext)
    client.investigations[str(pid)] = {"relevance": {"level": "review"}}
    space = Workspace("one", tmp_path, frozenset(), ())
    client.snapshots[pid] = relevance.activity_key(space)

    async def fetch(*args):
        return {pid: space}

    monkeypatch.setattr(relevance, "portfolio", fetch)
    relevance.revalidate(None, client, {})
    space = replace(space, history=(Observation(pid, "active", "new", WHY),))
    with pytest.raises(ProviderUnavailable):
        relevance.revalidate(None, client, {})
