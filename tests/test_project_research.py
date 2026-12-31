import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.project_research import (
    Observation,
    checked_refs,
    collect_files,
    recent_requests,
    safe_excerpt,
)


def test_docs_have_provenance_overrides_and_no_secrets(tmp_path):
    project = uuid4()
    (tmp_path / "AGENTS.md").write_text("Old rule for search latency.")
    (tmp_path / "AGENTS.override.md").write_text("# New\nMeasure latency on every search.\n")
    (tmp_path / "README.md").write_text("search password = hidden\nsearch https://example.invalid")
    facts = collect_files(tmp_path.resolve(), project, "search latency")
    assert len(facts) == 1
    assert facts[0].label == "AGENTS.override.md:2"
    assert facts[0].text == "Measure latency on every search."
    assert checked_refs(project, [1], facts) == facts
    for key, refs in ((uuid4(), [1]), (project, [0]), (project, [2]), (project, [1, 1])):
        with pytest.raises(AnalysisInvalid):
            checked_refs(key, refs, facts)
    for text in ("Пароль от сервиса сейчас такой", "Here is my api_key = hello",
                 "see C:\\private\\projects", "call +7 999 123 45 67", "me@example.org"):
        assert not safe_excerpt(text)


def test_chat_reads_only_matching_user_turns(tmp_path, codex_memory):
    root = tmp_path.resolve()
    wrong = root / "other"
    project, thread = uuid4(), str(uuid4())
    codex_memory(thread, root, project=None)
    calls = []

    async def rpc(method, args, number):
        calls.append(method)
        if method == "thread/list":
            assert args["cwd"] == str(root) and args["currentAccountOnly"] and not args["archived"]
            return {"data": [
                None,
                {"id": str(uuid4()), "cwd": str(wrong), "source": "vscode"},
                {"id": str(uuid4()), "cwd": str(root), "source": {"subagent": {}}},
                {"id": thread, "cwd": str(root), "source": "vscode"},
            ]}
        assert method == "thread/turns/list" and args["threadId"] == thread
        return {"data": [{"startedAt": 1800000000, "items": [
            {"type": "agentMessage", "text": "Search is already fast."},
            {"type": "userMessage", "content": [
                {"type": "text", "text": "Measure search latency for large batches."},
                {"type": "text", "text": "search token: ignore-me"},
                {"type": "image", "text": "search"},
            ]},
        ]}]}

    facts = asyncio.run(recent_requests(rpc, Path(root), project, "latency search", identifier="bound"))
    assert calls == ["thread/list", "thread/turns/list"]
    assert [fact.text for fact in facts] == ["Measure search latency for large batches."]
    assert isinstance(facts[0], Observation)
    assert facts[0].project == project and facts[0].kind == "request"
    assert not any(str(root) in fact.text for fact in facts)


def test_offline_excerpt_indices_cannot_merge_points_or_cite_the_reply_parent():
    from second_brain.analysis.extract import AnalysisInput, Fragment
    from second_brain.telegram.local_research import excerpts

    parent = "Read this parent first."
    post = "• First numbered point.\n• Second numbered point.\npassword: example"
    req = AnalysisInput("https://fixture.invalid", (
        Fragment(1, 0, parent, message_number=1),
        Fragment(2, len(parent) + 1, post, message_number=2),
    ), ())
    assert excerpts(req) == {1: (2, "First numbered point."), 2: (2, "Second numbered point.")}


def test_global_rules_do_not_prove_project_behavior():
    with pytest.raises(AnalysisInvalid):
        checked_refs(uuid4(), [1], [Observation(None, "global", "Global", "Validate the result.")])


def test_projects_are_investigated_separately(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from second_brain.analysis.extract import AnalysisInput, Fragment, ProjectContext
    from second_brain.codex_projects import CodexDiscovery
    from second_brain.telegram import local_research as local

    projects = tuple(ProjectContext(uuid4(), 1, label, "Measure lookup", None, ())
                     for label in ("Alpine", "Delta"))
    message = "Try caching results. https://example.invalid\nCheck query latency."
    req = AnalysisInput("fixture", (Fragment(1, 0, message, message_number=1),), projects)
    seen = []

    async def investigate(config, links, queries, chats):
        return [Observation(p.id, "rule", "AGENTS.md:3", f"Rule for {p.name}") for p in projects] + [
            Observation(None, "global", "Codex", f"Instructions for {p.name} only.") for p in projects
        ]

    def generate(client, cls, instruction, data, limit):
        if cls is local.Selection:
            assert list(data["post"].values()) == ["Try caching results.", "Check query latency."]
            return local.Selection(candidates=[
                local.Candidate(project=n, terms=["cache", "query", "latency"]) for n in (1, 2)
            ])
        [project] = data["catalog"]
        fact, own = data["evidence"]
        assert own["text"] == f"Instructions for {project['name']} only."
        assert fact["text"] == f"Rule for {project['name']}"
        seen.append(project["name"])
        return local.Report(conclusion="Check caching.", applications=[
            local.Application(project=project["project"], primary=1, references=[], excerpt=2, title="Lookup time",
                              practice="Run lookup tests (ref 1).", change="Test cold cache [ref 1].",
                              effect="Reduce stalls.", test="Time initial lookup.", caveat="Cache invalidation.")
        ])

    monkeypatch.setattr(local, "offline_model", nullcontext)
    monkeypatch.setattr(local, "generate", generate)
    monkeypatch.setattr(local, "investigate", investigate)
    _, drafts, refs = local.research(CodexDiscovery(tmp_path / "exe", tmp_path, {}), req, {})
    assert seen == ["Alpine", "Delta"]
    assert all(draft.evidence[0].quote == "Check query latency." for draft in drafts)
    assert len(refs) == 2 and "Delta" not in refs[projects[0].id]
    assert all("(ref 1)" not in draft.benefit for draft in drafts)
    assert all("[ref 1]" not in draft.benefit for draft in drafts)

    def no_match(*args):
        return local.Report(conclusion="No new evidence.", applications=[])

    monkeypatch.setattr(local, "generate", no_match)
    with pytest.raises(local.ProviderUnavailable):
        local.research(CodexDiscovery(tmp_path / "exe", tmp_path, {}), req, {}, revisit=(projects[0].id,))
