import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from telethon import errors, types
from test_analysis import (
    BODY,
    QUOTE,
    FixtureProvider,
    LinkedFixtureProvider,
    draft,
    seed_projects,
    stored_idea,
)
from test_linked_pdf import fixture_pdf
from test_ocr_analysis import step
from test_reader import FEED, apply, event, register
from test_telegram_photos import FixtureMTProto, FixtureStream

from second_brain.analysis.extract import AnalysisOutput, Quote
from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.pdf import MAX_PDF_BYTES
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider, ProviderResult
from second_brain.analysis.recheck import RecheckRuntime, claim_recheck
from second_brain.capture_models import Job, Revision
from second_brain.decision_models import Idea, LinkedObservation, ProposalDocument
from second_brain.jobs import TELEGRAM_PDF_ANALYSIS_PREFIX, TELEGRAM_PDF_PREFIX
from second_brain.policy import AccessMode
from second_brain.revoke import checked_journal
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramCapturePdf, TelegramPdfSnapshot
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.pdf_reader import TelegramPdfReader


class FixturePdfTransport(FixtureMTProto):
    def iter_download(self, file, *, limit, request_size, file_size, dc_id):
        assert isinstance(file, types.InputDocumentFileLocation)
        assert file.id in {
            message.media.document.id for message in self.messages.values()
            if isinstance(message, types.Message) and isinstance(message.media, types.MessageMediaDocument)
        }
        assert file.thumb_size == "" and dc_id == 2
        assert file_size == len(self.data) and limit == (file_size + request_size - 1) // request_size
        data = self.data
        if self.length_delta > 0:
            data += b"x" * self.length_delta
        stream = FixtureStream(
            [data[:100], memoryview(data)[100:]], action=self.action,
            error=errors.FileReferenceExpiredError(None) if self.expire_first and not self.streams else None,
        )
        self.streams.append(stream)
        return stream


def pdf_wire(update, size, *, content_type="application/pdf", **overrides):
    document = types.Document(
        update.pdf_document_id, 990, b"synthetic-location", update.occurred_at, content_type,
        size, 2, [types.DocumentAttributeFilename("synthetic-original.pdf")],
    )
    fields = {
        "date": update.occurred_at, "message": update.text or "", "edit_date": update.edited_at,
        "grouped_id": update.grouped_id, "media": types.MessageMediaDocument(document=document),
    }
    return types.Message(update.message.message_id, types.PeerChannel(FEED.id), **(fields | overrides))


def make_pdf_reader(context, source, transport, *, enabled=True):
    client, _, engine, _ = context
    settings = replace(
        client.app.state.settings,
        telegram_pdf_sources=frozenset({source[1]}) if enabled else frozenset(),
    )
    return TelegramPdfReader(sessionmaker(bind=engine, expire_on_commit=False), settings, transport)


def pdf_events(context, source, messages, coverage, *, closed_albums=frozenset()):
    return apply(context, source, FEED, tuple(messages), coverage, closed_albums=closed_albums)


class PageProvider(LinkedFixtureProvider):
    def analyze(self, request):
        self.calls.append(request)
        project = next(project for project in request.projects if project.name == "Напоминания")
        document, = request.documents
        proposal = draft(project).model_copy(update={
            "evidence": [Quote(fragment=document.fragments[-1].number, quote=QUOTE)],
        })
        return ProviderResult(AnalysisOutput(proposals=[proposal]), "fixture-model", 35)


