from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from second_brain.analysis.fetch import FetchedDocument
from second_brain.codex_projects import CodexDiscovery
from second_brain.codex_turns import Result
from second_brain.telegram import local_research as local
from second_brain.telegram.catalog import PrivateHistoryMessage, TextMark
from second_brain.telegram.references import public_target, references


def test_scoped_links_do_not_leak_the_parent_or_private_urls():
    class Reader:
        hosts = frozenset({"help.example", "docs.example"})

        def collect_urls(self, options, allowed):
            assert allowed()
            assert options[0] == "https://docs.example/lesson"
            return [FetchedDocument(options[0], options[0], "text/plain", datetime.now(UTC), "Public note")]

    def item(n, text):
        return PrivateHistoryMessage(id=n, occurred_at=datetime.now(UTC), origin="https://t.me/test/1",
                                     body=text, forwarded=True, reply_to=None, reply_origin=None)

    source = item(2, "See https://docs.example/lesson. https://t.me/c/456/78")
    source.marks = [TextMark(start=0, end=3, kind="link", href="https://docs.example/lesson")]
    rows = references([item(1, "https://help.example/"), source], (2,), lambda: True, Reader())
    assert [r["status"] for r in rows] == ["read", "blocked"]
    assert rows[0]["messages"] == [2] and rows[0]["excerpt"] == "Public note"
    assert "456" not in str({k: v for k, v in rows[1].items() if k != "key"})
    for target in ("https://localhost/a", "https://127.0.0.1/", "https://t.me/+secret",
                   "https://help.example/?secret=test", "https://user@docs.example/"):
        assert public_target(target) is None


def test_hybrid_route_uses_distinct_inputs_and_resumes_both_passes(monkeypatch):
    config = CodexDiscovery(Path("dummy"), Path("sample"), {})
    client = local.CodexResearch(lambda *_: nullcontext(), nullcontext, hybrid=True)
    client.checkpoint = lambda tid, slot, data: client.cached.update({slot: data})
    seen = []

    def run(cls, _config, _codex, _instruction, data):
        rows = data["catalog"]
        seen.append([row["project"] for row in rows])
        assert ("brief" in rows[0]) == (len(seen) == 1)
        assert ("context" in rows[0]) == (len(seen) == 2)
        return cls(candidates=[local.Hypothesis(
            project=rows[0]["project"], terms=["compare", "change", "task"], hypothesis="Сравнить два режима",
            repeat=None, kind="direct")]), Result(str(uuid4()), "")

    monkeypatch.setattr(local, "codex_generate", run)
    rows = [{"project": n, "brief": {}, "context": [], "decisions": []} for n in (1, 2, 3)]
    for _ in range(2):
        assert [h.project for h in local.route(config, client, {"post": "sample"}, rows)] == [1, 2]
    assert seen == [[1, 2, 3], [2, 3]]
    assert len(client.cached) == 2


def test_url_only_post_can_be_routed_without_misattributing_the_link(monkeypatch):
    from second_brain.telegram import publication
    from second_brain.telegram.topic_analysis import build_request

    item = PrivateHistoryMessage(id=5, occurred_at=datetime.now(UTC), origin="https://t.me/test/5",
                                 body="https://outside.example/guide", forwarded=False, reply_to=None, reply_origin=None)
    monkeypatch.delenv("SECOND_BRAIN_DOCUMENT_HOSTS", raising=False)
    blocked = references([item], (5,), lambda: True)
    assert blocked[0]["status"] == "blocked" and "host" not in blocked[0]
    notes = publication.evidence({"observations": [], "references": [
        {"reference": 1, "messages": [5], "status": "read", "finding": "Compare the same input in both versions."}
    ]})
    request = build_request([item], (), focus_from=1, observations=notes)
    assert isinstance(request.fragments[-1].sample, publication.ReferenceLabel)
    assert any("Compare the same" in excerpt for _, excerpt in local.excerpts(request).values())


def test_visual_followup_preserves_baseline_and_asks_an_independent_critic(monkeypatch):
    config = CodexDiscovery(Path("dummy"), Path("sample"), {})
    client = local.CodexResearch(lambda *_: nullcontext(), nullcontext, hybrid=True)
    info = {"title": "Показать остаток", "brief": {"trial": {
        "kind": "concept", "scenario": "Остаток", "rows": [{"before": "Лимит", "after": "Остаток", "hint": None}]
    }}}
    calls = []

    def run(cls, _config, _codex, _instruction, data):
        calls.append(cls)
        if cls is local.MockRevision:
            reply = cls(rows=[local.Row(before="Лимит", after="Доступно\nсейчас", hint=None)])
        else:
            assert "criticism" not in data
            assert data["mockup"]["trial"]["rows"][0]["after"] == "Доступно сейчас"
            reply = cls(agrees=True, comment="Текущий остаток\n\nобозначен однозначно.")
        return reply, Result(str(uuid4()), "")

    monkeypatch.setattr(local, "codex_generate", run)
    opinion = local.Opinion(agrees=False, comment="Неясно, когда измерен остаток.")
    assert local.refine_visual(config, client, info, opinion, "").agrees
    assert info["design_review"]["revised"]["comment"] == "Текущий остаток обозначен однозначно."
    assert calls == [local.MockRevision, local.Opinion]

def test_card_brief_keeps_grounded_context_and_existing_trial(monkeypatch):
    # No extra model call is needed to explain the application in human terms.
    from types import SimpleNamespace

    app = SimpleNamespace(primary=1, references=[2], practice="Поиск ищет нужное воспоминание (ref 1).",
                          change="Добавить отдельно итог поиска", effect="Видно, был ли поиск успешным")
    report = SimpleNamespace(applications=[app], trial=None)
    monkeypatch.setattr(local, "try_trial", lambda *_: {"kind": "concept"})
    brief = local.card_brief(report, uuid4(), [], "")
    assert brief["context"] == "Поиск ищет нужное воспоминание."
    assert brief["effect"] == app.effect and brief["trial"] == {"kind": "concept"}
    app.practice = "Неизвестное число 56789"
    assert "context" not in local.card_brief(report, uuid4(), [], "")
