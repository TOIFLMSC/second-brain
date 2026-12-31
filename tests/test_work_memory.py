import asyncio
from uuid import uuid4

import pytest

from second_brain.codex_context import Workspace, history, overview


def test_completed_archived_research_outcome_is_scoped_and_retrievable(tmp_path, codex_memory):
    from second_brain.work_memory import outcome_rows

    project, old, current, foreign = uuid4(), str(uuid4()), str(uuid4()), str(uuid4())
    codex_memory(old, tmp_path)
    codex_memory(current, tmp_path)

    async def rpc(method, params, _):
        if method == "thread/list":
            if params["archived"]:
                return {"data": [
                    {"id": old, "projectId": "bound", "cwd": str(tmp_path), "source": "vscode", "archived": True},
                    {"id": foreign, "projectId": "other", "cwd": str(tmp_path), "source": "vscode", "archived": True},
                ]}
            return {"data": [{"id": current, "projectId": "bound", "cwd": str(tmp_path), "source": "vscode"}]}
        assert params["threadId"] != foreign
        if params["threadId"] == current:
            return {"data": [{"id": "recent", "status": "completed", "items": [
                {"type": "agentMessage", "phase": "final_answer", "text": "Unrelated billing design completed."},
            ]}, {"id": "short", "status": "completed", "startedAt": 1600000010, "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "Review outdated implementation ideas."}]},
                {"type": "agentMessage", "phase": "final_answer", "text": "Done."},
            ]}]}
        return {"data": [{"id": "final", "status": "completed", "startedAt": 1600000000, "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "Compare retrieval engine alternatives."}]},
            {"type": "agentMessage", "phase": "final_answer", "text": "The fixture ran successfully. Inputs were collected. The report is ready. All tests finished. Retrieval decision: selected the local engine and rejected the external engine."},
        ]}]}

    rows = asyncio.run(history(rpc, tmp_path, project, "bound"))
    outcomes = outcome_rows(rows, "retrieval engine alternatives", 8)
    assert any(r.kind == "outcome" and "selected the local engine" in r.text for r in outcomes)
    assert any(r.kind == "request" and "Compare retrieval" in r.text for r in outcomes)
    assert all(r.project == project and foreign[:8] not in r.label for r in outcomes)
    final_texts = {r.text for r in rows if r.kind == "outcome"}
    assert not any(r.kind == "agent" and r.text in final_texts for r in rows)
    from second_brain.telegram.research_return import fresh_requests

    assert any(r.label.startswith("Завершённый запрос · ") and "outdated implementation" in r.text for r in rows)
    assert not fresh_requests(rows, project, "2019-01-01T00:00:00+00:00")
    assert not any(r["role"] == "outcome" for r in overview(
        Workspace("bound", tmp_path, frozenset(), rows), "retrieval engine alternatives", include_outcomes=False))
    assert any(r["role"] == "outcome" and "rejected" in r["text"]
               for r in overview(Workspace("bound", tmp_path, frozenset(), rows), "retrieval engine alternatives"))