def test_native_pdf_runs_from_uncaptioned_message_to_exact_page_and_never_uses_http(capture_context):
    client, headers, engine, _ = capture_context
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    data = fixture_pdf("Русское введение.", BODY)
    update = event(message=101, position=12, text=None, pdf_document_id=7001, pdf_size=len(data), revision_order=1)
    original = pdf_wire(update, len(data))
    decoded = decode_message(original, FEED, 12, AccessMode.ANALYZE, revision_order=1)
    assert decoded is not None and decoded.pdf_document_id == 7001 and decoded.pdf_size == len(data)
    assert pdf_events(capture_context, source, [decoded], VerifiedRange(10, 12)).accepted == 1
    assert step(capture_context) and not step(capture_context)
    transport = FixturePdfTransport({101: original}, data, expire_first=True)
    assert not asyncio.run(make_pdf_reader(capture_context, source, transport.client, enabled=False).work_once())
    assert not transport.streams and not transport.requests
    reader = make_pdf_reader(capture_context, source, transport.client)
    assert asyncio.run(reader.work_once())
    assert not asyncio.run(reader.work_once())
    assert transport.requests == [101, 101, 101] and all(stream.closed for stream in transport.streams)

    approved = frozenset({source[1]})
    provider = PageProvider()
    fetcher = DocumentFetcher(
        frozenset({"t.me"}), transport=httpx.MockTransport(lambda _: pytest.fail("No HTTP for native PDF")),
        allow_pdf=True,
    )
    client.app.state.document_fetcher = fetcher
    runtime = AnalysisRuntime(provider, 500, approved, fetcher, ocr_sources=approved)
    assert not step(capture_context, runtime) and not provider.calls
    runtime = replace(runtime, native_pdf_sources=approved)
    pause_url = f"/sources/{source[1]}/pause"
    assert client.post(pause_url, headers=headers, json={"paused": True, "generation": 1}).status_code == 200
    assert not step(capture_context, runtime) and not provider.calls
    assert client.post(pause_url, headers=headers, json={"paused": False, "generation": 2}).status_code == 200
    assert step(capture_context, runtime)
    request, = provider.calls
    payload = OpenAIProvider("synthetic-value", "fixture-openai").payload(request).decode()
    for private_value in ("%PDF-", "synthetic-original.pdf", "synthetic-location", "t.me"):
        assert private_value not in payload
    idea_url = f"/ideas/{stored_idea(capture_context)}"
    fragment, = client.get(idea_url).json()["fragments"]
    citation_url = f"{idea_url}/documents/1?version=1"
    citation = client.get(citation_url).json()
    assert citation["telegram_message_id"] == 101 and citation["requested_url"].endswith("/101")
    assert citation["text"][fragment["start"]:fragment["end"]] == QUOTE
    assert citation["pdf_pages"][1]["start"] <= fragment["start"] < fragment["end"] <= citation["pdf_pages"][1]["end"]
    assert client.post(f"{idea_url}/recheck-documents?version=1", headers=headers).status_code == 404

    with Session(engine) as db, db.begin():
        snapshot = db.scalars(select(TelegramPdfSnapshot)).one()
        db.add(LinkedObservation(
            workspace_id=source[0], source_id=source[1], revision_id=snapshot.revision_id, policy_ref=source[2],
            requested_url=snapshot.origin, final_url=snapshot.origin, generation=1, media_type="text/plain",
            fetched_at=datetime.now(UTC), text="Synthetic external observation.", digest="d" * 64,
        ))
        config = client.app.state.settings.revocations
        _, journal = checked_journal(db, config, source[0])
        due = datetime.now(UTC) + timedelta(hours=1)
        assert claim_recheck(db, source[0], journal, RecheckRuntime(approved, fetcher, timedelta(minutes=15)), due) is None
    assert client.get(idea_url).json()["missing_evidence"] is None
    assert client.post(f"/sources/{source[1]}/revoke", headers=headers).status_code == 200
    assert client.get(citation_url).status_code == 404
    with Session(engine) as db:
        for model in (TelegramCapturePdf, TelegramPdfSnapshot, ProposalDocument):
            assert db.scalars(select(model)).first() is None


def test_native_pdf_job_does_not_publish_a_proposal_with_only_a_caption_quote(capture_context):
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    data = fixture_pdf(BODY)
    update = event(message=101, text=BODY, pdf_document_id=7001, pdf_size=len(data))
    assert pdf_events(capture_context, source, [update], VerifiedRange(10, 12)).accepted == 1
    transport = FixturePdfTransport({101: pdf_wire(update, len(data))}, data)
    assert asyncio.run(make_pdf_reader(capture_context, source, transport.client).work_once())
    assert step(capture_context)
    approved = frozenset({source[1]})
    provider = FixtureProvider()
    assert step(capture_context, AnalysisRuntime(provider, 500, approved, native_pdf_sources=approved))
    assert len(provider.calls) == 1 and provider.calls[0].documents
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Idea)).first() is None


def test_native_pdf_album_keeps_each_member_and_replaces_the_changed_manifest(capture_context):
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    data = fixture_pdf(BODY)
    group = 71
    parts = tuple(event(message=101 + index, position=12 + index, grouped_id=group, text="Одна подпись.",
                        pdf_document_id=7001 + index, pdf_size=len(data), revision_order=1)
                  for index in range(3))
    assert pdf_events(capture_context, source, parts, VerifiedRange(10, 14), closed_albums={group}).accepted == 1
    assert pdf_events(capture_context, source, parts, VerifiedRange(10, 14), closed_albums={group}).repeats == 1
    adapter = FixturePdfTransport({part.message.message_id: pdf_wire(part, len(data)) for part in parts}, data)
    reader = make_pdf_reader(capture_context, source, adapter.client)
    for _ in parts:
        assert asyncio.run(reader.work_once())
    assert not asyncio.run(reader.work_once())
    approved = frozenset({source[1]})
    provider = PageProvider()
    runtime = AnalysisRuntime(provider, 500, approved, native_pdf_sources=approved)
    assert step(capture_context)  # Caption preparation is independent.
    for _ in parts:
        assert step(capture_context, runtime)
    assert {call.documents[0].snapshot.telegram_message_id for call in provider.calls} == {101, 102, 103}

    changed = replace(parts[1], position=15, revision_order=16, edited_at=parts[1].occurred_at + timedelta(seconds=1),
                      pdf_document_id=7102)
    assert pdf_events(capture_context, source, [changed], VerifiedRange(14, 15), closed_albums={group}).accepted == 1
    with Session(capture_context[2]) as db:
        original, revised = db.scalars(select(Revision).order_by(Revision.source_order)).all()
        assert original.body == revised.body and original.digest != revised.digest
        identities = db.execute(select(TelegramCapturePdf.message_id, TelegramCapturePdf.document_id).
                                where(TelegramCapturePdf.revision_id == revised.id)).all()
        assert set(identities) == {(101, 7001), (102, 7102), (103, 7003)}
    assert capture_context[0].get(f"/ideas/{stored_idea(capture_context)}").json()["missing_evidence"]


