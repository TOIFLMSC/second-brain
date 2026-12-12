import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from test_analysis_fetch import fixture_text, public_dns

from second_brain.analysis import processor
from second_brain.analysis.budget import AnalysisBudget, reserve
from second_brain.analysis.extract import (
    AnalysisInput,
    AnalysisInvalid,
    AnalysisOutput,
    ProjectContext,
    ProposalDraft,
    Quote,
    source_fragments,
    verify_output,
)
from second_brain.analysis.fetch import DocumentFetcher, FetchedDocument
from second_brain.analysis.provider import (
    AnalysisRuntime,
    OpenAIProvider,
    ProviderResult,
    ProviderUnavailable,
)
from second_brain.capture_models import Job
from second_brain.db import Owner
from second_brain.decision_models import Idea, ProposalDocument, ProposalFragment
from second_brain.worker import run_once

BODY = "Синтетический выпуск восстанавливает 12 напоминаний после импорта. Проверка календаря пока отсутствует."
QUOTE = "восстанавливает 12 напоминаний после импорта"


def draft(project):
    return ProposalDraft(
        project_id=project.id,
        project_revision=project.revision,
        title="Проверить импорт напоминаний",
        benefit="Импорт может вернуть 12 напоминаний.",
        counterargument="Могут потеряться исключения из расписания.",
        check="Восстановить тестовый набор и сравнить исключения с исходным.",
        uncertainty="Поведение календаря пока не проверено.",
        missing_evidence=None,
        evidence=[Quote(fragment=1, quote=QUOTE)],
    )


class FixtureProvider:
    name = "fixture"

    def __init__(self, action=None):
        self.calls = []
        self.action = action

    def estimate(self, request):
        return 50

    def analyze(self, request):
        self.calls.append(request)
        if self.action is not None:
            self.action()
        project = next(project for project in request.projects if project.name == "Напоминания")
        return ProviderResult(AnalysisOutput(proposals=[draft(project)]), "fixture-model", 35)


class LinkedFixtureProvider(FixtureProvider):
    def analyze(self, request):
        self.calls.append(request)
        project = next(project for project in request.projects if project.name == "Напоминания")
        document, = request.documents
        proposal = draft(project).model_copy(update={
            "evidence": [Quote(fragment=document.fragments[0].number, quote=QUOTE)],
        })
        return ProviderResult(AnalysisOutput(proposals=[proposal]), "fixture-model", 35)


def input_fixture(body=BODY):
    project = ProjectContext(uuid4(), 1, "Напоминания", "Сохраняются ли исключения?", None, ())
    return AnalysisInput("https://example.test/record", source_fragments(body), (project,))


@pytest.mark.parametrize("defect", [
    "false_quote", "fake_link", "bare_link", "unsupported_number", "unknown_project", "stale_project",
])
def test_unbacked_analysis_is_rejected(defect):
    request = input_fixture()
    proposal = draft(request.projects[0])
    changes = {
        "false_quote": {"evidence": [Quote(fragment=1, quote="восстанавливает 13 напоминаний")]},
        "fake_link": {"check": "Проверить на https://example.test/unverified"},
        "bare_link": {"check": "Проверить на unsupported.test/import"},
        "unsupported_number": {"benefit": "Импорт вернёт 112 напоминаний."},
        "unknown_project": {"project_id": uuid4()},
        "stale_project": {"project_revision": 2},
    }
    with pytest.raises(AnalysisInvalid):
        verify_output(request, AnalysisOutput(proposals=[proposal.model_copy(update=changes[defect])]))


def test_grounded_fragment_keeps_unicode_offsets_and_rejects_ambiguous_quote():
    request = input_fixture("📎 " + BODY)
    result, = verify_output(request, AnalysisOutput(proposals=[draft(request.projects[0])]))
    fragment, = result.fragments
    assert ("📎 " + BODY)[fragment.start:fragment.end] == fragment.quote == QUOTE
    repeated = replace(request, fragments=source_fragments(BODY + "\n" + BODY))
    with pytest.raises(AnalysisInvalid):
        verify_output(repeated, AnalysisOutput(proposals=[draft(request.projects[0])]))


