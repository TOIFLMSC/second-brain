from uuid import uuid4

import pytest

from second_brain.analysis.extract import (
    AnalysisInput,
    AnalysisInvalid,
    AnalysisOutput,
    Fragment,
    ProjectContext,
    ProposalDraft,
    Quote,
    verify_output,
)
from second_brain.analysis.redaction import redacted
from second_brain.codex_context import fragments
from second_brain.project_materials import Observation, clean, materials
from second_brain.project_research import safe_excerpt
from second_brain.telegram.local_research import (
    ScenarioAssessment,
    reviewed_checks,
    safe_summary,
    search_terms,
)
from second_brain.telegram.topic_analysis import verified_results


@pytest.mark.parametrize("text", [
    "Ожидаемая оценка в ключе. Нужна повторная проверка.",
    "Ключевой сценарий — переключение периода.",
    "После истечения сессии покажите экран входа.",
    "Проверить стоимость токенов и контекстное окно.",
    "OAuth token rotation should not have downtime.",
    "Session timeout must display a warning.",
    "Session is active.",
    "The token is valid.",
    "Проверить приватность и восстановление пароля.",
    "const keyboardShortcut = true;",
])
def test_descriptions_survive_across_research(text):
    assert safe_summary(text, "") and safe_excerpt(text)
    assert clean(text) == text
    assert " ".join(fragments({"type": "agentMessage", "text": text})) == text


@pytest.mark.parametrize("value", [
    "passphrase: synthetic", "API_KEY = 'synthetic value'", "пароль: synthetic",
    "ключ доступа = synthetic", "Authorization: Basic synthetic", "session_id=synthetic",
    "секрет = synthetic", "токен: synthetic", "pwd is synthetic", "Bearer synthetic",
    "cookie: synthetic", "ключ: synthetic", "token\n= synthetic",
    "Токен бота: synthetic", "Пароль от сервиса: synthetic", "Ключ API: synthetic",
    "DB_SECRET_KEY=synthetic", "Cookie: sid=alpha; auth=synthetic",
    'TOKEN: str = "synthetic"', 'password = (\n "synthetic"\n)',
    "Пароль от сервиса — synthetic1234!", "Токен бота — synthetic4abc",
    "My API token is synthetic1234!",
])
def test_credentials_stay_private(value):
    text = f"Example {value}\nEnd"
    masked = redacted(text)
    assert "synthetic" not in masked and len(masked) == len(text)
    assert masked.splitlines()[-1] == "End"
    assert not safe_summary(value, "") and not safe_excerpt(value)
    assert not fragments({"type": "agentMessage", "text": text})


def test_sensitive_scenario_does_not_cancel_other_scenarios():
    pid = uuid4()
    report = ScenarioAssessment.model_validate({
        "work": {"subject": "Draft", "stage": "unknown", "relation": "unknown",
                 "references": [], "difference": None},
        "conclusion": "Review", "applications": [], "verdict": "uncertain",
        "checks": [{"number": i, "status": "open", "references": [1], "finding": text}
                   for i, text in enumerate(["пароль: synthetic", "Оценка есть в ключе."], 1)],
    })
    args = ([{"key": "a"}, {"key": "b"}], pid, [Observation(pid, "docs", "Guide", "Example")], "")
    rows = reviewed_checks(report, *args)
    assert [r["status"] for r in rows] == ["unknown", "open"]
    assert "synthetic" not in str(rows) and rows[1]["finding"] == "Оценка есть в ключе."
    report.checks[0].finding = "Extra 34%"
    with pytest.raises(AnalysisInvalid):
        reviewed_checks(report, *args)
    report.checks[0].finding = "token=synthetic"
    report.checks[0].references = [999]
    with pytest.raises(AnalysisInvalid):
        reviewed_checks(report, *args)