def test_native_pdf_enqueues_late_return_to_the_same_document(capture_context):
    source = register(capture_context, FEED)
    data = fixture_pdf(BODY)
    first = event(message=101, position=12, text=None, pdf_document_id=7001, pdf_size=len(data), revision_order=1)
    latest = replace(first, position=14, revision_order=3)
    middle = replace(first, position=15, revision_order=2, pdf_document_id=7002)
    assert pdf_events(capture_context, source, [first], VerifiedRange(10, 12)).accepted == 1
    pdf_events(capture_context, source, [latest], VerifiedRange(12, 14))
    with Session(capture_context[2]) as db:
        orders = db.scalars(select(Revision.source_order).join(Job, Job.revision_id == Revision.id)
                            .where(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True))).all()
        assert orders == [1]
    assert pdf_events(capture_context, source, [middle], VerifiedRange(14, 15)).accepted == 1
    with Session(capture_context[2]) as db:
        orders = db.scalars(select(Revision.source_order).join(Job, Job.revision_id == Revision.id)
                            .where(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True))).all()
        assert set(orders) == {1, 2, 3}
    adapter = FixturePdfTransport({101: pdf_wire(latest, len(data))}, data)
    reader = make_pdf_reader(capture_context, source, adapter.client)
    for _ in range(3):
        assert asyncio.run(reader.work_once())
    assert adapter.requests == [101, 101]
    with Session(capture_context[2]) as db:
        jobs = db.scalars(select(Job).where(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True))).all()
        assert all(job.state == "done" for job in jobs)
        snapshot = db.scalars(select(TelegramPdfSnapshot)).one()
        assert db.get(Revision, (source[0], source[1], snapshot.revision_id)).source_order == 3


@pytest.mark.parametrize("reason", ["reference", "forward", "protected", "spoiler", "message_ttl", "pdf_ttl", "size", "mime"])
def test_native_pdf_requires_a_permitted_unprotected_public_document(capture_context, reason):
    allowed = AccessMode.REFERENCE if reason == "reference" else AccessMode.ANALYZE
    source = register(capture_context, FEED, mode=allowed)
    update = event(message=101, pdf_document_id=7001, pdf_size=100)
    message = pdf_wire(update, MAX_PDF_BYTES + 1 if reason == "size" else 100,
                       content_type="image/png" if reason == "mime" else "application/pdf")
    if reason == "forward":
        message.fwd_from = types.MessageFwdHeader(update.occurred_at)
    elif reason == "protected":
        message.noforwards = True
    elif reason == "spoiler":
        message.media.spoiler = True
    elif reason == "message_ttl":
        message.ttl_period = 60
    elif reason == "pdf_ttl":
        message.media.ttl_seconds = 60
    decoded = decode_message(message, FEED, 12, allowed, revision_order=1)
    assert decoded is not None
    pdf_events(capture_context, source, [decoded], VerifiedRange(10, 12))
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramCapturePdf)).first() is None
        assert db.scalars(select(Job).where(Job.stage.startswith(TELEGRAM_PDF_PREFIX, autoescape=True))).first() is None


@pytest.mark.parametrize("change", ["revoked", "replaced", "size_mismatch", "text_unavailable"])
def test_native_pdf_discards_text_after_source_change_or_invalid_payload(capture_context, change):
    client, headers, engine, _ = capture_context
    source = register(capture_context, FEED)
    data = fixture_pdf("" if change == "text_unavailable" else BODY)
    update = event(message=101, text=None, pdf_document_id=7001, pdf_size=len(data), revision_order=1)
    assert pdf_events(capture_context, source, [update], VerifiedRange(10, 12)).accepted == 1
    messages = {101: pdf_wire(update, len(data))}

    def after_download_starts():
        if change == "revoked":
            assert client.post(f"/sources/{source[1]}/revoke", headers=headers).status_code == 200
        elif change == "replaced":
            messages[101] = pdf_wire(replace(update, pdf_document_id=7002), len(data))

    adapter = FixturePdfTransport(messages, data, action=after_download_starts,
                                  length_delta=1 if change == "size_mismatch" else 0)
    assert asyncio.run(make_pdf_reader(capture_context, source, adapter.client).work_once())
    assert all(stream.closed for stream in adapter.streams)
    if change == "revoked":
        stream, = adapter.streams
        assert stream.yielded == 1
    with Session(engine) as db:
        assert db.scalars(select(TelegramPdfSnapshot)).first() is None
        q = select(Job).where(Job.stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX, autoescape=True))
        assert db.scalars(q).first() is None
