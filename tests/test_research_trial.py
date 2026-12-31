from uuid import uuid4

import pytest

from second_brain.project_materials import Observation
from second_brain.research_trial import benchmark
from second_brain.telegram.local_research import Assessment, try_trial


def assessment(kind="screen", evidence="return <Search />"):
    return Assessment.model_validate({
        "work": {"subject": "Search", "stage": "unknown", "relation": "different",
                 "references": [], "difference": "Compare two results"},
        "applications": [{"primary": 1, "project": 1, "excerpt": 1, "references": [], "kind": "implementation",
                          "title": "Lookup", "practice": "Look up data.", "change": "Change search.",
                          "effect": "Find values.", "test": "Compare sets.", "caveat": "Check memory."}],
        "conclusion": "Investigate search.", "verdict": "applicable",
        "trial": {"kind": kind, "ref": 1, "evidence": evidence, "scenario": "Search",
                  "rows": [{"before": "Search", "after": "Search", "hint": "Archive"}] if kind in ("screen", "concept") else []},
    })


@pytest.mark.parametrize("kind", ["lookup", "deduplicate", "membership"])
def test_synthetic_trials(kind):
    pid = uuid4()
    sample = {"membership": "key in records", "lookup": "next((v for k, v in records if k == key), None)",
              "deduplicate": "if key not in unique: unique.append(key)"}[kind]
    trial = try_trial(assessment(kind, sample), pid, [Observation(pid, "code", "query.py", sample)], "")
    assert trial and trial["measurement"]["runs"] == 9
    assert all(trial["measurement"][field] > 0 for field in ("before_us", "after_us"))
    assert sample not in str(trial)


def test_reject_fabricated_unsafe_or_foreign_material():
    pid = uuid4()
    report = assessment()
    context = [Observation(pid, "code", "view.tsx", "return <Search />")]
    assert try_trial(report, pid, context, "")
    assert not try_trial(report, uuid4(), context, "")
    assert not try_trial(report, pid, [Observation(pid, "code", "view.tsx", "missing")], "")
    assert report.trial
    report.trial.rows[0].hint = "Faster by 900%"
    assert not try_trial(report, pid, context, "")
    report.trial.rows[0].hint = None
    assert not try_trial(report, pid, context, "")
    with pytest.raises(ValueError):
        benchmark("shell")


@pytest.mark.parametrize("kind", ["screen", "lookup", "membership", "deduplicate"])
def test_unrelated_citation_never_generates_trial(kind):
    pid = uuid4()
    sample = "return darkmode"
    assert not try_trial(assessment(kind, sample), pid, [Observation(pid, "code", "theme.py", sample)], "")

def test_design_comparison_cites_requirement_without_claiming_current_ui():
    pid = uuid4()
    quote = "Display the project under the title"
    report = assessment("concept", quote)
    result = try_trial(report, pid, [Observation(pid, "spec", "mock.md", quote)], "")
    assert result and result["requirement"] == quote and "measurement" not in result
    assert not try_trial(report, pid, [Observation(pid, "spec", "mock.md", "Unrelated.")], "")
    assert not try_trial(report, pid, [Observation(pid, "code", "mock.ts", quote)], "")


@pytest.mark.parametrize(("kind", "sample"), [
    ("lookup", "sum(x for x in values if x == target)"),
    ("lookup", "next((k for k, v in records if k == key), None)"),
    ("lookup", "next((v for k, v in records if v == key), None)"),
    ("membership", 'needle in "search text"'),
    ("membership", "key in set(records)"),
    ("membership", "key in {item for item in records}"),
    ("screen", "def doSearch(): return True"),
    ("deduplicate", "if key not in previous: current.append(key)"),
])
def test_reject_wrong_baseline(kind, sample):
    pid = uuid4()
    assert not try_trial(assessment(kind, sample), pid, [Observation(pid, "code", "search.py", sample)], "")