def test_preserve_only_independently_verified_siblings():
    projects = tuple(ProjectContext(uuid4(), 1, name, "Question", None, ()) for name in ("A", "B"))
    phrase = "Inspect the printed versions."
    request = AnalysisInput("", (Fragment(1, 0, phrase, message_number=1),), projects)
    drafts = [ProposalDraft(project_id=p.id, project_revision=1, title=p.name,
                            check="Review", benefit="Clear", uncertainty="Unknown",
                            counterargument="Cost", missing_evidence=None,
                            evidence=[Quote(fragment=1, quote=phrase)]) for p in projects]
    drafts[0].check = "token=synthetic"
    output = AnalysisOutput(proposals=drafts)
    for order in (drafts, drafts[::-1]):
        output.proposals = order
        result = verified_results(request, output, (7,), (7,), {})
        assert [p["project"] for p in result] == ["B"] and "synthetic" not in str(result)
    with pytest.raises(AnalysisInvalid):
        verified_results(request, AnalysisOutput(proposals=drafts[:1]), (7,), (7,), {})


def test_code_with_session_and_token_vocabulary(tmp_path):
    root = tmp_path.resolve()
    for file in ("test_session_lifecycle.py", "test_tokens_usage_chart.ts", "token_store.py", "session_data.py"):
        (root / file).write_text("function showUsageChart() { return usage; }")
    labels = [row.label for row in materials(root, uuid4(), "showUsageChart usage")]
    assert any("test_session_lifecycle.py" in label for label in labels)
    assert any("test_tokens_usage_chart.ts" in label for label in labels)
    assert not any("token_store" in label or "session_data" in label for label in labels)


def test_session_parameter_does_not_hide_method_body(tmp_path):
    root = tmp_path.resolve()
    (root / "db.py").write_text("def run(session: Session):\n    if session is None:\n        raise DatabaseOffline")
    assert "DatabaseOffline" in str(materials(root, uuid4(), "DatabaseOffline"))


@pytest.mark.parametrize("value", ["token=synthetic", "https://example.invalid", r"C:\private\synthetic",
                                   "(/srv/hidden/alpha)"])
def test_protected_content_cannot_return_via_quote_or_check(value):
    project = ProjectContext(uuid4(), 1, "Example", "Question", None, ())
    text = "Useful statement. " + value
    request = AnalysisInput("", (Fragment(1, 0, text, message_number=1),), (project,))
    for check, quote in (("Review", value), (value, "Useful statement.")):
        proposal = ProposalDraft(project_id=project.id, project_revision=1, title="Draft", check=check,
                                 benefit="Clear", uncertainty="Unknown", counterargument="Cost",
                                 missing_evidence=None, evidence=[Quote(fragment=1, quote=quote)])
        output = AnalysisOutput(proposals=[proposal])
        with pytest.raises(AnalysisInvalid):
            verified_results(request, output, (7,), (7,), {})
        if not value.startswith("https:"):
            with pytest.raises(AnalysisInvalid):
                verify_output(request, output)


def test_value_only_quote_from_split_credential_is_not_evidence():
    project = ProjectContext(uuid4(), 1, "Example", "Question", None, ())
    request = AnalysisInput("", (Fragment(1, 0, "token="), Fragment(2, 6, "synthetic")), (project,))
    proposal = ProposalDraft(project_id=project.id, project_revision=1, title="Draft", check="Review",
                             benefit="Clear", uncertainty="Unknown", counterargument="Cost",
                             missing_evidence=None, evidence=[Quote(fragment=2, quote="synthetic")])
    with pytest.raises(AnalysisInvalid, match="redacted span"):
        verify_output(request, AnalysisOutput(proposals=[proposal]))



def test_module_hints_only_keep_identifiers():
    assert search_terms(["AGENTS.md", "feature.py", "task", "https://docs.example/path", "token=synthetic",
                         "example.md?p=synthetic", r"C:\private\example.py"], "Review") == ["AGENTS", "feature", "task"]