@pytest.mark.parametrize(("body", "quote"), [
    (BODY.replace("12", "112"), "12 напоминаний после импорта"),
    (BODY + " Детали https://example.test/actual.", "Детали https://example.test"),
    (" " * 1599 + "112 напоминаний после импорта", "12 напоминаний после импорта"),
])
def test_quote_cannot_cut_a_number_or_url_even_across_fragments(body, quote):
    request = input_fixture(body)
    fragment_id = next(item.number for item in request.fragments if quote in item.text)
    proposed = draft(request.projects[0]).model_copy(update={"evidence": [Quote(fragment=fragment_id, quote=quote)]})
    with pytest.raises(AnalysisInvalid, match="cuts through"):
        verify_output(request, AnalysisOutput(proposals=[proposed]))


@pytest.mark.parametrize("separator", [" ", "\u00a0", "\u202f"])
def test_grouped_thousands_are_one_quantity(separator):
    source_quote = QUOTE.replace("12", f"12{separator}000")
    request = input_fixture(BODY.replace(QUOTE, source_quote))
    changed = draft(request.projects[0]).model_copy(update={"evidence": [Quote(fragment=1, quote=source_quote)]})
    with pytest.raises(AnalysisInvalid, match="Unsupported quantity"):
        verify_output(request, AnalysisOutput(proposals=[changed]))


def test_hosted_request_uses_structured_output_without_tools_or_redirects():
    request = input_fixture()

    def transport(call):
        assert call.url == "https://api.openai.com/v1/responses"
        payload = json.loads(call.content)
        assert payload["store"] is False and payload["tools"] == []
        assert payload["text"]["format"]["strict"] is True
        assert QUOTE in payload["input"]
        return httpx.Response(200, json={
            "status": "completed", "model": "fixture-openai", "usage": {"total_tokens": 70},
            "output": [{
                "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": AnalysisOutput(
                    proposals=[draft(request.projects[0])],
                ).model_dump_json()}],
            }],
        })

    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(transport))
    result = provider.analyze(request)
    assert result.used_tokens == 70 and result.model == "fixture-openai"
    assert len(verify_output(request, result.output)) == 1


@pytest.mark.parametrize("status", [307, 429, 500])
def test_hosted_provider_never_follows_a_redirect_or_prints_provider_error(status):
    requests = []

    def transport(call):
        requests.append(call.url)
        return httpx.Response(status, headers={"Location": "http://127.0.0.1/ignored"},
                              text="Sensitive synthetic error body")

    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(transport))
    with pytest.raises(ProviderUnavailable, match="Analysis provider unavailable"):
        provider.analyze(input_fixture())
    assert len(requests) == 1


def test_hosted_payload_omits_origin_and_masks_links_and_credentials():
    request = input_fixture(
        BODY + ' https://example.test/invite?signature=synthetic-link. bearer synthetic-bearer '
        'https://[::1]/private?sig=synthetic-ip https://example.test/a(b)/?sig=synthetic-parenthesis '
        'example.test?sig=synthetic-bare {"api_key":"synthetic-json"} '
        'Authorization: Basic synthetic-basic password="multiple synthetic-words"'
    )
    project = replace(request.projects[0], constraints=("Использовать https://example.test/private#synthetic-tag",))
    request = replace(request, origin="https://example.test/note?token=synthetic-origin", projects=(project,))
    provider = OpenAIProvider("synthetic-value", "fixture-openai")
    payload = provider.payload(request).decode()
    assert QUOTE in payload
    for private in (
        "example.test", "synthetic-link", "synthetic-bearer", "synthetic-tag", "synthetic-origin",
        "synthetic-ip", "synthetic-parenthesis", "synthetic-bare", "synthetic-json", "synthetic-basic", "synthetic-words",
    ):
        assert private not in payload
    with pytest.raises(ValueError, match="explicit daily budget"):
        AnalysisRuntime(provider)


