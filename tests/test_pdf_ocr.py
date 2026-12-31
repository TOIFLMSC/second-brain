import asyncio
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image, ImageFont
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_analysis import (
    BODY,
    QUOTE,
    LinkedFixtureProvider,
    draft,
    enqueue,
    seed_projects,
    stored_idea,
)
from test_analysis_fetch import fixture_text, public_dns
from test_linked_pdf import fixture_pdf, pdf_response
from test_linked_recheck import OlderDocumentFetcher, runtime_context
from test_ocr import screenshot
from test_ocr_analysis import step
from test_reader import FEED, apply, event, register
from test_telegram_pdfs import FixturePdfTransport, make_pdf_reader, pdf_wire

from second_brain.analysis import fetch, pdf_ocr
from second_brain.analysis.extract import (
    AnalysisInput,
    AnalysisOutput,
    ProjectContext,
    Quote,
    verify_output,
)
from second_brain.analysis.fetch import DocumentFetcher, FetchedDocument, read_pdf
from second_brain.analysis.ocr import ImageBox, OCRLine, Recognition, TesseractEngine
from second_brain.analysis.pdf import PDF_TYPE
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider, ProviderResult
from second_brain.analysis.recheck import run_recheck_once
from second_brain.capture_models import Job
from second_brain.db import Project
from second_brain.decision_models import Idea, LinkedObservation, ProposalDocument
from second_brain.jobs import LINKED_ANALYSIS, TELEGRAM_PDF_ANALYSIS_PREFIX, TELEGRAM_PDF_PREFIX
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramPdfSnapshot
from second_brain.telegram.pdf_reader import TelegramPdfReader


async def permitted():
    return True


def raster_pdf(*images):
    with BytesIO() as data:
        pages = [Image.open(BytesIO(img)).convert("RGB") for img in images]
        try:
            pages[0].save(data, format="PDF", save_all=True, append_images=pages[1:], resolution=120)
            return data.getvalue()
        finally:
            for page in pages:
                page.close()


def mixed_pdf(*documents):
    writer = PdfWriter()
    for document in documents:
        writer.append(BytesIO(document))
    with BytesIO() as output:
        writer.write(output)
        return output.getvalue()


class FixturePdfOcr:
    def __init__(self, *, action=None):
        self.images = []
        self.action = action
        self.left = 12

    async def recognize_async(self, image):
        self.images.append((image.width, image.height))
        if self.action is not None:
            await asyncio.to_thread(self.action)
        return Recognition("fixture-pdf-ocr", (
            OCRLine(text="Bearer", box=ImageBox(left=self.left, top=5, width=70, height=20),
                    confidence=64, state="needs_review"),
            OCRLine(text="fixture-value-private", box=ImageBox(left=self.left, top=30, width=160, height=20),
                    confidence=92, state="recognized"),
            OCRLine(text=BODY, box=ImageBox(left=self.left, top=60, width=250, height=30),
                    confidence=91, state="recognized"),
        ))


class ScannedProvider(LinkedFixtureProvider):
    def analyze(self, request):
        self.calls.append(request)
        if not request.documents:
            return ProviderResult(AnalysisOutput(proposals=[]), "fixture-model", 35)
        project = next(project for project in request.projects if project.name == "Напоминания")
        document, = request.documents
        line = next((fragment for fragment in document.fragments if QUOTE in fragment.text), None)
        if line is None:
            return ProviderResult(AnalysisOutput(proposals=[]), "fixture-model", 35)
        proposal = draft(project).model_copy(update={"evidence": [Quote(fragment=line.number, quote=QUOTE)]})
        return ProviderResult(AnalysisOutput(proposals=[proposal]), "fixture-model", 35)


def make_scan_reader(context, source, transport, scanner):
    settings = replace(
        context[0].app.state.settings,
        telegram_pdf_sources=frozenset({source[1]}), telegram_pdf_ocr_sources=frozenset({source[1]}),
        ocr_executable=Path(sys.executable),
    )
    return TelegramPdfReader(sessionmaker(bind=context[2], expire_on_commit=False), settings, transport, scanner)


