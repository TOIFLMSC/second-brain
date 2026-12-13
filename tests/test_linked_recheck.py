from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_analysis import (
    BODY,
    QUOTE,
    LinkedFixtureProvider,
    draft,
    enqueue,
    process,
    seed_projects,
    stored_idea,
)
from test_analysis_fetch import fixture_text, public_dns
from test_ocr_analysis import OCRFixture, OCRProvider, ocr_runtime, step, upload_ocr
from test_reader import FEED, apply, event, register

from second_brain.analysis import recheck
from second_brain.analysis.budget import AnalysisBudget
from second_brain.analysis.extract import AnalysisOutput, Quote
from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.provider import ProviderResult
from second_brain.analysis.recheck import (
    RecheckRuntime,
    claim_recheck,
    recheck_lease,
    run_recheck_once,
)
from second_brain.capture_models import Job
from second_brain.db import Owner, Project
from second_brain.decision_models import Idea, LinkedObservation, LinkedRecheck
from second_brain.jobs import LINKED_ANALYSIS
from second_brain.revoke import checked_journal
from second_brain.telegram.coverage import VerifiedRange


class OlderDocumentFetcher(DocumentFetcher):
    async def _fetch(self, requested, allowed, deadline, scanner=None, network=None, pdf_allowed=None):
        found = await super()._fetch(requested, allowed, deadline, scanner, network, pdf_allowed)
        if found is None:
            return None
        return replace(found, fetched_at=found.fetched_at - timedelta(hours=2))


def fetcher(serve, *, initial=False):
    kind = OlderDocumentFetcher if initial else DocumentFetcher
    return kind(frozenset({"docs.example.test"}), resolver=public_dns, transport=httpx.MockTransport(serve))


def runtime_context(context, serve):
    client, _, engine, envelope = context
    runtime = RecheckRuntime(frozenset({UUID(envelope["source_id"])}), fetcher(serve), timedelta(hours=1))
    return sessionmaker(bind=engine, expire_on_commit=False), client.app.state.settings.revocations, runtime


def set_due(factory):
    with factory.begin() as db:
        db.scalars(select(LinkedRecheck)).one().next_due = datetime.now(UTC) - timedelta(seconds=1)