@pytest.mark.parametrize("body", [b"9" * 4400, b"[" * 1500 + b"]" * 1500, b"\xff"])
def test_hosted_provider_rejects_malformed_response_without_leaking_bytes(body):
    provider = OpenAIProvider(
        "synthetic-value", "fixture-openai",
        transport=httpx.MockTransport(lambda call: httpx.Response(200, content=body)),
    )
    with pytest.raises(AnalysisInvalid, match="Invalid provider response"):
        provider.analyze(input_fixture())


def seed_projects(context):
    client, headers, _, _ = context
    for name in ("Напоминания", "Инвентаризация"):
        created = client.post("/projects", headers=headers, json={
            "name": name, "question": "Что проверить на следующем тесте?", "constraints": ["Локальные данные"],
        })
        assert created.status_code == 201, created.text
        confirmed = client.post(f"/projects/{created.json()['id']}/confirm", headers=headers)
        assert confirmed.status_code == 201, confirmed.text


def enqueue(context, *, operation="analyze", source_order=1, body=BODY):
    client, headers, _, envelope = context
    result = client.post("/captures", headers=headers, json={
        **envelope, "operation": operation, "source_order": source_order,
        "delivery_key": f"analysis-{source_order}", "note": body if operation == "analyze" else None,
    })
    assert result.status_code == 201, result.text
    return result.json()["capture_id"]


def process(context, provider, *, limit=None, hosted_sources=None, fetcher=None):
    client, _, engine, _ = context
    return run_once(sessionmaker(bind=engine, expire_on_commit=False), client.app.state.settings.revocations,
                    analysis=AnalysisRuntime(provider, limit, hosted_sources, fetcher))


def stored_idea(context):
    with Session(context[2]) as db:
        return db.scalars(select(Idea.id)).one()


def test_linked_quote_is_checked_against_its_own_document_and_payload_is_redacted():
    note = input_fixture("Фиктивная заметка с отдельной ссылкой.")
    now = datetime.now(UTC)
    source = "https://docs.example.test/first"
    redaction_fixture = "https://example.test/other?token=synthetic-secret"
    request = note.with_documents((
        FetchedDocument(source, source, "text/plain", now, "📎 " + BODY + " " + redaction_fixture),
        FetchedDocument(source + "-alt", source + "-alt", "text/plain", now, "📎 " + BODY),
    ))
    proposal = draft(note.projects[0]).model_copy(update={
        "evidence": [Quote(fragment=2, quote=QUOTE), Quote(fragment=3, quote=QUOTE)],
    })
    result, = verify_output(request, AnalysisOutput(proposals=[proposal]))
    assert [fragment.document for fragment in result.fragments] == [1, 2]
    assert result.fragments[0].start == result.fragments[1].start
    for fragment, document in zip(result.fragments, request.documents, strict=True):
        assert document.snapshot.text[fragment.start:fragment.end] == QUOTE
    conflicting = proposal.model_copy(update={"evidence": [Quote(fragment=1, quote=QUOTE)]})
    with pytest.raises(AnalysisInvalid, match="exact span"):
        verify_output(request, AnalysisOutput(proposals=[conflicting]))
    payload = OpenAIProvider("synthetic-value", "fixture-openai").payload(request).decode()
    assert "example.test" not in payload and "synthetic-secret" not in payload