def test_mixed_pdf_renders_only_scans_and_grounds_allowed_lines_at_absolute_offsets():
    document = mixed_pdf(fixture_pdf("Синтетическое приложение."), raster_pdf(screenshot(), screenshot()))
    scanner = FixturePdfOcr()
    result = asyncio.run(read_pdf(bytearray(document), scanner=scanner, allowed=permitted))
    assert result is not None and result.text.startswith("Синтетическое приложение.")
    assert [page.page for page in result.pdf_ocr_pages] == [2, 3]
    assert len(scanner.images) == 2
    for page in result.pdf_ocr_pages:
        assert 0 < page.width * page.height <= 4_000_000
        line = page.lines[-1]
        assert result.text[line.start:line.end] == BODY and line.box.top == 60

    origin = "https://docs.example.test/scan.pdf"
    snapshot = FetchedDocument(origin, origin, PDF_TYPE, datetime.now(UTC), result.text,
                               result.pdf_pages, pdf_ocr_pages=result.pdf_ocr_pages)
    project = ProjectContext(uuid4(), 1, "Напоминания", "Что проверить?", None, ())
    inline = AnalysisInput(origin, (), (project,))
    restricted, = inline.with_documents((snapshot,)).documents
    assert [fragment.text for fragment in restricted.fragments] == ["Синтетическое приложение."]
    approved = inline.with_documents((snapshot,), allow_pdf_ocr=True)
    selected, = approved.documents
    assert all(fragment.text != "Bearer" for fragment in selected.fragments)
    payload = OpenAIProvider("synthetic-value", "fixture-openai").payload(approved).decode()
    assert "fixture-value-private" not in payload and "fixture-pdf-ocr" not in payload and "confidence" not in payload
    fragment = selected.fragments[-1]
    candidate, = verify_output(approved, AnalysisOutput(proposals=[
        draft(project).model_copy(update={"evidence": [Quote(fragment=fragment.number, quote=QUOTE)]}),
    ]))
    evidence, = candidate.fragments
    last_page = result.pdf_pages[-1]
    assert last_page.start <= evidence.start < evidence.end <= last_page.end
    assert result.text[evidence.start:evidence.end] == QUOTE


def test_scans_require_local_scope_and_do_not_render_malformed_or_encrypted_files(monkeypatch):
    valid = raster_pdf(screenshot())
    encrypted = PdfWriter(clone_from=BytesIO(valid))
    encrypted.encrypt("", owner_password="synthetic-owner-only")
    output = BytesIO()
    encrypted.write(output)
    calls = []

    async def unexpected_render(*args, **kwargs):
        calls.append("render")

    monkeypatch.setattr(pdf_ocr, "bounded_stdout", unexpected_render)
    engine = FixturePdfOcr()
    assert asyncio.run(read_pdf(bytearray(valid))) is None
    for body in (
        b"%PDF-1.6\nMalformed fixture", output.getvalue(), raster_pdf(*(screenshot() for _ in range(5))),
        fixture_pdf("a" * (fetch.MAX_TEXT + 1), ""),
    ):
        assert asyncio.run(read_pdf(bytearray(body), scanner=engine, allowed=permitted)) is None
    assert calls == [] and engine.images == []


def test_empty_raster_page_preserves_the_native_pdf_edition():
    class EmptyScan:
        async def recognize_async(self, _):
            return Recognition("fixture-empty", ())

    data = mixed_pdf(fixture_pdf(BODY), raster_pdf(screenshot()))
    original = asyncio.run(read_pdf(bytearray(data)))
    scanned = asyncio.run(read_pdf(bytearray(data), scanner=EmptyScan(), allowed=permitted))
    assert original is not None and scanned is not None
    assert scanned.pdf_scan_checked and not scanned.pdf_ocr_pages
    assert (scanned.text, scanned.pdf_pages) == (original.text, original.pdf_pages)


def test_linked_scan_keeps_the_network_budget_shared_across_urls(monkeypatch):
    source = uuid4()
    monkeypatch.setattr(fetch, "FETCH_SECONDS", 0.26)

    async def delayed(_):
        await asyncio.sleep(0.17)
        return fixture_text(BODY)

    fetcher = scoped_fetcher(delayed, FixturePdfOcr(), source)
    documents = fetcher.collect("https://docs.example.test/first https://docs.example.test/second",
                                lambda: True, source_id=source)
    assert [document.requested_url.rsplit("/", 1)[-1] for document in documents] == ["first"]


