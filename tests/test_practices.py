from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

from second_brain import relevance
from second_brain.analysis.extract import AnalysisInvalid
from second_brain.telegram import local_research as local
from second_brain.telegram import opportunities as op
from second_brain.telegram import practices


def client():
    return local.CodexResearch(lambda *_: nullcontext(), nullcontext, hybrid=True, transient=True)


def test_only_verbatim_practices_survive():
    row = practices.Practice(document=1, quote="lab control example", action="Проверить отказ",
                             when="При повторе", check="Сравнить результаты")
    items = practices.Practices(items=[row, row, row.model_copy(update={"document": 2}),
                                       row.model_copy(update={"quote": "invented text"})])
    action, = practices.grounded(items, [{"path": "first", "text": "A lab control example."}])
    assert action["path"] == "first" and "quote" not in action and action["action"] == row.action


def test_transfer_search_keeps_distinct_actions_for_one_project_and_practice(monkeypatch):
    one = op.Match(project=1, practice=1, hypothesis="Сравнить запуск с кешем", gain="quality",
                   terms=["cache", "launch", "compare"])
    other = one.model_copy(update={"hypothesis": "Повторить сбой на пустом вводе"})
    monkeypatch.setattr(op, "plan_page", lambda *a, **k: [] if k else [one, other, one])
    assert len(op.match(None, client(), [], [{"key": "one", "action": "Проверить"}], {})) == 2


def test_invalid_optional_trial_does_not_discard_siblings():
    unit = {"work": {"subject": "Старт", "stage": "unknown", "relation": "unknown",
                     "references": [], "difference": None}, "conclusion": "Нет достаточных оснований.",
            "verdict": "uncertain", "applications": [], "trial": None, "probe": None}
    completed = op.Bundle.model_validate({"items": [dict(unit, number=1), dict(unit, number=2, trial={}),
                                                    dict(unit, number=3, work={})]})
    assert [u.number for u in completed.items] == [1, 2] and completed.items[-1].trial is None


def test_recheck_is_strict_but_unlinked_manual_projects_do_not_block(monkeypatch):
    a, b = uuid4(), uuid4()
    request = SimpleNamespace(projects=[SimpleNamespace(id=a), SimpleNamespace(id=b)], source_text=lambda: "")
    observed = []

    async def portfolio(config, links, scope):
        observed.append(scope)
        return {k: object() for k in scope if k == a}

    monkeypatch.setattr(local, "portfolio", portfolio)
    monkeypatch.setattr(op, "briefs", lambda *args: [])
    assert op.run(None, client(), request, {}, [], (), (), (a,)) == []
    assert op.run(None, client(), request, {}, [], (), ()) == []
    with pytest.raises(AnalysisInvalid):
        op.run(None, client(), request, {}, [], (), (), (b,))
    assert observed == [{a}, {a, b}, {b}]


def test_blind_controls_mask_expected_and_count_each_arm(monkeypatch):
    calls = []

    def compare(cls, cfg, codex, instruction, data):
        row, = data["tasks"]
        assert set(row) == {"number", "rule", "task", "examples"}
        assert row["examples"] == ["normal", "error"]
        calls.append(row["rule"])
        return op.Answers(items=[op.Answer(number=0, choices=["A", "B" if row["rule"] == "new" else "A"])]), None

    monkeypatch.setattr(local, "codex_generate", compare)
    info = {"probe": {"task": "Choose", "before": "old", "after": "new", "cases": [
        {"example": "normal", "expected": "A"}, {"example": "error", "expected": "B"}]}, "experiment": {}}
    op.controls(None, client(), [{"idea_id": "ff", "info": info, "result": {"title": "Check"}}])
    assert calls == ["new", "old"]
    assert info["experiment"] == {"kind": "blind_control", "before": 1, "after": 2, "total": 2}


def test_independent_threshold_per_action_not_project(monkeypatch):
    pid = str(uuid4())
    result = {"project_id": pid, "project": "Map", "title": "Measure", "benefit": "Check",
              "uncertainty": "None", "check": "Time"}
    base = {"source": True, "project": True, "kind": "blind_control", "total": 2}
    rows = [{"project_id": pid, "result": result, "idea_id": str(n),
             "info": {"verdict": "applicable", "verification": {"excerpt": "x"},
                      "work": {"difference": "new"}, "experiment": dict(base, before=1, after=n)}} for n in (1, 2)]
    ratings = [relevance.Rating(project=n, level="review", title="Test", reason="Check",
                                trigger="When available") for n in (2, 1)]
    monkeypatch.setattr(relevance, "evaluate", lambda *args: ratings)
    assert op.finish(None, client(), rows) == [result]
    assert rows[0]["info"]["prospective"] and not rows[1]["info"]["prospective"]
    assert "verification" not in op.export(rows)[0]["info"]


def test_shortlist_paginates_with_project_metadata(monkeypatch):
    catalog = [{"project": i, "name": "App", "goal": "", "question": "", "decisions": ["x"*4000]}
               for i in range(50)]
    matches = [{"project": i, "practice": {"action": "Check"}, "hypothesis": "Test", "gain": "quality"}
               for i in range(50)]
    sizes = []

    def compare(cls, cfg, codex, instruction, data):
        sizes.append(len(str(data)))
        return op.Shortlist(numbers=[r["number"] for r in data["candidates"]]), None

    monkeypatch.setattr(local, "codex_generate", compare)
    assert op.screen(None, client(), catalog, matches) == matches
    assert len(sizes) > 1 and max(sizes) < 155000