def test_worker_serves_linked_snapshot_to_owner_and_removes_it_on_revocation(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    source = "https://docs.example.test/source"
    enqueue(capture_context, body=f"Фиктивная заметка. [{source}]")
    fetches = []

    def serve(call):
        fetches.append(call.url.path)
        return fixture_text("📎 " + BODY)

    fetcher = DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns, transport=httpx.MockTransport(serve),
    )

    provider = LinkedFixtureProvider()
    assert process(capture_context, provider, fetcher=fetcher)
    assert fetches == ["/source"] and len(provider.calls) == 1
    idea = stored_idea(capture_context)
    response = client.get(f"/ideas/{idea}")
    assert response.status_code == 200
    fragment, = response.json()["fragments"]
    link = f"/ideas/{idea}/documents/{fragment['document_ordinal']}?version=1"
    response = client.get(link)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    snapshot = response.json()
    assert snapshot["final_url"] == source
    assert snapshot["text"][fragment["start"]:fragment["end"]] == fragment["quote"] == QUOTE
    assert snapshot["digest"] == provider.calls[0].documents[0].snapshot.digest
    assert client.get(link.replace("version=1", "version=2")).status_code == 404
    with TestClient(client.app, base_url="http://127.0.0.1") as guest:
        assert guest.get(link).status_code == 401
    assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
    assert client.get(link).status_code == 404
    with Session(engine) as db:
        assert list(db.scalars(select(ProposalDocument))) == []
        assert list(db.scalars(select(ProposalFragment))) == []


def test_worker_keeps_inline_analysis_when_linked_documents_do_not_fit_budget(capture_context):
    seed_projects(capture_context)
    enqueue(capture_context, body=BODY + " https://docs.example.test/source")
    fetches = []

    def serve(call):
        fetches.append(call.url.path)
        return fixture_text(BODY)

    fetcher = DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns, transport=httpx.MockTransport(serve),
    )

    class SizedProvider(FixtureProvider):
        def estimate(self, request):
            return 500 if request.documents else 50

    provider = SizedProvider()
    assert process(capture_context, provider, limit=100, fetcher=fetcher)
    assert fetches == ["/source"]
    request, = provider.calls
    assert not request.documents
    enqueue(capture_context, source_order=2, body=BODY + " Дополнение https://docs.example.test/new")
    assert process(capture_context, provider, limit=40, fetcher=fetcher)
    assert fetches == ["/source"] and len(provider.calls) == 1


def test_worker_stops_before_provider_if_revocation_arrives_during_document_fetch(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=BODY + " https://docs.example.test/source")
    fetches = []

    def serve(call):
        fetches.append(call.url.path)
        assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
        return fixture_text(BODY)

    fetcher = DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns, transport=httpx.MockTransport(serve),
    )
    provider = FixtureProvider()
    assert process(capture_context, provider, fetcher=fetcher)
    assert fetches == ["/source"] and not provider.calls
    with Session(engine) as db:
        assert list(db.scalars(select(ProposalDocument))) == []
        assert list(db.scalars(select(Idea))) == []


def test_worker_publishes_grounded_proposal_on_normal_path_and_revocation_erases_fragments(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    capture = enqueue(capture_context)
    assert client.post("/testing/proposals", headers=headers, json={"capture_id": capture}).status_code == 404
    provider = FixtureProvider()
    assert process(capture_context, provider)
    assert {project.name for project in provider.calls[0].projects} == {"Напоминания", "Инвентаризация"}
    assert not process(capture_context, provider)
    idea = stored_idea(capture_context)
    result = client.get(f"/ideas/{idea}").json()
    assert result["project_name"] == "Напоминания" and result["synthetic"]
    assert result["analysis_provider"] == "fixture" and result["analysis_schema"] == "text-grounding-v1"
    assert result["counterargument"] and result["uncertainty"]
    fragment, = result["fragments"]
    assert BODY[fragment["start"]:fragment["end"]] == fragment["quote"] == QUOTE
    assert any(item["kind"] == "idea" for item in client.get("/inbox").json()["items"])

    source_id = envelope["source_id"]
    assert client.post(f"/sources/{source_id}/revoke", headers=headers).status_code == 200
    assert client.get(f"/ideas/{idea}").status_code == 404
    with Session(engine) as db:
        assert list(db.scalars(select(ProposalFragment))) == []
        assert list(db.scalars(select(Idea.id))) == [idea]


def test_approved_hosted_source_uses_wire_contract_through_the_worker(capture_context):
    client, _, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    calls = []

    def transport(call):
        body = json.loads(call.content)
        document = json.loads(body["input"])
        calls.append(document)
        project = next(project for project in document["projects"] if project["name"] == "Напоминания")
        target = ProjectContext(
            UUID(project["id"]), project["revision"], project["name"], project["question"], None, (),
        )
        return httpx.Response(200, json={
            "status": "completed", "model": "fixture-openai", "usage": {"total_tokens": 88},
            "output": [{
                "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": AnalysisOutput(
                    proposals=[draft(target)],
                ).model_dump_json()}],
            }],
        })

    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(transport))
    assert process(capture_context, provider, limit=50_000, hosted_sources=frozenset({UUID(envelope["source_id"])}))
    document, = calls
    assert "origin" not in document and document["fragments"][0]["text"] == BODY
    proposal = client.get(f"/ideas/{stored_idea(capture_context)}").json()
    assert proposal["analysis_provider"] == "openai" and not proposal["synthetic"]
    with Session(engine) as db:
        usage = db.scalars(select(AnalysisBudget)).one()
        assert usage.total == 88


