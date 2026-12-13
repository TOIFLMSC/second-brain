import asyncio
import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_ocr import FixtureEngine, screenshot
from test_personal_actions import BotEmulator
from test_personal_bot import CHAT, CONNECTION, begin, receive, received
from test_personal_delivery import prepared
from test_personal_input import input_prompt
from test_revocation import journal_for, stored_reference

from second_brain.analysis.ocr import MAX_IMAGE_BYTES, Recognition
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.capture_models import Capture, Job, ManualCaptureBinding
from second_brain.jobs import LOCAL_PREPARATION
from second_brain.telegram import personal_photo
from second_brain.telegram.delivery import BotSendUnknown
from second_brain.telegram.personal_photo_transport import (
    PhotoAccessChanged,
    PhotoUnavailable,
    download_photo,
    select_photo,
)
from second_brain.worker import run_once

linked_scenario = prepared
CAPTION = "Проверить расхождения после импорта."
FILE = {"file_id": "synthetic-photofile", "file_unique_id": "synthetic-image", "width": 850, "height": 220}
PATH = "photos/file_7.png"


def reply_photo(bot, prompt, **edits):
    return bot.reply(None, prompt, **({"photo": [FILE], "caption": CAPTION} | edits))


def photo_id(bot):
    match = re.search(r"Квитанция ([a-f0-9-]{36})", bot.messages[-1]["text"])
    assert match is not None, bot.messages[-1]["text"]
    return str(UUID(match[1]))


@pytest.mark.parametrize("has_text", [True, False])
def test_personal_photo_commits_one_local_result_and_same_receipt(linked_scenario, has_text):
    client, _, engine, workspace, _, proposal, _ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = input_prompt(bot)
    image = screenshot()
    reads = []
    recognizer = FixtureEngine()

    def download(photo, allowed):
        assert allowed()
        reads.append(photo.file_unique_id)
        return bytearray(image)

    bot.poller.download = download
    bot.poller.recognize = recognizer.recognize if has_text else lambda _: Recognition("fixture-1", ())
    event = reply_photo(bot, prompt, caption=CAPTION if has_text else None)
    key = photo_id(bot)
    receipt = bot.messages[-1]["text"]
    assert ("Текст распознан." if has_text else "Текст на снимке не найден.") in receipt
    assert "Restore rerninders" not in receipt and CAPTION not in receipt
    before = len(bot.messages)
    bot.replay(event)
    bot.replay(event.model_copy(update={"update_id": event.update_id + 100}))
    assert reads == ["synthetic-image"]
    assert [row["text"] for row in bot.messages[before:]] == [receipt, receipt]
    detail = client.get(f"/inbox/captures/{key}").json()
    assert detail["project_id"] == proposal["project_id"] and detail["photo_ocr"] is not None
    assert detail["note"] == (CAPTION if has_text else "")
    ocr, = client.get(f"/captures/{key}/ocr").json()
    assert ocr["image_digest"] == sha256(image).hexdigest()
    assert detail["photo_ocr"] == [
        {"text": line["text"], "needs_review": line["state"] == "needs_review"} for line in ocr["lines"]
    ]
    assert bool(detail["photo_ocr"]) is has_text and detail["origin"] is None
    with Session(engine) as db:
        capture = db.scalars(select(Capture).where(Capture.id == UUID(key))).one()
        assert db.scalars(select(Job.stage).where(Job.revision_id == capture.revision_id)).all() == [LOCAL_PREPARATION]
        assert len(db.scalars(select(OCRSnapshot)).all()) == 1
        assert len(db.scalars(select(ManualCaptureBinding)).all()) == 1
    journal_for(linked_scenario, workspace).record(capture.source_id, now=datetime.now(UTC))
    for path in (f"/inbox/captures/{key}", f"/captures/{key}/ocr"):
        denied = client.get(path)
        assert denied.status_code == 404 and CAPTION not in denied.text and "Restore rerninders" not in denied.text


