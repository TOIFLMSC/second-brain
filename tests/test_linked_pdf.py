import asyncio
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO

import httpx
import pytest
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session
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
from test_analysis_fetch import HOSTS, FixtureStream, public_dns
from test_linked_recheck import OlderDocumentFetcher, runtime_context

from second_brain.analysis import fetch, pdf
from second_brain.analysis.extract import AnalysisInvalid, AnalysisOutput, Quote, verify_output
from second_brain.analysis.fetch import MAX_TEXT, DocumentFetcher
from second_brain.analysis.provider import OpenAIProvider, ProviderResult
from second_brain.analysis.recheck import run_recheck_once
from second_brain.capture_models import Job
from second_brain.decision_models import LinkedObservation, ProposalDocument
from second_brain.jobs import LINKED_ANALYSIS


def fixture_pdf(*pages):
    """Make a small PDF with an explicit Unicode character map and a valid xref."""
    def stream(data):
        return f"<< /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"

    chars = sorted(set("".join(pages)))
    codes = [char.encode("utf-16-be").hex().upper() for char in chars]
    mappings = "\n".join(f"<{code}> <{code}>" for code in codes)
    cmap = f"1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n{len(codes)} beginbfchar\n"
    ids = " ".join(f"{6 + 2 * index} 0 R" for index in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {len(pages)} /Kids [{ids}] >>".encode(),
        (b"<< /Type /Font /Subtype /Type0 /BaseFont /Synthetic /Encoding /Identity-H "
         b"/DescendantFonts [4 0 R] /ToUnicode 5 0 R >>"),
        (b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Synthetic "
         b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>"),
        stream((cmap + mappings + "\nendbfchar").encode()),
    ]
    for index, page in enumerate(pages):
        encoded = page.encode("utf-16-be").hex().upper()
        objects.extend([
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
             f"/Resources << /Font << /F1 3 0 R >> >> /Contents {7 + index * 2} 0 R >>").encode(),
            stream(f"BT /F1 12 Tf 36 700 Td <{encoded}> Tj ET".encode()),
        ])
    data = bytearray(b"%PDF-1.6\n")
    offsets = []
    for index, value in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + value + b"\nendobj\n")
    xref_offset = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())
    return bytes(data)


def pdf_response(body, **headers):
    return httpx.Response(200, headers={"Content-Type": pdf.PDF_TYPE, **headers}, stream=FixtureStream([body]))


def pdf_fetcher(serve, *, initial=False, allowed=True):
    kind = OlderDocumentFetcher if initial else DocumentFetcher
    return kind(HOSTS, resolver=public_dns, transport=httpx.MockTransport(serve), allow_pdf=allowed)


def test_linked_pdf_reads_ordered_text_and_offsets_only_when_enabled():
    first, last = "Русский синтетический текст.", BODY
    body = fixture_pdf(first, "", last)
    url = "https://docs.example.test/guide"
    assert pdf_fetcher(lambda _: pdf_response(body), allowed=False).collect(url, lambda: True) == ()
    article, = pdf_fetcher(lambda _: pdf_response(body)).collect(url, lambda: True)
    assert article.media_type == pdf.PDF_TYPE
    assert article.text == f"{first}\n\n\n\n{last}"
    assert [(span.page, article.text[span.start:span.end]) for span in article.pdf_pages] == [
        (1, first), (2, ""), (3, last),
    ]


@pytest.mark.parametrize("media_type", sorted(fetch.TEXT_TYPES))
def test_linked_pdf_disguised_as_text_is_not_passed_through_to_analysis(media_type):
    body = fixture_pdf("Synthetic report")
    response = lambda _: pdf_response(body, **{"Content-Type": media_type})
    for allowed in (False, True):
        assert pdf_fetcher(response, allowed=allowed).collect("https://docs.example.test/report", lambda: True) == ()


def test_linked_pdf_rechecks_grant_between_download_and_parse(monkeypatch):
    checks = iter((True, True, False))

    async def forbidden(_):
        pytest.fail("A revoked grant must stop parsing")

    monkeypatch.setattr(fetch, "extract_pdf_pages", forbidden)
    reader = pdf_fetcher(lambda _: pdf_response(fixture_pdf(BODY)))
    assert reader.collect("https://docs.example.test/report", lambda: next(checks)) == ()


@pytest.mark.parametrize("kind", ["empty", "pages", "encrypted", "malformed", "canonical_limit", "declared_length"])
def test_linked_pdf_unsupported_or_excessive_document_can_fall_back_to_another_link(kind):
    headers = {}
    if kind == "empty":
        body = fixture_pdf("", "")
    elif kind == "pages":
        body = fixture_pdf(*(BODY for _ in range(pdf.MAX_PDF_PAGES + 1)))
    elif kind == "encrypted":
        writer = PdfWriter(clone_from=PdfReader(BytesIO(fixture_pdf(BODY))))
        writer.encrypt("", owner_password="synthetic-owner-only")
        target = BytesIO()
        writer.write(target)
        body = target.getvalue()
    elif kind == "malformed":
        body = b"%PDF-1.6\nIncomplete synthetic fixture"
    elif kind == "declared_length":
        body = fixture_pdf(BODY)
        headers = {"Content-Length": str(pdf.MAX_PDF_BYTES + 1)}
    else:
        body = fixture_pdf("a" * (MAX_TEXT + 1))

    def serve(request):
        return pdf_response(body, **headers) if request.url.path == "/bad" else pdf_response(fixture_pdf(BODY))

    remaining, = pdf_fetcher(serve).collect(
        "https://docs.example.test/bad https://docs.example.test/good", lambda: True,
    )
    assert remaining.text == BODY and remaining.requested_url.endswith("/good")


