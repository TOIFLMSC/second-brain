import asyncio
import json
import shutil
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from telethon import types
from test_topic_watch import PEER, READER, commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.codex_projects import CodexDiscovery
from second_brain.codex_turns import Result, run_turn
from second_brain.telegram import publication, topic_assets
from second_brain.telegram.local_research import CodexResearch
from second_brain.telegram.publication_media import Sample, mask_parts, prepare
from second_brain.telegram.topic_analysis import claim, process_once
from second_brain.telegram.topic_assets import SourceAsset
from second_brain.telegram.topic_photos import PhotoRequest
from second_brain.telegram.topic_watch import watch_state, watch_target
from second_brain.telegram.topic_watch_models import TopicFinding


def picture(color="white"):
    buffer = BytesIO()
    Image.new("RGB", (72, 72), color).save(buffer, format="JPEG")
    return buffer.getvalue()


def review(notes):
    return publication.SourceReview(summary="Read the diagram", mechanism="Test the bottleneck",
                                    transfer=["test"], observations=notes, uncertainty="")


def test_media_bindings_and_ephemeral_cleanup(tmp_path, monkeypatch):
    config = CodexDiscovery(tmp_path / "codex", tmp_path, {})
    saved, paths = {}, []
    client = CodexResearch(lambda *_: nullcontext(), nullcontext, cached=saved,
                           checkpoint=lambda tid, slot, payload: saved.update({slot: payload}))
    messages = [notice(1), notice(2, body=""), notice(3, body="")]
    media = [SourceAsset(2, "image/jpeg", picture()), SourceAsset(3, "text/plain", b"diagram")]

    async def turn(config, **kw):
        assert not kw.get("title") and not kw.get("search")
        assert kw["schema"]["title"] == "SourceReview"
        assert "diagram" in kw["prompt"]
        paths.extend(kw["media"])
        assert paths[-1].is_file()
        return Result(str(uuid4()), review([{"sample": 1, "finding": "A blue screen."},
                                            {"sample": 2, "finding": "A diagram."}]).model_dump_json())

    monkeypatch.setattr(publication, "run_turn", turn)
    result = publication.analyze(config, client, messages, (2, 3), media)
    assert set(publication.evidence(result)) == {2, 3}
    assert not paths[-1].exists()
    assert publication.analyze(config, client, messages, (2, 3), media) == result
    assert len(paths) == 1
    media[0] = SourceAsset(2, "image/jpeg", picture("blue"))
    publication.analyze(config, client, messages, (2, 3), media)
    assert len(paths) == 2 and not paths[-1].parent.exists()
    with pytest.raises(AnalysisInvalid):
        publication.analyze(config, client, messages, (3,), media)
    for notes in ([], [{"sample": 2, "finding": "Fake quote"}]):
        with pytest.raises(AnalysisInvalid):
            publication.grounded(review(notes), [Sample(2, "Фото")], [])


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Needs FFmpeg")
def test_video_audio_gif_and_limits(tmp_path):
    movie = tmp_path / "video.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=180x90:duration=2",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "aac",
                    str(movie)], check=True)
    gif = BytesIO()
    Image.new("RGB", (80, 80), "red").save(gif, format="GIF", save_all=True, duration=500,
                                            append_images=[Image.new("RGB", (80, 80), "blue")])
    wav = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(movie), "-f", "wav", "-"])
    samples, coverage = prepare([SourceAsset(1, "video/mp4", movie.read_bytes()), SourceAsset(2, "audio/wav", wav),
                                SourceAsset(3, "image/gif", gif.getvalue()), SourceAsset(4, "video/mp4", b"bad"),
                                SourceAsset(5, "", b"", "Changed")], tmp_path)
    assert sum(s.message == 1 and s.path.suffix == ".jpg" for s in samples) == 2
    assert [s.message for s in samples if s.path.suffix == ".wav"] == [1, 2]
    assert any(s.message == 3 and s.path.suffix == ".jpg" for s in samples)
    assert all(not c["samples"] and c["limits"] for c in coverage[-2:])


