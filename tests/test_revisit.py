import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_analysis import FixtureProvider, draft, enqueue, process, seed_projects, stored_idea
from test_analysis_fetch import fixture_text, public_dns
from test_inbox import fixture_admin
from test_ocr_analysis import OCRFixture, ocr_runtime, step, upload_ocr

from second_brain.analysis.extract import AnalysisOutput, ProjectContext, Quote
from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.ocr import Recognition
from second_brain.analysis.provider import OpenAIProvider, ProviderResult
from second_brain.capture_models import Grant

INITIAL = "Синтетический выпуск пока сохраняет только названия."
CONDITION = "Экспорт включает исключения из расписания"
REASON = "Личная синтетическая причина с непубличным контекстом."


def proposal_for(project, quote):
    return draft(project).model_copy(update={
        "title": "Проверить синтетический импорт",
        "benefit": "Сопоставить импорт со свойствами примера.",
        "evidence": [Quote(fragment=1, quote=quote)],
    })


class QuotingProvider(FixtureProvider):
    def __init__(self, quote):
        super().__init__()
        self.quote = quote

    def analyze(self, request):
        self.calls.append(request)
        project = next(project for project in request.projects if project.name == "Напоминания")
        return ProviderResult(AnalysisOutput(proposals=[proposal_for(project, self.quote)]), "fixture-model", 35)


def decline(context, view, *, constraint=None, condition=CONDITION):
    client, headers, _, _ = context
    fields = {"reason": REASON} if constraint is None else {"project_constraint_index": constraint}
    action = {
        "proposal_id": view["proposal_id"], "expected_version": view["version"],
        "action_key": str(uuid4()), "return_condition": condition, **fields,
    }
    response = client.post("/decisions", headers=headers, json=action)
    assert response.status_code == 201, response.text
    return action, response.json()


@pytest.mark.parametrize(("before", "after", "quote", "expected"), [
    (INITIAL, CONDITION + ".", CONDITION, "condition_observed"),
    (INITIAL, "Новое наблюдение. " + CONDITION + ".", CONDITION, "awaiting_condition"),
    (INITIAL, "Фраза «" + CONDITION + "» пока не подтверждена.",
     CONDITION, "awaiting_condition"),
    (INITIAL, CONDITION + "?", CONDITION, "awaiting_condition"),
    (INITIAL, "Нет подтверждения, см. " + CONDITION + ".", CONDITION, "awaiting_condition"),
    (INITIAL, "Нет подтверждения, напр. " + CONDITION + ".", CONDITION, "awaiting_condition"),
    (INITIAL, "Пример ложного утверждения. " + CONDITION + ".", CONDITION, "awaiting_condition"),
    (INITIAL, CONDITION + ". Это неправда.", CONDITION, "awaiting_condition"),
    (INITIAL, CONDITION + ".", "включает исключения из расписания", "awaiting_condition"),
    (INITIAL + " " + CONDITION + ".", CONDITION + ".", CONDITION, "awaiting_condition"),
    ("Запуск в РФ. " + CONDITION + ".", CONDITION + ".", CONDITION, "awaiting_condition"),
    ("Неверно, что " + CONDITION.lower() + ".", CONDITION + ".", CONDITION, "condition_observed"),
    (CONDITION + "?", CONDITION + ".", CONDITION, "condition_observed"),
])
def test_revisit_requires_a_complete_new_quoted_statement(capture_context, before, after, quote, expected):
    client, headers, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=before)
    initial_quote = INITIAL if INITIAL in before else before
    assert process(capture_context, QuotingProvider(initial_quote))
    idea = stored_idea(capture_context)
    path = f"/ideas/{idea}"
    first = client.get(path).json()
    assert first["revisit"] is None
    action, receipt = decline(capture_context, first)
    enqueue(capture_context, source_order=2, body=after)
    assert process(capture_context, QuotingProvider(quote))

    current = client.get(path).json()
    assert current["version"] == 2 and current["revisit"]["state"] == expected
    assert current["revisit"]["previous_decision_id"] == receipt["id"]
    fragment, = current["fragments"]
    assert after[fragment["start"]:fragment["end"]] == fragment["quote"] == quote
    assert REASON not in json.dumps(current, ensure_ascii=False)
    available = expected == "condition_observed"
    assert current["revisit"]["return_proof_ordinal"] == (1 if available else None)
    assert (current["missing_evidence"] is None) is available
    entry = next(row for row in client.get("/inbox").json()["items"] if row["kind"] == "idea")
    assert entry["status"] == ("needs_decision" if available else "insufficient")
    if not available:
        rejected = client.post("/decisions", headers=headers, json={
            **action, "proposal_id": current["proposal_id"], "expected_version": 2, "action_key": str(uuid4()),
        })
        assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "insufficient_evidence"
    repeat = client.post("/decisions", headers=headers, json=action)
    assert repeat.status_code == 200 and repeat.json() == receipt