def test_new_relevant_evidence_updates_the_same_idea_without_duplicate_editions(capture_context):
    client, _, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    provider = FixtureProvider()
    assert process(capture_context, provider)
    idea = stored_idea(capture_context)
    enqueue(capture_context, source_order=2, body=BODY + " Синтетическая поправка к заметке.")
    assert process(capture_context, provider)
    assert not process(capture_context, provider)
    assert stored_idea(capture_context) == idea
    assert client.get(f"/ideas/{idea}").json()["version"] == 2
    assert client.get(f"/ideas/{idea}?version=1").json()["version"] == 1


def test_intervening_material_change_avoids_publishing_an_obsolete_copy(capture_context):
    seed_projects(capture_context)
    enqueue(capture_context)
    enqueue(capture_context, source_order=2, body=BODY.replace("12", "13"))
    enqueue(capture_context, source_order=3)
    provider = FixtureProvider()
    for _ in range(3):
        assert process(capture_context, provider)
    assert len(provider.calls) == 1
    seed = capture_context[0].get(f"/ideas/{stored_idea(capture_context)}").json()
    assert seed["version"] == 1


def test_identical_late_capture_does_not_make_second_provider_call(capture_context):
    seed_projects(capture_context)
    enqueue(capture_context, source_order=3)
    enqueue(capture_context)
    provider = FixtureProvider()
    assert process(capture_context, provider)
    assert process(capture_context, provider)
    assert not process(capture_context, provider)
    assert len(provider.calls) == 1
    result = capture_context[0].get(f"/ideas/{stored_idea(capture_context)}").json()
    assert result["version"] == 1


def test_analyzed_proposal_is_historical_after_source_changes(capture_context):
    client, headers, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    assert process(capture_context, FixtureProvider())
    idea = stored_idea(capture_context)
    original = client.get(f"/ideas/{idea}").json()
    action = {
        "proposal_id": original["proposal_id"], "expected_version": 1, "action_key": str(uuid4()),
        "reason": "Сначала проверить импорт.", "return_condition": "Готов проверочный набор.",
    }
    saved = client.post("/decisions", headers=headers, json=action)
    assert saved.status_code == 201
    enqueue(capture_context, source_order=2, body="Синтетическое примечание об отзыве функции.")
    details = client.get(f"/ideas/{idea}").json()
    assert details["missing_evidence"] and details["fragments"][0]["quote"] == QUOTE
    assert not any(row["kind"] == "idea" for row in client.get("/inbox").json()["items"])
    retry = client.post("/decisions", headers=headers, json=action)
    assert retry.status_code == 200 and retry.json() == saved.json()
    decision = client.post("/decisions", headers=headers, json={**action, "action_key": str(uuid4())})
    assert decision.status_code == 409 and decision.json()["detail"]["code"] == "stale_evidence"