def test_disabled_and_rejected_photos_do_not_access_transport(linked_scenario):
    _, _, engine, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = input_prompt(bot)
    reply_photo(bot, prompt)
    assert "распознавание сейчас недоступно" in bot.messages[-1]["text"]
    bot.poller.download = lambda *_: pytest.fail("A rejected photo accessed Telegram")
    bot.poller.recognize = lambda _: pytest.fail("A rejected photo reached OCR")
    before = len(bot.messages)
    reply_photo(bot, prompt, forward_origin={"type": "hidden_user"})
    reply_photo(bot, prompt, chat={"id": 551, "type": "group"})
    assert len(bot.messages) == before
    reply_photo(bot, prompt, media_group_id="synthetic-album")
    assert "Пришлите одно фото" in bot.messages[-1]["text"]
    bot.press("Отправить снимок снова")
    assert bot.prompt()["message_id"] != prompt["message_id"]
    reply_photo(bot, bot.prompt(), photo={"malformed": True})
    assert "Пришлите одно фото" in bot.messages[-1]["text"]
    with Session(engine) as db:
        assert db.scalars(select(ManualCaptureBinding)).first() is None


@pytest.mark.parametrize("phase", ["download", "recognition"])
def test_revoking_during_photo_processing_leaves_no_capture_snapshot_or_receipt(linked_scenario, phase):
    _, _, engine, workspace, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = input_prompt(bot)
    ref = stored_reference(linked_scenario)

    def revoke():
        journal_for(linked_scenario, workspace).record(ref.scope.source_id, now=datetime.now(UTC))

    def download(photo, allowed):
        assert allowed()
        if phase == "download":
            revoke()
        return bytearray(screenshot())

    bot.poller.download = download
    bot.poller.recognize = (
        FixtureEngine(action=revoke).recognize if phase == "recognition" else
        lambda _: pytest.fail("A photo reached OCR after revocation")
    )
    before = len(bot.messages)
    event = reply_photo(bot, prompt)
    assert [row["text"] for row in bot.messages[before:]] == [
        "Распознаём текст. Квитанция появится после сохранения.",
    ]
    bot.replay(event)
    assert len(bot.messages) == before + 1
    with Session(engine) as db:
        assert db.scalars(select(OCRSnapshot)).first() is None
        assert db.scalars(select(ManualCaptureBinding)).first() is None


def test_revoking_during_image_normalization_stops_ocr(linked_scenario, monkeypatch):
    _, _, engine, workspace, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    bot.poller.download = lambda *_: bytearray(screenshot())
    bot.poller.recognize = lambda _: pytest.fail("A revoked image reached OCR")
    ref = stored_reference(linked_scenario)
    prepare = personal_photo.prepare_image

    def normalize_then_revoke(data, media_type):
        image = prepare(data, media_type)
        journal_for(linked_scenario, workspace).record(ref.scope.source_id, now=datetime.now(UTC))
        return image

    monkeypatch.setattr(personal_photo, "prepare_image", normalize_then_revoke)
    reply_photo(bot, input_prompt(bot))
    assert not any("Снимок принят" in row["text"] for row in bot.messages)
    with Session(engine) as db:
        assert db.scalars(select(OCRSnapshot)).first() is None


@pytest.mark.parametrize("before_download", [True, False])
def test_archived_project_returns_an_explicit_failure(linked_scenario, before_download):
    client, headers, engine, _, _, proposal, _ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = input_prompt(bot)

    def archive():
        assert client.post(f"/projects/{proposal['project_id']}/archive", headers=headers).status_code == 200

    if before_download:
        archive()
        bot.poller.download = lambda *_: pytest.fail("Archived project accessed Telegram")
    else:
        bot.poller.download = lambda *_: bytearray(screenshot())
    bot.poller.recognize = FixtureEngine(action=archive).recognize
    reply_photo(bot, prompt)
    assert "Проект в архиве" in bot.messages[-1]["text"]
    with Session(engine) as db:
        assert db.scalars(select(OCRSnapshot)).first() is None
        assert db.scalars(select(ManualCaptureBinding)).first() is None


def test_photo_preparation_cannot_call_hosted_text_or_ocr_analysis(linked_scenario):
    client, _, engine, *_ = linked_scenario
    config = client.app.state.settings.revocations
    factory = sessionmaker(engine)
    while run_once(factory, config):
        pass
    bot = BotEmulator(linked_scenario)
    bot.poller.download = lambda *_: bytearray(screenshot())
    bot.poller.recognize = FixtureEngine().recognize
    reply_photo(bot, input_prompt(bot))
    key = photo_id(bot)
    with Session(engine) as db:
        row = db.scalars(select(Capture).where(Capture.id == UUID(key))).one()
        sources = frozenset({row.source_id})
    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(
        lambda _: pytest.fail("Private OCR reached a hosted provider"),
    ))
    runtime = AnalysisRuntime(provider, daily_token_limit=1000, hosted_sources=sources, ocr_sources=sources)
    assert run_once(factory, config, analysis=runtime)
    assert not run_once(factory, config, analysis=runtime)
    assert client.get(f"/inbox/captures/{key}").json()["status"] == "prepared"