@pytest.mark.parametrize("kept", [True, False])
def test_constraint_follows_confirmed_projects_by_text_not_position(capture_context, kept):
    client, headers, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    before = client.get(f"/ideas/{stored_idea(capture_context)}").json()
    _, receipt = decline(capture_context, before, constraint=0)
    target = next(item for item in client.get("/projects").json() if item["name"] == "Напоминания")
    project_path = f"/projects/{target['id']}"
    changed = client.put(project_path, headers=headers, json={
        "name": target["name"], "question": target["question"], "goal": target["goal"],
        "constraints": ["Синтетическая проверка", "Локальные данные"] if kept else ["Синтетическая проверка"],
    })
    assert changed.status_code == 200, changed.text
    response = client.post(project_path + "/confirm", headers=headers)
    assert response.status_code == 201, response.text
    enqueue(capture_context, source_order=2, body=CONDITION + ".")
    assert process(capture_context, QuotingProvider(CONDITION))
    candidate = next(item for item in client.get("/inbox").json()["items"] if item["kind"] == "idea")
    view = client.get(f"/ideas/{candidate['id']}").json()
    assert view["project_revision"] == 2 and view["idea_id"] != before["idea_id"]
    assert view["revisit"]["state"] == ("constraint_active" if kept else "condition_observed")
    assert view["revisit"]["previous_decision_id"] == receipt["id"]


def test_owner_refusal_never_enters_provider_payload(capture_context):
    client, _, _, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    first = client.get(f"/ideas/{stored_idea(capture_context)}").json()
    _, receipt = decline(capture_context, first)
    incoming = "Обновление изменило формат экспортируемой таблицы."
    enqueue(capture_context, source_order=2, body=incoming)
    observed = []

    def transport(call):
        request = json.loads(call.content)
        observed.append(request["input"])
        payload = json.loads(request["input"])
        project = next(item for item in payload["projects"] if item["name"] == "Напоминания")
        target = ProjectContext(
            first_project_id, project["revision"], project["name"], project["question"], None, (),
        )
        return httpx.Response(200, json={
            "status": "completed", "model": "fixture-openai", "usage": {"total_tokens": 88},
            "output": [{
                "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": AnalysisOutput(
                    proposals=[proposal_for(target, incoming)],
                ).model_dump_json()}],
            }],
        })

    first_project_id = UUID(first["project_id"])
    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(transport))
    assert process(capture_context, provider, limit=10000, hosted_sources=frozenset({UUID(envelope["source_id"])}))
    wire, = observed
    assert REASON not in wire and CONDITION not in wire and receipt["id"] not in wire
    assert INITIAL not in wire
    after = client.get(f"/ideas/{first['idea_id']}").json()
    assert after["revisit"]["state"] == "awaiting_condition"