def test_native_tesseract_on_rendered_bilingual_pdf(monkeypatch):
    executable = os.environ.get("SECOND_BRAIN_TEST_TESSERACT")
    if not executable:
        pytest.skip("Set SECOND_BRAIN_TEST_TESSERACT to a local Tesseract 5 with eng and rus")
    from contextlib import nullcontext

    monkeypatch.setattr("second_brain.analysis.ocr.gate", lambda *args, **kwargs: nullcontext())
    font = ImageFont.truetype("DejaVuSans.ttf", 50)
    body = raster_pdf(screenshot(font=font, bilingual=True))
    result = asyncio.run(read_pdf(bytearray(body), scanner=TesseractEngine(Path(executable)), allowed=permitted))
    assert result is not None
    assert "restore reminders" in result.text.casefold() and "напоминаний" in result.text.casefold()
    page, = result.pdf_ocr_pages
    assert page.engine_version.startswith("tesseract-5.")
    assert all(line.box.left + line.box.width <= page.width for line in page.lines)


def scoped_fetcher(serve, engine, source):
    return DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns, transport=httpx.MockTransport(serve),
        allow_pdf=True, pdf_ocr_sources=frozenset({source}), pdf_ocr_engine=engine,
    )


def test_linked_scan_recheck_respects_local_and_hosted_scope_for_saved_evidence(capture_context):
    client, headers, engine, envelope = capture_context

    seed_projects(capture_context)
    body = mixed_pdf(fixture_pdf("Синтетическое приложение."), raster_pdf(screenshot()))
    source = UUID(envelope["source_id"])
    scanner = FixturePdfOcr()
    fetcher = scoped_fetcher(lambda _: pdf_response(body), scanner, source)
    provider = ScannedProvider()
    capture_text = "https://docs.example.test/scan.pdf"
    enqueue(capture_context, body=capture_text)
    assert step(capture_context, AnalysisRuntime(provider, fetcher=fetcher))
    assert len(scanner.images) == 1 and len(provider.calls) == 1
    assert [item.text for item in provider.calls[0].documents[0].fragments] == ["Синтетическое приложение."]
    provider.calls.clear()

    enqueue(capture_context, source_order=2, body=capture_text + "\nСинтетическая редакция.")
    runtime = AnalysisRuntime(provider, fetcher=fetcher, pdf_ocr_sources=frozenset({source}))
    assert step(capture_context, runtime)
    idea = stored_idea(capture_context)
    idea_path = f"/ideas/{idea}"
    before = client.get(f"{idea_path}/documents/1?version=1").json()
    assert before["pdf_ocr_pages"][0]["lines"][-1]["box"]["left"] == 12

    client.app.state.document_fetcher = DocumentFetcher(
        frozenset({"docs.example.test"}), resolver=public_dns,
        transport=httpx.MockTransport(lambda _: pdf_response(body)), allow_pdf=True,
    )
    skipped = client.post(f"{idea_path}/recheck-documents?version=1", headers=headers)
    assert skipped.status_code == 200 and skipped.json()[0]["status"] == "unavailable"
    assert client.get(idea_path).json()["missing_evidence"] is None

    client.app.state.document_fetcher = fetcher
    scanner.left = 20  # Same text, different source position.
    checked = client.post(f"{idea_path}/recheck-documents?version=1", headers=headers)
    assert checked.status_code == 200 and checked.json()[0]["status"] == "changed", checked.text
    assert client.get(idea_path).json()["missing_evidence"]
    assert step(capture_context, replace(runtime, pdf_ocr_sources=frozenset()))
    assert len(provider.calls) == 1
    with Session(engine) as db, db.begin():
        job = db.scalars(select(Job).where(Job.stage == LINKED_ANALYSIS)).one()
        assert job.last_error == "pdf_ocr_scope_unavailable"
        job.available_at = datetime.now(UTC)
    assert step(capture_context, runtime)
    updated = client.get(f"{idea_path}/documents/1?version=2").json()
    assert updated["digest"] == before["digest"]
    assert updated["pdf_ocr_pages"][0]["lines"][-1]["box"]["left"] == 20
    assert client.get(f"{idea_path}/documents/1?version=1").json() == before

    assert client.post(f"/sources/{source}/revoke", headers=headers).status_code == 200
    with Session(engine) as db:
        assert db.scalar(select(LinkedObservation)) is None
        assert db.scalar(select(ProposalDocument)) is None