def test_pdf_deadline_stops_the_process_and_does_not_inherit_app_configuration(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    processes = []
    monkeypatch.setattr(pdf, "PDF_PARSE_SECONDS", 0.1)
    monkeypatch.setenv("SECOND_BRAIN_DATABASE_URL", "synthetic-connection")

    async def stalled(*args, **kwargs):
        assert "SECOND_BRAIN_DATABASE_URL" not in kwargs["env"]
        process = await spawn(sys.executable, "-c", "import time; time.sleep(20)", **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled)
    assert asyncio.run(pdf.extract_pdf_pages(fixture_pdf(BODY))) is None
    assert len(processes) == 1 and processes[0].returncode is not None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX address space limit")
def test_pdf_process_applies_a_hard_posix_memory_limit():
    script = (
        "import resource\n"
        "from second_brain.analysis.pdf_limits import MEMORY_BYTES, limit_memory\n"
        "limit_memory()\n"
        "print(resource.getrlimit(resource.RLIMIT_AS) == (MEMORY_BYTES, MEMORY_BYTES))"
    )
    verified = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True, check=True, timeout=5,
    )
    assert verified.stdout.strip() == b"True"


def test_worker_grounds_pdf_quote_on_its_page_and_rechecks_in_place(capture_context):
    client, headers, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context, body="https://docs.example.test/report")
    first = BODY + " https://example.test/fixture-id"
    second = BODY + " Второй лист."
    current = fixture_pdf(first, second)
    calls = []

    def serve(request):
        calls.append(request.url.path)
        return pdf_response(current)

    class PageTwoProvider(LinkedFixtureProvider):
        def analyze(self, request):
            self.calls.append(request)
            project = next(project for project in request.projects if project.name == "Напоминания")
            document, = request.documents
            page_two = document.fragments[1]
            proposal = draft(project).model_copy(update={
                "evidence": [Quote(fragment=page_two.number, quote=QUOTE)],
            })
            return ProviderResult(AnalysisOutput(proposals=[proposal]), "fixture-model", 35)

    provider = PageTwoProvider()
    assert process(capture_context, provider, fetcher=pdf_fetcher(serve, initial=True))
    request, = provider.calls
    payload = OpenAIProvider("synthetic-value", "fixture-openai").payload(request).decode()
    assert "example.test" not in payload and "%PDF-" not in payload
    project = next(project for project in request.projects if project.name == "Напоминания")
    page_one = request.documents[0].fragments[0]
    with pytest.raises(AnalysisInvalid, match="redacted"):
        verify_output(request, AnalysisOutput(proposals=[draft(project).model_copy(update={
            "evidence": [Quote(fragment=page_one.number, quote=page_one.text)],
        })]))
    idea_url = f"/ideas/{stored_idea(capture_context)}"
    fragment, = client.get(idea_url).json()["fragments"]
    path = f"{idea_url}/documents/1?version=1"
    original = client.get(path).json()
    page_two = original["pdf_pages"][1]
    assert page_two["page"] == 2 and page_two["start"] <= fragment["start"] < fragment["end"] <= page_two["end"]
    assert original["text"][fragment["start"]:fragment["end"]] == QUOTE

    client.app.state.document_fetcher = pdf_fetcher(serve)
    recheck = client.post(f"{idea_url}/recheck-documents?version=1", headers=headers)
    assert recheck.status_code == 200 and recheck.json() == [{"ordinal": 1, "status": "unchanged"}], recheck.text
    client.app.state.document_fetcher = pdf_fetcher(serve, allowed=False)
    disabled = client.post(f"{idea_url}/recheck-documents?version=1", headers=headers)
    assert disabled.status_code == 200 and disabled.json() == [{"ordinal": 1, "status": "unavailable"}]
    assert calls == ["/report", "/report"]

    factory, config, runtime = runtime_context(capture_context, serve)
    assert not run_recheck_once(factory, config, runtime)
    current = fixture_pdf(first, second + " Проверка календаря пройдена.")
    assert run_recheck_once(factory, config, replace(runtime, fetcher=pdf_fetcher(serve)))
    assert client.get(idea_url).json()["missing_evidence"]
    assert not run_recheck_once(factory, config, replace(runtime, fetcher=pdf_fetcher(serve)))
    assert client.get(path).json() == original
    assert process(capture_context, provider, fetcher=pdf_fetcher(serve, allowed=False))
    assert len(provider.calls) == 1
    with Session(engine) as db, db.begin():
        job = db.scalars(select(Job).where(Job.stage == LINKED_ANALYSIS)).one()
        assert job.last_error == "linked_hosts_unavailable"
        job.available_at = datetime.now(UTC)
    assert process(capture_context, provider, fetcher=pdf_fetcher(serve))
    assert len(provider.calls) == 2 and calls == ["/report", "/report", "/report"]
    assert client.get(path.replace("version=1", "version=2")).json()["text"].endswith("календаря пройдена.")

    assert client.post(f"/sources/{envelope['source_id']}/revoke", headers=headers).status_code == 200
    assert client.get(path).status_code == 404
    with Session(engine) as db:
        assert list(db.scalars(select(ProposalDocument))) == list(db.scalars(select(LinkedObservation))) == []