def setup_case(context, tmp_path, monkeypatch, *, caption=""):
    client, headers, factory, source, settings = context
    settings = replace(settings, codex_discovery=CodexDiscovery(tmp_path / "codex", tmp_path, {}))
    monkeypatch.setenv("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE", str(source))
    monkeypatch.setenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE", str(source))
    pid = client.post("/projects", headers=headers, json={"name": "Demo", "question": "Why?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    post = notice(11, body=caption).model_copy(update={"photo_id": 77, "document_id": 0})
    commit(factory, settings, target, None, page(post))
    commit(factory, settings, target, cursor(factory, target), page())
    return target, factory, settings, post


def test_leased_reader_excludes_other_posts(watch_context, tmp_path, monkeypatch):  # noqa: F811
    from second_brain.telegram.catalog import CatalogError

    target, factory, settings, post = setup_case(watch_context, tmp_path, monkeypatch)
    with factory() as db:
        job = claim(db, settings, target.source_id, deep_hosted=True, codex_limit=8, review_publication=True)
    request = PhotoRequest(source_id=target.source_id, generation=target.generation,
                           lease=job.lease, message_ids=[11])
    blob = picture()

    async def address(scope):
        return types.InputChannel(PEER, 7)

    async def call(req):
        assert [i.id for i in req.id] == [11]
        photo = types.Photo(77, 12, b"x", post.occurred_at, [types.PhotoSize("m", 72, 72, len(blob))], 3)
        msg = types.Message(11, types.PeerChannel(PEER), post.occurred_at, "", media=types.MessageMediaPhoto(photo=photo))
        return types.messages.Messages(messages=[msg], chats=[], topics=[], users=[])

    async def download(location, expected, dc, kind, allowed):
        assert await allowed()
        return blob

    catalog = SimpleNamespace(private_address=address, call=call)
    media = SimpleNamespace(directory=SimpleNamespace(account_id=READER), download_media=download)
    result = asyncio.run(topic_assets.read_assets(factory, settings, request, catalog, media))
    assert result["items"][0]["content"] and result["items"][0]["message"] == 11
    with pytest.raises(CatalogError):
        asyncio.run(topic_assets.read_assets(factory, settings, request.model_copy(update={"message_ids": [10]}),
                                             catalog, media))
    async def deleted(req):
        return types.messages.Messages(messages=[], chats=[], topics=[], users=[])
    catalog.call = deleted
    with pytest.raises(CatalogError) as missing:
        asyncio.run(topic_assets.read_assets(factory, settings, request, catalog, media))
    assert missing.value.code == "telegram_media_changed"
    catalog.call = call
    monkeypatch.delenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE")
    with pytest.raises(CatalogError):
        asyncio.run(topic_assets.read_assets(factory, settings, request, catalog, media))
    monkeypatch.setenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE", str(target.source_id))
    media.directory.account_id += 1
    with pytest.raises(CatalogError):
        asyncio.run(topic_assets.read_assets(factory, settings, request, catalog, media))


def test_media_only_reaches_research_and_review(watch_context, tmp_path, monkeypatch):  # noqa: F811
    from second_brain.telegram import topic_analysis

    target, factory, settings, _ = setup_case(watch_context, tmp_path, monkeypatch)
    monkeypatch.setattr(topic_assets, "fetch_assets", lambda request: [SourceAsset(11, "image/jpeg", picture())])

    async def turn(config, **kw):
        thread = str(uuid4())
        kw["on_start"](thread)
        with kw["permit"]():
            assert kw["media"][0].is_file()
        return Result(thread, review([{"sample": 1, "finding": "Visual comparison."}]).model_dump_json())

    def route(config, request, links, **kw):
        assert "Разбор Codex · Фото" in request.source_text()
        assert kw["codex"].publication["observations"][0]["message"] == 11
        return "No opportunity.", [], {}

    monkeypatch.setattr(publication, "run_turn", turn)
    monkeypatch.setattr(topic_analysis, "research", route)
    assert process_once(factory, settings, target.source_id, None, codex_limit=6)
    with factory() as db:
        assert watch_state(db, target).analysis_state == "review"
        body = db.get(TopicFinding, (target.workspace_id, target.source_id, 11)).body
        assert body["publication"]["model"] == "gpt-6.3-astra"
        assert body["transcripts"] == {} and "jpg" not in json.dumps(body)
    assert watch_context[0].get(f"/telegram-topic-watch/{target.source_id}").json()[
        "current"]["publication"]["observations"][0]["label"] == "Фото"


def test_cross_message_redaction_and_no_project_files(tmp_path, monkeypatch):
    from second_brain.telegram.topic_analysis import build_request

    config = CodexDiscovery(tmp_path / "missing", tmp_path, {})
    with pytest.raises(ValueError, match="ephemeral"):
        asyncio.run(run_turn(config, prompt="test", project_id="project", permit=nullcontext,
                             media=(tmp_path / "image.jpg",)))
    assert "SyntheticKey12345" not in "".join(mask_parts(["token", "SyntheticKey12345"]))
    messages = [notice(1, body="password:"), notice(2, body="SyntheticExampleAaBb")]

    async def checked(config, **kw):
        assert "SyntheticExampleAaBb" not in kw["prompt"]
        return Result(str(uuid4()), review([]).model_dump_json())

    monkeypatch.setattr(publication, "run_turn", checked)
    publication.analyze(config, CodexResearch(lambda *_: nullcontext(), nullcontext), messages, (1, 2), [])
    req = build_request(messages, (), observations={1: [("Фото", "Описание скриншота")]})
    assert "SyntheticExampleAaBb" not in req.source_text()
    note = publication.grounded(review([{"sample": 1, "finding": "See https://example.org for more context."}]),
                                [Sample(1, "Фото")], [])
    req = build_request(messages, (), observations=publication.evidence(note))
    assert "https://" not in req.source_text()
    assert req.fragments[1].sample == "Фото"


def test_media_provenance_comes_from_fragment_not_caption():
    from second_brain.analysis.extract import AnalysisOutput, ProjectContext, ProposalDraft, Quote
    from second_brain.telegram.topic_analysis import build_request, verified_results

    project = ProjectContext(uuid4(), 1, "Notes", "Search?", None, ())
    claim = "The search highlights a matching phrase."
    label = "Кадр ≈ 7 с"
    note = f"Разбор Codex · {label} — {claim}"
    # A forwarded caption can look exactly like a generated observation.
    request = build_request([notice(10, body=note), notice(11, body="")], (project,),
                            observations={11: [(label, note)]})
    draft = ProposalDraft(project_id=project.id, project_revision=1, title="Highlight matches",
                          benefit="Identify the right entry.", counterargument="May distract.",
                          check="Compare identical titles.", uncertainty="Needs a trial.",
                          missing_evidence=None, evidence=[Quote(fragment=i, quote=claim) for i in (1, 2)])
    output = AnalysisOutput(proposals=[draft])
    result, = verified_results(request, output, (10, 11), (10, 11), {})
    assert result["citations"] == [
        {"message_id": 10, "quote": claim},
        {"message_id": 11, "quote": claim, "kind": "media_observation", "sample": label},
    ]


def test_pdf_text_coverage_and_shared_budget(tmp_path, monkeypatch):
    from second_brain.telegram import publication_media

    async def pages(content):
        return ["password:", "SensitiveValueAbCd", "A page with a diagram"]

    monkeypatch.setattr(publication_media, "extract_pdf_pages", pages)
    samples, coverage = prepare([SourceAsset(1, "application/pdf", b"PDF"),
                                 SourceAsset(2, "text/plain", b"x" * 14000)], tmp_path)
    assert "SensitiveValueAbCd" not in "".join(sample.text for sample in samples)
    assert any(s.label.endswith("стр. 3") and "diagram" in s.text for s in samples)
    assert sum(len(s.text) for s in samples) == publication_media.MAX_DOC_CHARS
    assert "Только текстовый слой PDF" in coverage[0]["limits"]
    assert "Текст документа сокращён" in coverage[1]["limits"]

def test_hybrid_ocr_also_analyzes_caption_links(watch_context, tmp_path, monkeypatch):  # noqa: F811
    from second_brain.telegram import topic_analysis, topic_photos

    target, factory, settings, post = setup_case(
        watch_context, tmp_path, monkeypatch, caption="Guide https://docs.example/lesson")
    monkeypatch.delenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE")
    for key in ("TOPIC_OCR_SOURCE", "RELEVANCE_SOURCE", "PUBLIC_LINKS_SOURCE"):
        monkeypatch.setenv("SECOND_BRAIN_" + key, str(target.source_id))
    monkeypatch.setattr(topic_photos, "fetch_photos", lambda request: {11: "sample"})
    monkeypatch.setattr(topic_photos, "recognize", lambda hosted, photos: {11: "Screenshot text"})

    def analyze(_config, codex, originals, ids, media):
        assert codex.public_links and ids == (11,) and not media
        assert originals[0].body == post.body
        return {"observations": [], "references": [
            {"reference": 1, "finding": "Linked evidence", "messages": [11], "status": "read"}]}

    def route(config, request, links, **kw):
        assert "Screenshot text" in request.source_text()
        assert "Linked evidence" in request.source_text()
        return "No opportunity.", [], {}

    monkeypatch.setattr(publication, "analyze", analyze)
    monkeypatch.setattr(topic_analysis, "research", route)
    assert process_once(factory, settings, target.source_id, object(), codex_limit=6)