def test_unusable_scanned_update_does_not_finish_another_pending_link(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    source = UUID(envelope["source_id"])
    hosts = frozenset({"docs.example.test", "updates.example.test"})
    enqueue(capture_context, body="https://docs.example.test/first https://updates.example.test/second")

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

    class WeakPage:
        async def recognize_async(self, _):
            return Recognition("fixture-weak", (
                OCRLine(text=BODY, box=ImageBox(left=5, top=5, width=200, height=20),
                        confidence=50, state="needs_review"),
            ))

    initial = OlderDocumentFetcher(hosts, resolver=public_dns,
                                   transport=httpx.MockTransport(lambda _: fixture_text(BODY)))
    assert step(capture_context, AnalysisRuntime(ByProject(), fetcher=initial))
    with Session(engine) as db:
        manual_idea = db.scalars(select(Idea.id).join(Project, Project.id == Idea.project_id)
                                .where(Project.name == "Инвентаризация")).one()
    factory, config, automatic = runtime_context(capture_context, lambda _: fixture_text(BODY + " Фоновое изменение."))
    assert run_recheck_once(factory, config, automatic)
    scan = raster_pdf(screenshot())
    client.app.state.document_fetcher = DocumentFetcher(
        hosts, resolver=public_dns, transport=httpx.MockTransport(lambda _: pdf_response(scan)),
        allow_pdf=True, pdf_ocr_sources=frozenset({source}), pdf_ocr_engine=WeakPage(),
    )
    checked = client.post(f"/ideas/{manual_idea}/recheck-documents?version=1", headers=headers)
    assert checked.status_code == 200 and checked.json()[0]["status"] == "changed", checked.text
    provider = ByProject()
    runtime = AnalysisRuntime(provider, fetcher=client.app.state.document_fetcher, pdf_ocr_sources=frozenset({source}))
    assert step(capture_context, runtime) and not provider.calls
    assert step(capture_context, runtime) and provider.calls == [["first"]]
    with Session(engine) as db:
        observations = db.scalars(select(LinkedObservation)).all()
        assert len(observations) == 2 and all(row.reviewed_generation == row.generation for row in observations)


@pytest.mark.parametrize("revoke", [False, True])
def test_telegram_scan_uses_current_grant_and_separate_hosted_opt_in(capture_context, revoke):
    client, headers, engine, _ = capture_context
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    approved = frozenset({source[1]})
    data = raster_pdf(screenshot())
    update = event(message=101, position=12, text=None, pdf_document_id=7001, pdf_size=len(data))
    assert apply(capture_context, source, FEED, (update,), VerifiedRange(10, 12)).accepted == 1
    transport = FixturePdfTransport({101: pdf_wire(update, len(data))}, data)

    def remove_access():
        result = client.post(f"/sources/{source[1]}/revoke", headers=headers)
        assert result.status_code == 200

    scanner = FixturePdfOcr(action=remove_access if revoke else None)
    if not revoke:
        assert asyncio.run(make_pdf_reader(capture_context, source, transport.client).work_once())
        with Session(engine) as db:
            job = db.scalars(select(Job).where(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True))).one()
            assert job.state == "failed" and job.last_error == "pdf_text_unavailable"
    reader = make_scan_reader(capture_context, source, transport.client, scanner)
    assert asyncio.run(reader.work_once())
    assert len(scanner.images) == 1
    with Session(engine) as db:
        row = db.scalar(select(TelegramPdfSnapshot))
        if revoke:
            assert row is None
            return
        assert row is not None and row.pdf_ocr_pages
    assert step(capture_context)
    provider = ScannedProvider()
    runtime = AnalysisRuntime(provider, 500, approved, native_pdf_sources=approved)
    assert step(capture_context, runtime) and not provider.calls
    with Session(engine) as db, db.begin():
        job = db.scalars(select(Job).where(Job.stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX, autoescape=True))).one()
        assert job.last_error == "pdf_ocr_scope_unavailable"
        job.available_at = datetime.now(UTC)
    assert step(capture_context, replace(runtime, pdf_ocr_sources=approved))
    document = client.get(f"/ideas/{stored_idea(capture_context)}/documents/1?version=1").json()
    assert document["telegram_message_id"] == 101 and document["pdf_ocr_pages"][0]["page"] == 1