def test_live_work_and_linked_outputs_are_scoped(tmp_path, monkeypatch, codex_memory):
    pid, tid = uuid4(), str(uuid4())
    root = tmp_path / "app"
    root.mkdir()
    codex_memory(tid, root, project=None)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    folder = tmp_path / ".codex" / "visualizations" / "2026" / "12" / "01" / tid
    folder.mkdir(parents=True)
    report = folder / "report.html"
    report.write_text("<title>Search results</title>do not copy this text", encoding="utf8")
    other = folder.parent / str(uuid4()) / "other.md"
    other.parent.mkdir()
    other.write_text("Out of scope", encoding="utf8")
    sibling = root / "child" / "foreign.md"
    sibling.parent.mkdir()
    sibling.write_text("Out of scope", encoding="utf8")

    async def rpc(method, params, _):
        if method == "thread/list":
            return {"data": [{"id": tid, "cwd": str(root), "source": "vscode"}]}
        if method == "thread/items/list":
            return {"data": [{"turnId": "t", "item": {
                "type": "agentMessage", "phase": "commentary",
                "text": "Testing navigation with the search skill."}},
                {"turnId": "t", "item": {"type": "commandExecution", "text": "do not export me"}}]}
        return {"data": [
            {"id": "t", "status": "inProgress", "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "Update navigation controls."}]}]},
            {"status": "completed", "items": [{"type": "agentMessage", "phase": "final_answer",
                "text": f"Search design ready.\n[Search prototype](<{report}>)\n[Other](<{other}>)\n[Foreign](<{sibling}>)"}]},
        ]}

    rows = asyncio.run(history(rpc, root, pid, "bound", frozenset({sibling.parent})))
    assert {"active", "progress", "deliverable"} <= {r.kind for r in rows}
    assert "Testing navigation" in str(rows)
    assert "do not" not in str(rows)
    assert "Foreign" not in str(rows) and "Other" not in str(rows)
    assert str(tmp_path) not in str(rows)
    assert "Search prototype" in str(overview(Workspace("bound", root, frozenset(), rows), "navigation"))
    report.unlink()
    assert not any(r.kind == "deliverable" for r in asyncio.run(history(rpc, root, pid, "bound", frozenset({sibling.parent}))))


def test_work_state_is_separate_from_the_owner_decision():
    from second_brain.research_library import recall
    pid = uuid4()
    work = {"stage": "delivered", "relation": "same", "subject": "Search mockup"}
    event = {"repeat": False, "result": None, "conclusion": "Already prototyped.", "work": work,
                 "revision": 1, "current_revision": 1, "verdict": "inapplicable"}
    group = {"id": "abc", "project_id": str(pid), "state": "inapplicable", "title": "Search",
                 "decisions": [], "events": [event]}
    assert recall([group])[pid][0]["work"] == work
    assert not recall([{**group, "state": "superseded"}])



def test_invalid_completed_assessment_is_checkpointed_and_later_projects_survive(tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext

    from second_brain.analysis.extract import AnalysisInput, Fragment, ProjectContext
    from second_brain.codex_turns import Result
    from second_brain.project_materials import Observation
    from second_brain.telegram import local_research as model

    keys = [uuid4() for _ in range(5)]
    request = AnalysisInput("source", (Fragment(1, 0, "Test the new search page.", message_number=1),),
                            tuple(ProjectContext(key, 1, "Atlas", "How?", None, ()) for key in keys))
    cache, calls, archived = {}, [], []
    hypothesis = "Compare search."
    critiques = []
    spaces = {k: Workspace(str(k), tmp_path, frozenset(), ()) for k in keys}

    async def portfolio(*args):
        return spaces

    async def collect(config, links, queries, chats):
        return [Observation(k, kind, kind, "Search navigation.") for k in queries
                for kind in ("test", "spec")]

    async def archive(config, result, project_id, root):
        archived.append(project_id)
        return "archived"

    async def turn(config, **kwargs):
        tid = str(uuid4())
        kwargs["on_start"](tid)
        if kwargs["schema"]["title"] == "Opinion":
            critiques.append(tid)
            return Result(tid, "{}", "completed")
        if kwargs["schema"]["title"] == "Routing":
            return Result(tid, json.dumps({"candidates": [
                {"project": n, "kind": "unexpected" if n == 1 else "direct", "repeat": None, "terms": ["search", "page", "test"],
                 "hypothesis": hypothesis if n == 1 else "Compare search."} for n in range(1, 6)]}))
        n = keys.index(next(k for k in keys if str(k) == kwargs["project_id"])) + 1
        calls.append(n)
        if n == 2:
            return Result(tid, "{}", "completed")
        return Result(tid, json.dumps({
            "work": {"stage": "delivered", "subject": "Search mockup", "references": [2],
                     "relation": "same" if n == 4 else "extension", "difference": "Check focus"},
            "conclusion": "Check keyboard focus.", "verdict": "applicable", "applications": [{
                "kind": "implementation" if n == 3 else "workflow",
                "project": n, "primary": 2, "references": [], "excerpt": 1, "title": "Check focus",
                "practice": "A spec exists.", "change": "Check the keyboard path.",
                "effect": "Spot a lost cursor.", "test": "Open search and go back.", "caveat": "Mock only.",
            }]}), "completed")

    monkeypatch.setattr(model, "run_turn", turn)
    monkeypatch.setattr(model, "archive_inapplicable", archive)
    monkeypatch.setattr(model, "portfolio", portfolio)
    monkeypatch.setattr(model, "investigate", collect)

    def run():
        session = model.CodexResearch(lambda *_: nullcontext(), nullcontext, cached=cache.copy(),
                                      checkpoint=lambda tid, slot, body: cache.update({slot: body}))
        session.preferences = model.Preferences(second_opinion=True)
        _, drafts, _ = model.research(None, request, {}, codex=session)
        assert not session.investigations[str(keys[0])]["opinion"]["agrees"]
        assert [d.project_id for d in drafts] == [keys[0], keys[4]]
        for k in keys[1:4]:
            item = session.investigations[str(k)]
            assert item["invalid"] and item["verdict"] == "uncertain"
        assert session.investigations[str(keys[4])]["work"]["stage"] == "delivered"

    run()
    run()
    assert len(critiques) == 1
    assert calls == [1, 2, 3, 4, 5] and archived == list(map(str, keys[1:4]))
    spaces[keys[4]] = Workspace(str(keys[4]), tmp_path, frozenset(), (
        Observation(keys[4], "progress", "Chat", "Checking test results now."),))
    run()
    assert calls == [1, 2, 3, 4, 5, 5]
    hypothesis = "Compare filters instead."
    spaces[keys[4]] = Workspace(str(keys[4]), tmp_path, frozenset(), ())
    run()
    assert calls == [1, 2, 3, 4, 5, 5, 1, 5]


def test_completion_needs_local_proof_and_does_not_imply_release():
    import pytest

    from second_brain.analysis.extract import AnalysisInvalid
    from second_brain.project_materials import Observation
    from second_brain.telegram.local_research import WorkState, safe_summary, work_snapshot

    pid = uuid4()
    state = WorkState(subject="Prototype", stage="implemented", references=[1],
                      relation="same", difference=None)
    assert safe_summary("При переключении периода", "")
    for line in ("Unsupported growth 99%", r"C:\home\example\work", "ключ доступа", "token=value"):
        with pytest.raises(AnalysisInvalid):
            work_snapshot(state.model_copy(update={"subject": line}), pid, [
                Observation(pid, "code", "code", "Already done.")])
    for other in (None, uuid4()):
        with pytest.raises(AnalysisInvalid):
            work_snapshot(state, pid, [Observation(other, "global", "Rule", "Required.")])
    assert work_snapshot(state, pid, [
        Observation(pid, "agent", "Answer", "Deployed.")])["stage"] == "unknown"
    assert work_snapshot(state, pid, [
        Observation(pid, "deliverable", "Report", "File exists.")])["stage"] == "delivered"


def test_completed_choice_does_not_reopen_but_distinct_observability_survives():
    import pytest

    from second_brain.analysis.extract import (
        AnalysisInput,
        AnalysisInvalid,
        Fragment,
        ProjectContext,
    )
    from second_brain.project_materials import Observation
    from second_brain.relevance import completed_feedback, feedback
    from second_brain.telegram import local_research as model

    pid = uuid4()
    post = "Separate retrieval misses from evaluation failures."
    request = AnalysisInput("source", (Fragment(1, 0, post, message_number=1),),
                            (ProjectContext(pid, 1, "Atlas", "How?", None, ()),))
    context = [
        Observation(pid, "outcome", "Completed experiment", "Selected local retrieval and rejected the external engine."),
        Observation(pid, "code", "memory.py", "Record candidate selection but final context is not traced."),
    ]
    application = model.Action(project=1, kind="workflow", primary=2, references=[], excerpt=1,
                               title="Trace context selection", practice="Measure each retrieval stage.",
                               change="Trace the selected context.", effect="Locate lost evidence.",
                               test="Compare candidates and final context.", caveat="Measure on synthetic input.")
    resolution = model.ResearchResolution(subject="Retrieval engine evaluation",
                                          decision="Selected local retrieval and rejected the external engine.",
                                          references=[1], relation="same")
    report = model.Assessment(work=model.WorkState(subject="Retrieval engine evaluation", stage="concluded",
                                                    references=[1], relation="extension", difference="Trace context selection",
                                                    completed_research=resolution),
                              conclusion="Trace context selection.", verdict="applicable", applications=[application])
    work, drafts, _ = model.assess_output(report, request, pid, 1, context, post)
    assert not drafts and work["relation"] == "same" and work["stage"] == "concluded"
    entries = [{"work": work, "owner_decided": False}]
    assert completed_feedback(entries)[0]["decision"] == resolution.decision
    assert feedback(entries) == []

    followup = resolution.model_copy(update={"relation": "new_scope", "new_reason": "Final context is not traced.",
                                             "new_references": [2]})
    different = report.model_copy(update={"work": report.work.model_copy(update={"completed_research": followup})})
    work, drafts, _ = model.assess_output(different, request, pid, 1, context, post)
    assert len(drafts) == 1 and work["completed_research"]["relation"] == "new_scope"
    missing = followup.model_copy(update={"new_references": []})
    with pytest.raises(AnalysisInvalid):
        model.work_snapshot(report.work.model_copy(update={"completed_research": missing}), pid, context, post)
    repeated = followup.model_copy(update={"relation": "changed_conditions", "new_references": [1]})
    with pytest.raises(AnalysisInvalid):
        model.work_snapshot(report.work.model_copy(update={"completed_research": repeated}), pid, context, post)
    duplicate = Observation(pid, "docs", "Copy of result", context[0].text)
    duplicated = repeated.model_copy(update={"new_references": [3]})
    with pytest.raises(AnalysisInvalid):
        model.work_snapshot(report.work.model_copy(update={"completed_research": duplicated}),
                            pid, [*context, duplicate], post)
    unknown = resolution.model_copy(update={"relation": "unknown"})
    unresolved = report.model_copy(update={"work": report.work.model_copy(update={"completed_research": unknown})})
    with pytest.raises(AnalysisInvalid):
        model.assess_output(unresolved, request, pid, 1, context, post)
    with pytest.raises(AnalysisInvalid):
        model.work_snapshot(report.work, pid, [Observation(pid, "request", "Unfinished request", "Compare engines.")], post)
    with pytest.raises(AnalysisInvalid):
        model.work_snapshot(report.work, pid, [Observation(uuid4(), "outcome", "Other project", "Different outcome.")], post)


def test_completed_research_structured_output_requires_nullable_fields(monkeypatch):
    import json
    from contextlib import nullcontext

    from second_brain.codex_turns import Result
    from second_brain.telegram import local_research as model
    from second_brain.telegram.opportunities import Bundle

    received = []

    async def turn(config, **kwargs):
        schema = kwargs["schema"]
        work = schema["$defs"]["WorkState"]
        resolution = schema["$defs"]["ResearchResolution"]
        assert "completed_research" in work["required"]
        assert "default" not in work["properties"]["completed_research"]
        assert {"new_reason", "new_references"} <= set(resolution["required"])
        assert all("default" not in resolution["properties"][name] for name in ("new_reason", "new_references"))
        received.append(schema["title"])
        tid = str(uuid4())
        kwargs["on_start"](tid)
        answer = {"items": []} if schema["title"] == "Bundle" else {
            "trial": None, "work": {"subject": "Review retrieval", "stage": "unknown", "relation": "unknown",
                                    "references": [], "difference": None, "completed_research": None},
            "conclusion": "Evidence unavailable.", "verdict": "uncertain", "applications": [],
        }
        return Result(tid, json.dumps(answer), "completed")

    monkeypatch.setattr(model, "run_turn", turn)
    client = model.CodexResearch(lambda *_: nullcontext(), nullcontext)
    for schema in (model.Assessment, Bundle):
        model.codex_generate(schema, None, client, "Assess", {})
    assert received == ["Assessment", "Bundle"]


def test_distinct_turns_in_the_same_minute_keep_the_actual_match():
    from second_brain.project_materials import Observation
    from second_brain.work_memory import turn_label, work_rows

    pid, tid = uuid4(), str(uuid4())
    first, second = [turn_label(tid, {"id": str(n), "startedAt": 1710000000}) for n in (1, 2)]
    assert first != second
    rows = [Observation(pid, "progress", "Work · " + first, f"Other task {n}") for n in range(6)]
    rows.append(Observation(pid, "deliverable", "Done · " + second, "Keyboard prototype"))
    assert work_rows(tuple(rows), "Keyboard", 1) == [rows[-1]]


def test_older_work_is_recalled_without_reassigning_owner_choices():
    from second_brain.research_library import relevant_memory
    decisions = [{"id": str(i), "work": None} for i in range(12)]
    prior = {"id": "old", "work": {"subject": "Keyboard navigation"},
             "prior_revision": False, "proposal": "Restore focus"}
    recalled = relevant_memory([*decisions, prior], "Keyboard focus")
    assert recalled[:2] == decisions[:2] and recalled[2] == prior
    assert recalled[3:] == decisions[2:]


def test_opinion_cannot_outlive_the_assessment_it_reviewed():
    from contextlib import nullcontext

    from second_brain.telegram.local_research import CodexResearch
    client = CodexResearch(lambda *_: nullcontext(), nullcontext)
    client.cached = {"deep-app": {"binding": "", "thread": "latest"},
                     "opinion-app": {"binding": "", "archive": "archived"}}
    assert client.restored("opinion-app") is None
    client.cached["opinion-app"]["assessed_thread"] = "previous"
    assert client.restored("opinion-app") is None
    client.cached["opinion-app"]["assessed_thread"] = "latest"
    assert client.restored("opinion-app") is not None


def test_separate_checks_survive_a_broad_recheck_and_only_exact_choices_apply():
    from second_brain.research_library import recall, scenario_focus

    pid = uuid4()
    first = {"title": "Inspect totals", "benefit": "Inspect details", "check": "Return focus to row"}
    other = {**first, "check": "Return to top"}
    events = [{"repeat": False, "result": r, "revision": 1, "current_revision": 1,
               "anchor": 42, "edition": n, "verdict": "applicable" if r else "inapplicable",
               "conclusion": "Prototype exists.", "work": {"stage": "delivered", "subject": "Totals"}}
              for n, r in enumerate([first, other, first, None])]
    group = {"id": "family", "project_id": str(pid), "state": "inapplicable", "title": "Totals",
             "decisions": [{"anchor": 42, "edition": 1, "state": "implemented"}], "events": events}
    memory = recall([group])[pid]
    focus = scenario_focus(memory, 42, "Unrelated")
    assert [s["check"] for s in focus] == [first["check"]]
    assert len(memory[0]["scenarios"]) == 2
    assert not scenario_focus(memory, 88, "Unrelated")
    assert not scenario_focus(recall([]).get(pid, []), 42, "Totals")
    group["decisions"].append({"anchor": 42, "edition": 2, "state": "declined"})
    assert not scenario_focus(recall([group])[pid], 42, "Totals")


def test_in_progress_requires_evidence_of_live_work():
    from second_brain.project_materials import Observation
    from second_brain.telegram.local_research import WorkState, work_snapshot

    pid = uuid4()
    state = WorkState(subject="Totals", stage="in_progress", references=[1],
                      relation="same", difference=None)
    for kind in ("progress", "request", "agent", "active"):
        facts = [Observation(pid, kind, "Turn", "Checking totals.")]
        assert work_snapshot(state, pid, facts)["stage"] == ("in_progress" if kind == "active" else "unknown")


@pytest.mark.parametrize("revoke", ["queued", "sample", "latest", "active"])
def test_research_discards_revoked_work_signals(tmp_path, monkeypatch, codex_memory, revoke):
    from second_brain import work_memory
    from second_brain.codex_context import probe_rows

    tid, pid = str(uuid4()), uuid4()
    codex_memory(tid, tmp_path)
    monkeypatch.setattr(work_memory, "PROBE_SECONDS", 0)
    monkeypatch.setattr("time.time", lambda: 2000)
    turn = {"id": "current", "status": "inProgress" if revoke == "active" else "interrupted",
            "startedAt": 1900, "completedAt": None,
            "items": [{"type": "userMessage", "content": [{"type": "text", "text": "Check totals now."}]}]}
    calls = []

    async def rpc(method, params, _):
        if method == "thread/list":
            return {"data": [] if params["archived"] else [
                {"id": tid, "cwd": str(tmp_path), "source": "vscode", "updatedAt": 1999},
            ]}
        calls.append(method)
        if method == "thread/turns/list":
            if params["limit"] == 1 and revoke == "latest":
                codex_memory(tid, tmp_path, mode="disabled")
            return {"data": [turn]}
        count = calls.count("thread/items/list")
        if revoke == "active" or (revoke == "sample" and count == 2):
            codex_memory(tid, tmp_path, mode="disabled")
        return {"data": [{"turnId": "current", "completedAtMs": 1997000 + count * 1000,
                          "item": {"type": "agentMessage", "phase": "commentary", "text": "Check totals."}}]}

    probes = []
    assert not asyncio.run(history(rpc, tmp_path, pid, "bound", probes=probes))
    if revoke == "active":
        assert not probes
    else:
        [probe] = probes
        if revoke == "queued":
            codex_memory(tid, tmp_path, mode="disabled")
        assert not asyncio.run(probe_rows(rpc, probe))
    expected = ["thread/turns/list", "thread/items/list"]
    if revoke in {"sample", "latest"}:
        expected.append("thread/items/list")
    if revoke == "latest":
        expected.append("thread/turns/list")
    assert calls == expected


def test_interrupted_desktop_requires_forward_motion_in_same_unfinished_turn(tmp_path, monkeypatch, codex_memory):
    from second_brain import work_memory

    tid, pid = str(uuid4()), uuid4()
    codex_memory(tid, tmp_path)
    monkeypatch.setattr(work_memory, "PROBE_SECONDS", 0, raising=False)
    monkeypatch.setattr("time.time", lambda: 2000)
    turn = {"id": "current", "status": "interrupted", "startedAt": 1900, "completedAt": None,
            "items": [{"type": "userMessage", "content": [{"type": "text", "text": "Check totals now."}]}]}
    stamps = []
    final = {}

    async def rpc(method, params, _):
        if method == "thread/list":
            return {"data": [{"id": tid, "cwd": str(tmp_path), "source": "vscode", "updatedAt": 1999}]}
        if method == "thread/turns/list":
            return {"data": [{**turn, **(final if params["limit"] == 1 else {})}]}
        return {"data": [{"turnId": "current", "completedAtMs": stamps.pop(0),
                          "item": {"type": "commandExecution", "text": "never pass tool output"}}]}

    def detects(delta, **end):
        stamps[:] = [1998000, 1998000 + delta]
        final.clear()
        final.update(end)
        rows = asyncio.run(history(rpc, tmp_path, pid, "bound"))
        assert "never pass" not in str(rows)
        return any(r.kind == "active" for r in rows)

    assert detects(1000)
    assert not detects(0)
    assert not detects(1000, id="changed")
    assert not detects(1000, status="completed", completedAt=2000)
    assert not detects(1000, completedAt=1999)


def test_active_rows_survive_older_results_and_keep_project_and_turn_scope():
    from second_brain.project_materials import Observation
    from second_brain.telegram.local_research import current_activity
    from second_brain.work_memory import work_rows

    pid = uuid4()
    old = [Observation(pid, "deliverable", f"Done · {n}", f"Old keyboard report {n}") for n in range(14)]
    new = Observation(pid, "active", "Doing · current", "Check account access")
    assert new in work_rows((*old, new), "keyboard report", 6)
    context = [new, Observation(pid, "progress", "Note · previous", "Finished"),
               Observation(uuid4(), "active", "Doing · current", "Other work"),
               Observation(pid, "progress", "Note · current", "Checking")]
    assert current_activity(context, pid) == [{"requests": [{"ref": 1, "task": new.text}], "progress_refs": [4]}]


def test_scenario_review_cannot_use_other_projects_or_a_mockup_to_prove_coverage():
    import pytest

    from second_brain.analysis.extract import AnalysisInvalid
    from second_brain.project_materials import Observation
    from second_brain.telegram.local_research import ScenarioAssessment, reviewed_checks

    pid = uuid4()
    context = [Observation(pid, "deliverable", "Design", "Keyboard prototype"),
               Observation(uuid4(), "code", "Source", "Keyboard focus")]
    focus = [{"key": "return"}]
    report = ScenarioAssessment.model_validate({
        "work": {"stage": "unknown", "subject": "Search", "references": [], "relation": "same", "difference": None},
        "conclusion": "Review focus.", "verdict": "uncertain", "applications": [],
        "checks": [{"number": 1, "status": "covered", "finding": "Keyboard prototype.", "references": [1]}],
    })
    assert reviewed_checks(report, focus, pid, context, "")[0]["status"] == "unknown"
    report.checks[0].references = [2]
    with pytest.raises(AnalysisInvalid):
        reviewed_checks(report, focus, pid, context, "")
    report.checks = []
    with pytest.raises(AnalysisInvalid):
        reviewed_checks(report, focus, pid, context, "")


def test_recheck_routes_unresolved_check_even_when_router_omits_project(tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext

    from second_brain.analysis.extract import AnalysisInput, Fragment, ProjectContext
    from second_brain.codex_turns import Result
    from second_brain.project_materials import Observation
    from second_brain.telegram import local_research as model

    key = uuid4()
    request = AnalysisInput("source", (Fragment(1, 0, "Test the new search page.", message_number=1),),
                            (ProjectContext(key, 1, "Atlas", "How?", None, ()),))
    checks = [{"title": "Inspect results", "check": "Return focus to row", "state": "open",
               "prior_revision": False, "key": "row", "anchors": [42]}]
    memory = {key: [{"id": "test", "state": "inapplicable", "proposal": "Search prototype",
                     "reason": "", "return_condition": "", "scenarios": checks}]}
    archived, calls, cache = [], [], {}

    async def portfolio(*args):
        return {key: Workspace("workspace", tmp_path, frozenset(), ())}

    async def collect(*args, **kwargs):
        return [Observation(key, "spec", "Spec", "The search page exists.")]

    async def archive(config, result, project_id, root):
        archived.append(result.thread_id)
        return "archived"

    async def turn(config, **kwargs):
        tid = str(uuid4())
        kwargs["on_start"](tid)
        payload = json.loads(kwargs["prompt"].split("\n\n", 1)[1])
        calls.append(kwargs["schema"]["title"])
        if calls[-1] == "Routing":
            assert payload["catalog"][0]["open_checks"][0]["check"] == checks[0]["check"]
            return Result(tid, '{"candidates":[]}')
        assert calls[-1] == "ScenarioAssessment" and kwargs["project_id"] == "workspace"
        assert payload["open_checks"][0]["check"] == checks[0]["check"]
        assert bool(kwargs["title"]) != session.transient
        return Result(tid, json.dumps({
            "work": {"stage": "delivered", "subject": "Search", "references": [1],
                     "relation": "unknown", "difference": None},
            "conclusion": "Prototype only.", "applications": [], "verdict": "uncertain",
            "checks": [{"number": 1, "status": "unknown", "references": [1], "finding": "Focus unknown."}],
        }), "one")

    monkeypatch.setattr(model, "run_turn", turn)
    monkeypatch.setattr(model, "archive_inapplicable", archive)
    monkeypatch.setattr(model, "portfolio", portfolio)
    monkeypatch.setattr(model, "investigate", collect)
    for transient in (False, False, True, True):
        session = model.CodexResearch(lambda *_: nullcontext(), nullcontext, decisions=memory,
                                      checkpoint=lambda tid, slot, body: cache.update({slot: body}),
                                      recheck=True, anchor=42, cached=cache.copy(), transient=transient)
        model.research(None, request, {}, codex=session)
        assert bool(session.threads) != transient
        assert session.investigations[str(key)]["scenario_reviews"][0]["key"] == "row"
    assert calls == ["Routing", "ScenarioAssessment"] * 2
    assert len(archived) == 1


def test_live_continuation_preserves_the_prior_delivery_and_needs_the_exact_reference():
    import pytest

    from second_brain.analysis.extract import AnalysisInvalid
    from second_brain.project_materials import Observation
    from second_brain.telegram.local_research import LiveStep, WorkState, work_snapshot

    pid = uuid4()
    step = LiveStep(ref=2, action="Run the planned check", relation="continuation")
    work = WorkState(stage="delivered", subject="Verify export", references=[1],
                     relation="same", difference=None, activity=step)
    context = [Observation(pid, "docs", "Plan", "Verified plan."),
               Observation(pid, "active", "Current", "Run the planned export check.")]
    value = work_snapshot(work, pid, context)
    assert value["stage"] == "in_progress" and value["prior_stage"] == "delivered"
    step.relation = "other"
    assert work_snapshot(work, pid, context)["stage"] == "delivered"
    step.ref = 1
    with pytest.raises(AnalysisInvalid):
        work_snapshot(work, pid, context)


def test_older_choice_redaction_and_review_scope():
    from second_brain.research_library import recall
    from second_brain.telegram.local_research import compact_decision

    pid = uuid4()
    first = {"title": "Inspect totals", "benefit": "Group rows", "check": "Compare totals"}
    second = {**first, "benefit": "Separate rows"}
    events = [{"anchor": 4, "edition": i, "revision": 1, "current_revision": 1, "verdict": "applicable",
               "repeat": False, "result": result} for i, result in enumerate((first, second))]
    group = {"project_id": str(pid), "source": "same", "id": "first", "state": "open", "events": events,
             "decisions": [{"anchor": 4, "edition": 0, "state": "deferred", "reason": "passphrase: EXAMPLE_SYNTHETIC"}]}
    entry = recall([group])[pid][0]
    assert "EXAMPLE_SYNTHETIC" not in str(entry)
    assert compact_decision(entry)["decided_checks"][0]["action"] == "Group rows"
    review = {"status": "open", "finding": "Detail missing.", "key": entry["scenarios"][1]["key"]}
    follow = {**group, "id": "follow", "events": [{**events[0], "anchor": 5, "scenario_reviews": [review]}]}
    assert recall([group, follow])[pid][0]["scenarios"][1]["last_review"]["status"] == "open"
    assert "last_review" not in recall([group, {**follow, "source": "other"}])[pid][0]["scenarios"][1]


def test_expired_or_final_turn_cannot_prove_activity(tmp_path, codex_memory):
    import time
    from unittest.mock import AsyncMock

    for updated, extra in ((1, []), (int(time.time()), [{"type": "agentMessage", "phase": "final_answer"}])):
        tid = str(uuid4())
        codex_memory(tid, tmp_path)
        rpc = AsyncMock(side_effect=[
            {"data": [{"id": tid, "source": "cli", "cwd": str(tmp_path), "updatedAt": updated}]},
            {"data": []},  # No archived thread in this case.
            {"data": [{"status": "inProgress", "id": "old", "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": "Please verify totals."}]}, *extra]}]},
        ])
        assert not asyncio.run(history(rpc, tmp_path, uuid4(), "bound"))