def test_lost_receipt_confirmation_and_relink_do_not_redownload(linked_scenario):
    client, headers, engine, workspace, link, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    downloads = []

    def download(photo, _allowed):
        downloads.append(photo)
        return bytearray(screenshot())

    def lose_ack(chat_id, text, markup):
        message_id = bot.send(chat_id, text, markup)
        if text.startswith("Снимок принят"):
            raise BotSendUnknown("Synthetic loss of the receipt acknowledgement")
        return message_id

    bot.poller.download = download
    bot.poller.recognize = FixtureEngine().recognize
    bot.poller.send_card = lose_ack
    prompt = input_prompt(bot)
    event = reply_photo(bot, prompt)
    key = photo_id(bot)
    assert client.get(f"/inbox/captures/{key}").status_code == 200
    bot.poller.send_card = bot.send
    bot.replay(event)
    assert photo_id(bot) == key and len(downloads) == 1
    assert client.request("DELETE", CONNECTION, headers=headers, json={**link, "action": "unlink"}).status_code == 204
    challenge, next_link = begin(client, headers)
    assert receive(engine, workspace, received(challenge, 531)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=next_link, headers=headers).status_code == 200
    before = len(bot.messages)
    bot.replay(event)
    reply_photo(bot, prompt)
    assert len(bot.messages) == before and len(downloads) == 1


def receive_bytes(api_result, media_result, allowed=lambda: True):
    async def download():
        async with (
            httpx.AsyncClient(
                base_url="https://api.telegram.org/synthetic-api/",
                transport=httpx.MockTransport(api_result),
            ) as api,
            httpx.AsyncClient(
                base_url="https://api.telegram.org/synthetic-files/",
                transport=httpx.MockTransport(media_result),
            ) as files,
        ):
            return await download_photo(api, files, select_photo([FILE]), allowed)

    return asyncio.run(download())


def metadata(*, path=PATH, unique_id="synthetic-image"):
    return httpx.Response(200, stream=httpx.ByteStream(json.dumps({
        "ok": True, "result": {"file_unique_id": unique_id, "file_path": path},
    }).encode()))


@pytest.mark.parametrize("path", ["../private", "/photos/file_7.png", "https://example.test/x", "photos/%2e%2e/file"])
def test_metadata_cannot_change_the_file_endpoint(path):
    with pytest.raises(PhotoUnavailable):
        receive_bytes(lambda _: metadata(path=path), lambda _: pytest.fail("Unsafe metadata triggered a GET"))


def test_photo_download_checks_access_between_metadata_and_get():
    checks = iter((True, False))
    with pytest.raises(PhotoAccessChanged):
        receive_bytes(lambda _: metadata(), lambda _: pytest.fail("Revocation did not stop GET"), lambda: next(checks))


def test_deeply_nested_metadata_is_rejected_without_stopping_the_poller():
    with pytest.raises(PhotoUnavailable):
        receive_bytes(
            lambda _: httpx.Response(200, stream=httpx.ByteStream(b"[" * 4000 + b"]" * 4000)),
            lambda _: pytest.fail("Malformed metadata triggered a GET"),
        )


def test_photo_download_stream_is_bounded_and_redirects_remain_disabled():
    with pytest.raises(PhotoUnavailable):
        receive_bytes(lambda _: metadata(), lambda _: httpx.Response(
            200, stream=httpx.ByteStream(b"x" * (MAX_IMAGE_BYTES + 1)),
        ))
    with pytest.raises(PhotoUnavailable):
        receive_bytes(lambda _: metadata(), lambda _: httpx.Response(302, headers={"Location": "https://example.test/x"}))
    with pytest.raises(PhotoUnavailable):
        receive_bytes(lambda _: metadata(unique_id="other"), lambda _: pytest.fail("Mismatched ID triggered a GET"))

    def send(request):
        assert request.url.path == "/synthetic-api/getFile"
        assert json.loads(request.content)["file_id"] == FILE["file_id"]
        return metadata()

    def get(request):
        assert request.url.path == "/synthetic-files/" + PATH
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, stream=httpx.ByteStream(b"synthetic-image-bytes"))

    assert receive_bytes(send, get) == b"synthetic-image-bytes"