@pytest.mark.parametrize("change_during_call", ["revoked", "expired_lease", "archived_project"])
def test_result_is_discarded_when_authority_changes_during_provider_call(capture_context, change_during_call):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)

    def changed():
        if change_during_call == "revoked":
            assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
        elif change_during_call == "expired_lease":
            with Session(engine) as db, db.begin():
                db.execute(update(Job).values(lease_until=datetime.now(UTC) - timedelta(seconds=1)))
        else:
            project = next(item for item in client.get("/projects").json() if item["name"] == "Напоминания")
            assert client.post(f"/projects/{project['id']}/archive", headers=headers).status_code == 200

    provider = FixtureProvider(changed)
    assert process(capture_context, provider) and len(provider.calls) == 1
    with Session(engine) as db:
        assert list(db.scalars(select(Idea))) == []
        assert list(db.scalars(select(ProposalFragment))) == []
        if change_during_call == "archived_project":
            row = db.scalars(select(Job)).one()
            assert row.state == "ready" and row.last_error == "project_changed"


def test_daily_budget_rejects_before_provider_and_refunds_job_attempt(capture_context):
    _, _, engine, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    provider = FixtureProvider()
    assert process(capture_context, provider, limit=20)
    assert not provider.calls
    with Session(engine) as db:
        job = db.scalars(select(Job)).one()
        assert (job.state, job.last_error, job.attempts) == ("ready", "analysis_budget", 0)


def test_daily_budget_reserves_last_fifth_for_manual_work(capture_context):
    _, _, engine, _ = capture_context
    with Session(engine) as db, db.begin():
        workspace = db.scalars(select(Owner.workspace_id)).one()
        day = datetime.now(UTC).date()
        reserved = reserve(db, workspace, day, tokens=80, limit=100, background=True)
        assert reserved is not None and reserved.warn
        assert reserve(db, workspace, day, tokens=1, limit=100, background=True) is None
        assert reserve(db, workspace, day, tokens=20, limit=100, background=False) is not None
        assert reserve(db, workspace, day, tokens=1, limit=100, background=False) is None
        usage = db.get(AnalysisBudget, (workspace, day))
        assert usage is not None and (usage.total, usage.background) == (100, 80)


def test_provider_usage_replaces_estimate_and_unknown_usage_keeps_reservation(capture_context):
    _, _, engine, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    assert process(capture_context, FixtureProvider(), limit=100)
    enqueue(capture_context, source_order=2, body=BODY + " Дополнение.")

    def failed():
        raise ProviderUnavailable("Synthetic transport failure")

    assert process(capture_context, FixtureProvider(failed), limit=100)
    with Session(engine) as db:
        usage = db.scalars(select(AnalysisBudget)).one()
        assert (usage.total, usage.background) == (85, 0)
        jobs = {row.state: row for row in db.scalars(select(Job))}
        assert jobs["ready"].last_error == "transient_error" and jobs["ready"].attempts == 1


def test_lost_lease_before_submission_releases_budget_and_skips_provider(capture_context, monkeypatch):
    _, _, engine, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    checks = iter((True, False))
    monkeypatch.setattr(processor, "owns_lease", lambda db, lease: next(checks))
    provider = FixtureProvider()
    assert process(capture_context, provider, limit=100)
    assert not provider.calls
    with Session(engine) as db:
        usage = db.scalars(select(AnalysisBudget)).one()
        assert usage.total == usage.background == 0


def test_reference_and_unselected_hosted_source_never_reach_provider(capture_context):
    seed_projects(capture_context)
    provider = FixtureProvider()
    enqueue(capture_context, operation="reference")
    assert not process(capture_context, provider)
    enqueue(capture_context, source_order=2)
    assert process(capture_context, provider, hosted_sources=frozenset({uuid4()}))
    assert not provider.calls