def test_scheduled_recheck_uses_cadence_and_background_budget(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/article")
    assert process(capture_context, LinkedFixtureProvider(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    page = BODY
    calls = []

    def serve(request):
        calls.append(request.url.path)
        return fixture_text(page) if page is not None else httpx.Response(503)

    factory, config, runtime = runtime_context(capture_context, serve)
    assert not run_recheck_once(factory, config, replace(runtime, sources=frozenset({uuid4()})))
    assert not calls
    idea_url = f"/ideas/{stored_idea(capture_context)}"
    original = client.get(f"{idea_url}/documents/1?version=1").json()
    assert run_recheck_once(factory, config, runtime)
    assert not run_recheck_once(factory, config, runtime)
    with Session(engine) as db:
        state = db.scalars(select(LinkedRecheck)).one()
        assert state.outcome == "unchanged" and state.next_due - state.last_checked_at == timedelta(hours=1)
        assert state.lease_key is None

    page = None
    set_due(factory)
    assert run_recheck_once(factory, config, runtime)
    assert client.get(idea_url).json()["missing_evidence"] is None
    assert not run_recheck_once(factory, config, runtime)
    with Session(engine) as db:
        state = db.scalars(select(LinkedRecheck)).one()
        assert state.outcome == "unavailable" and state.next_due - state.last_checked_at == timedelta(minutes=30)
        assert db.scalar(select(Job.id).where(Job.stage == LINKED_ANALYSIS)) is None

    page = BODY + " Автоматически замеченное дополнение."
    set_due(factory)
    assert run_recheck_once(factory, config, runtime)
    assert calls == ["/article", "/article", "/article"]
    assert client.get(idea_url).json()["missing_evidence"]
    assert client.get(f"{idea_url}/documents/1?version=1").json() == original
    provider = LinkedFixtureProvider()
    assert process(capture_context, provider, limit=60, fetcher=runtime.fetcher)
    assert not provider.calls
    with Session(engine) as db:
        job = db.scalars(select(Job).where(Job.stage == LINKED_ANALYSIS)).one()
        assert job.last_error == "analysis_budget"
        assert db.scalars(select(LinkedObservation)).one().background

    page = BODY + " Перепроверено вручную."
    client.app.state.document_fetcher = runtime.fetcher
    checked = client.post(f"{idea_url}/recheck-documents?version=1", headers=headers)
    assert checked.status_code == 200 and checked.json()[0]["status"] == "changed", checked.text
    assert process(capture_context, provider, limit=60, fetcher=runtime.fetcher)
    assert len(provider.calls) == 1
    assert client.get(idea_url).json()["version"] == 2
    assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
    with Session(engine) as db:
        assert db.scalar(select(LinkedRecheck)) is None and db.scalar(select(LinkedObservation)) is None


def test_scheduled_recheck_keeps_a_concurrent_owner_observation(capture_context):
    client, headers, engine, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/article")
    assert process(capture_context, LinkedFixtureProvider(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    idea = stored_idea(capture_context)
    manual = BODY + " Подтверждено ручной проверкой."
    client.app.state.document_fetcher = fetcher(lambda _: fixture_text(manual))

    def serve(_):
        response = client.post(f"/ideas/{idea}/recheck-documents?version=1", headers=headers)
        assert response.status_code == 200 and response.json()[0]["status"] == "changed", response.text
        return fixture_text(BODY + " Ответ фонового запроса пришёл позже.")

    factory, config, runtime = runtime_context(capture_context, serve)
    assert run_recheck_once(factory, config, runtime)
    with Session(engine) as db:
        observation = db.scalars(select(LinkedObservation)).one()
        assert observation.text == manual and observation.generation == 1
        job = db.scalars(select(Job).where(Job.stage == LINKED_ANALYSIS)).one()
        assert job.generation == 1 and not observation.background
        assert db.scalars(select(LinkedRecheck.outcome)).one() == "conflict"


def test_scheduled_and_manual_changes_on_one_revision_keep_separate_budgets(capture_context):
    client, headers, engine, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/first https://other.example.test/second")

    class ByProject(LinkedFixtureProvider):
        def analyze(self, request):
            self.calls.append([item.snapshot.requested_url.rsplit("/", 1)[-1] for item in request.documents])
            proposals = []
            for document in request.documents:
                name = ("Напоминания" if document.snapshot.requested_url.endswith("/first")
                        else "Инвентаризация")
                project = next(project for project in request.projects if project.name == name)
                proposals.append(draft(project).model_copy(update={
                    "evidence": [Quote(fragment=document.fragments[0].number, quote=QUOTE)],
                }))
            return ProviderResult(AnalysisOutput(proposals=proposals), "fixture-model", 35)

    hosts = frozenset({"docs.example.test", "other.example.test"})
    initial = OlderDocumentFetcher(hosts, resolver=public_dns,
                                   transport=httpx.MockTransport(lambda _: fixture_text(BODY)))
    assert process(capture_context, ByProject(), fetcher=initial)
    with Session(engine) as db:
        manual_idea = db.scalars(select(Idea.id).join(Project, Project.id == Idea.project_id)
                                .where(Project.name == "Инвентаризация")).one()
    factory, config, automatic = runtime_context(capture_context, lambda _: fixture_text(BODY + " Фоновое изменение."))
    assert run_recheck_once(factory, config, automatic)
    assert not run_recheck_once(factory, config, automatic)
    client.app.state.document_fetcher = DocumentFetcher(
        hosts, resolver=public_dns, transport=httpx.MockTransport(lambda _: fixture_text(BODY + " Ручное изменение.")),
    )
    checked = client.post(f"/ideas/{manual_idea}/recheck-documents?version=1", headers=headers)
    assert checked.status_code == 200 and checked.json()[0]["status"] == "changed", checked.text
    provider = ByProject()
    assert process(capture_context, provider, limit=100, fetcher=initial)
    with Session(engine) as db:
        usage = db.scalars(select(AnalysisBudget)).one()
        assert usage.total == 35 and usage.background == 0
    assert process(capture_context, provider, limit=100, fetcher=initial)
    assert provider.calls == [["second"], ["first"]]
    with Session(engine) as db:
        usage = db.scalars(select(AnalysisBudget)).one()
        assert usage.total == 70 and usage.background == 35
        assert db.scalars(select(LinkedRecheck.requested_url)).all() == ["https://docs.example.test/first"]


@pytest.mark.parametrize("concurrent", [False, True])
def test_scheduled_recheck_compares_current_citations_after_ocr_revision(capture_context, concurrent):
    client, _, engine, _ = capture_context
    seed_projects(capture_context)
    capture = enqueue(capture_context, body="https://docs.example.test/article")
    assert process(capture_context, LinkedFixtureProvider(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    client.app.state.ocr_engine = OCRFixture()
    upload_ocr(capture_context, capture)
    current_page = BODY + " Данные из нового снимка со страницы."

    class OCRAndLink(OCRProvider):
        def analyze(self, request):
            result = super().analyze(request)
            proposal, = result.output.proposals
            linked = Quote(fragment=request.documents[0].fragments[0].number, quote=QUOTE)
            return replace(result, output=AnalysisOutput(proposals=[
                proposal.model_copy(update={"evidence": [*proposal.evidence, linked]}),
            ]))

    revised = fetcher(lambda _: fixture_text(current_page), initial=True)
    ocr = replace(ocr_runtime(capture_context, OCRAndLink()), fetcher=revised)
    if not concurrent:
        assert step(capture_context, ocr)

    def serve(_):
        if concurrent:
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(step, capture_context, ocr).result(timeout=5)
            return fixture_text(BODY)
        return fixture_text(current_page)

    idea = stored_idea(capture_context)
    factory, config, runtime = runtime_context(capture_context, serve)
    assert run_recheck_once(factory, config, runtime)
    proposal = client.get(f"/ideas/{idea}").json()
    assert proposal["version"] == 2 and proposal["missing_evidence"] is None
    with Session(engine) as db:
        assert db.scalar(select(LinkedObservation)) is None
        assert db.scalars(select(LinkedRecheck.outcome)).one() == ("conflict" if concurrent else "unchanged")


def test_revoking_source_during_scheduled_claim_discards_the_candidate(capture_context, monkeypatch):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/article")
    assert process(capture_context, LinkedFixtureProvider(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    lock_source = recheck.try_lock_source

    def revoke_before_lock(db, workspace_id, source_id):
        assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
        return lock_source(db, workspace_id, source_id)

    monkeypatch.setattr(recheck, "try_lock_source", revoke_before_lock)
    factory, config, runtime = runtime_context(capture_context, lambda _: pytest.fail("No network call expected"))
    assert not run_recheck_once(factory, config, runtime)
    with Session(engine) as db:
        assert db.scalar(select(LinkedRecheck)) is None


def test_scheduled_claims_each_citation_and_fences_expired_lease(capture_context):
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/first https://docs.example.test/second")

    class TwoPages(LinkedFixtureProvider):
        def analyze(self, request):
            proposal = draft(request.projects[0]).model_copy(update={
                "evidence": [Quote(fragment=document.fragments[0].number, quote=QUOTE)
                             for document in request.documents],
            })
            return ProviderResult(AnalysisOutput(proposals=[proposal]), "fixture-model", 35)

    assert process(capture_context, TwoPages(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    calls = []

    def serve(request):
        calls.append(request.url.path)
        return fixture_text(BODY)

    factory, config, runtime = runtime_context(capture_context, serve)

    def claim():
        with factory.begin() as db:
            workspace = db.scalars(select(Owner.workspace_id)).one()
            _, snapshot = checked_journal(db, config, workspace)
            return claim_recheck(db, workspace, snapshot, runtime, now=datetime.now(UTC))

    first, second = claim(), claim()
    assert first and second and first.requested_url != second.requested_url and claim() is None
    with factory.begin() as db:
        db.get_one(LinkedRecheck, first.key).lease_until = datetime.now(UTC) - timedelta(seconds=1)
    recovered = claim()
    assert recovered and recovered.key == first.key and recovered.token != first.token
    recheck_lease(factory, config, runtime, first)
    assert calls == []
    recheck_lease(factory, config, runtime, recovered)
    recheck_lease(factory, config, runtime, second)
    assert sorted(calls) == ["/first", "/second"]
    assert claim() is None


def test_scheduled_recheck_respects_telegram_pause_across_fetch_and_queued_analysis(capture_context):
    client, headers, engine, _ = capture_context
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    body = "https://docs.example.test/article"
    assert apply(capture_context, source, FEED, (event(text=body),), VerifiedRange(10, 12)).accepted == 1
    assert process(capture_context, LinkedFixtureProvider(), fetcher=fetcher(lambda _: fixture_text(BODY), initial=True))
    toggle_during_fetch = True
    calls = []

    def pause(paused, generation):
        response = client.post(f"/sources/{source[1]}/pause", headers=headers, json={
            "paused": paused, "generation": generation,
        })
        assert response.status_code == 200 and response.json()["generation"] == generation + 1

    def serve(_):
        calls.append("fetch")
        if toggle_during_fetch:
            pause(True, 3)
            pause(False, 4)
        return fixture_text(BODY + " Изменение страницы.")

    factory, config, runtime = runtime_context(capture_context, serve)
    runtime = replace(runtime, sources=frozenset({source[1]}))
    pause(True, 1)
    assert not run_recheck_once(factory, config, runtime)
    assert calls == []
    pause(False, 2)
    assert run_recheck_once(factory, config, runtime)
    with Session(engine) as db:
        assert db.scalars(select(LinkedRecheck.outcome)).one() == "ineligible"
        assert db.scalar(select(LinkedObservation)) is None

    toggle_during_fetch = False
    set_due(factory)
    assert run_recheck_once(factory, config, runtime)
    pause(True, 5)
    provider = LinkedFixtureProvider()
    assert process(capture_context, provider, fetcher=runtime.fetcher)
    assert not provider.calls
    pause(False, 6)
    with Session(engine) as db, db.begin():
        job = db.scalars(select(Job).where(Job.stage == LINKED_ANALYSIS)).one()
        assert job.last_error == "linked_source_paused"
        job.available_at = datetime.now(UTC)
    assert process(capture_context, provider, fetcher=runtime.fetcher)
    assert len(provider.calls) == 1 and calls == ["fetch", "fetch"]


def test_scheduled_rechecks_require_explicit_sources_and_hosts(monkeypatch):
    monkeypatch.delenv("SECOND_BRAIN_DOCUMENT_HOSTS", raising=False)
    monkeypatch.delenv("SECOND_BRAIN_LINKED_RECHECK_SOURCES", raising=False)
    with pytest.raises(ValueError, match="DOCUMENT_HOSTS"):
        RecheckRuntime.from_env()
    monkeypatch.setenv("SECOND_BRAIN_DOCUMENT_HOSTS", "docs.example.test")
    with pytest.raises(ValueError, match="source IDs"):
        RecheckRuntime.from_env()
    monkeypatch.setenv("SECOND_BRAIN_LINKED_RECHECK_SOURCES", str(uuid4()))
    monkeypatch.setenv("SECOND_BRAIN_LINKED_RECHECK_INTERVAL_MINUTES", "1")
    with pytest.raises(ValueError, match="15 minutes"):
        RecheckRuntime.from_env()