@pytest.mark.parametrize("condition", [CONDITION, CONDITION + ". Списки сохранены"])
def test_reprint_of_earlier_edition_does_not_clear_refusal(capture_context, condition):
    client, _, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=condition + ".")
    assert process(capture_context, QuotingProvider(condition))
    path = f"/ideas/{stored_idea(capture_context)}"
    enqueue(capture_context, source_order=2, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    declined = client.get(path).json()
    _, receipt = decline(capture_context, declined, condition=condition)
    enqueue(capture_context, source_order=3, body=condition + ".")
    assert process(capture_context, QuotingProvider(condition))
    view = client.get(path).json()
    assert view["version"] == 3 and view["revisit"]["state"] == "awaiting_condition"
    assert view["revisit"]["previous_decision_id"] == receipt["id"]


@pytest.mark.parametrize("timing", ["before_refusal", "after_refusal"])
def test_ocr_proof_must_be_observed_after_the_refusal(capture_context, timing):
    client, _, _, _ = capture_context
    seed_projects(capture_context)
    capture = enqueue(capture_context, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    path = f"/ideas/{stored_idea(capture_context)}"
    original = client.get(path).json()

    class EvidenceImage(OCRFixture):
        def recognize(self, image):
            output = super().recognize(image)
            line = output.lines[0].model_copy(update={"text": CONDITION + "."})
            return Recognition(output.engine_version, (line,))

    client.app.state.ocr_engine = EvidenceImage()
    if timing == "before_refusal":
        upload_ocr(capture_context, capture)
    _, receipt = decline(capture_context, original)
    if timing == "after_refusal":
        upload_ocr(capture_context, capture)

    class EvidenceProvider(FixtureProvider):
        def analyze(self, request):
            project = next(project for project in request.projects if project.name == "Напоминания")
            fragment, = request.ocr_fragments
            proposed = proposal_for(project, CONDITION).model_copy(update={
                "evidence": [Quote(fragment=fragment.number, quote=CONDITION)],
            })
            return ProviderResult(AnalysisOutput(proposals=[proposed]), "fixture-model", 35)

    assert step(capture_context, ocr_runtime(capture_context, EvidenceProvider()))
    view = client.get(path).json()
    assert view["version"] == 2 and view["revisit"]["previous_decision_id"] == receipt["id"]
    expected = "awaiting_condition" if timing == "before_refusal" else "condition_observed"
    assert view["revisit"]["state"] == expected
    assert view["revisit"]["return_proof_ordinal"] == (None if timing == "before_refusal" else 1)
    assert view["fragments"][0]["ocr"]["capture_id"] == capture


def test_linked_document_gives_a_new_return_proof(capture_context):
    client, _, _, _ = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    path = f"/ideas/{stored_idea(capture_context)}"
    _, receipt = decline(capture_context, client.get(path).json())
    enqueue(capture_context, source_order=2, body="Документация https://docs.example.test/return.")

    class DocEvidence(FixtureProvider):
        def analyze(self, request):
            project = next(project for project in request.projects if project.name == "Напоминания")
            document, = request.documents
            fragment, = document.fragments
            candidate = proposal_for(project, CONDITION).model_copy(update={
                "evidence": [Quote(fragment=fragment.number, quote=CONDITION)],
            })
            return ProviderResult(AnalysisOutput(proposals=[candidate]), "fixture-model", 35)

    fetcher = DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns,
        transport=httpx.MockTransport(lambda call: fixture_text(CONDITION + ".")),
    )
    assert process(capture_context, DocEvidence(), fetcher=fetcher)
    view = client.get(path).json()
    assert view["revisit"] == {
        "state": "condition_observed", "previous_decision_id": receipt["id"], "return_proof_ordinal": 1,
    }
    assert view["fragments"][0]["document_ordinal"] == 1
    assert client.get(path + "/documents/1?version=2").json()["text"] == CONDITION + "."


def test_inaccessible_previous_policy_holds_without_exposing_its_receipt(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body=INITIAL)
    assert process(capture_context, QuotingProvider(INITIAL))
    path = f"/ideas/{stored_idea(capture_context)}"
    _, receipt = decline(capture_context, client.get(path).json())
    admin = fixture_admin(capture_context)
    fresh_grant = uuid4()
    now = datetime.now(UTC)
    try:
        with Session(admin) as db, db.begin():
            earlier = db.scalars(select(Grant).where(Grant.id == UUID(envelope["policy_ref"]))).one()
            earlier.revoked_at = now
            db.add(Grant(
                workspace_id=earlier.workspace_id, source_id=earlier.source_id,
                id=fresh_grant, mode="analyze", starts_at=now - timedelta(seconds=1),
                expires_at=now + timedelta(days=1),
            ))
    finally:
        admin.dispose()
    updated = (client, headers, engine, {**envelope, "policy_ref": str(fresh_grant)})
    enqueue(updated, source_order=2, body=CONDITION + ".")
    assert process(updated, QuotingProvider(CONDITION))
    current = client.get(path).json()
    assert current["revisit"] == {
        "state": "awaiting_condition", "previous_decision_id": None, "return_proof_ordinal": None,
    }
    assert current["missing_evidence"]
    assert client.get(path + "?version=1").status_code == 404
    prior = client.get(f"/decisions/{receipt['id']}").json()
    assert prior["evidence_status"] == "unavailable" and prior["return_condition"] is None
