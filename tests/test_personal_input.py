from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_decisions import proposal_body
from test_inbox import fixture_admin, manual
from test_personal_actions import BotEmulator
from test_personal_bot import BOT, CHAT
from test_personal_delivery import prepared
from test_revocation import journal_for
from test_sources import FixtureDirectory, change, grant, register

from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.capture_models import Capture, Job, ManualCaptureBinding, Revision
from second_brain.jobs import LOCAL_PREPARATION
from second_brain.telegram import bot_poll, interactions
from second_brain.telegram.bot_models import PersonalBotAction
from second_brain.worker import run_once

linked_scenario = prepared


def input_prompt(bot):
    bot.press("Ещё")
    bot.press("Ответить боту")
    prompt = bot.prompt()
    assert prompt["reply_markup"] == {"force_reply": True}
    return prompt


def capture_id(bot):
    receipt = bot.messages[-1]["text"]
    assert receipt.startswith("Ответ получен")
    return str(UUID(receipt.splitlines()[1].rsplit(" · ", 1)[1]))


def test_own_note_and_question_share_the_project_and_replay_receipt(linked_scenario):
    client, _, engine, _, _, proposal, _ = linked_scenario
    bot = BotEmulator(linked_scenario, lose_card_ack=True)
    prompt = input_prompt(bot)
    note = "Сверить сохранение исключений."
    event = bot.reply(note, prompt)
    first = capture_id(bot)
    receipt = bot.messages[-1]["text"]
    assert note not in receipt and "Ожидает обработки." in receipt
    before = len(bot.messages)
    bot.replay(event)
    assert len(bot.messages) == before + 1 and bot.messages[-1]["text"] == receipt
    bot.replay(event.model_copy(update={"update_id": event.update_id + 100}))
    assert len(bot.messages) == before + 2 and bot.messages[-1]["text"] == receipt
    question = "Сохраняются ли исключения?"
    bot.reply(question, prompt)
    second = capture_id(bot)
    items = client.get("/inbox", params={"project_id": proposal["project_id"]}).json()["items"]
    assert {row["id"] for row in items if row["kind"] == "capture"} == {first, second}
    for key, title, body in [(first, "Заметка из Telegram", note), (second, "Вопрос из Telegram", question)]:
        row = client.get(f"/inbox/captures/{key}").json()
        assert row["title"] == title and row["note"] == body and row["origin"] is None
        assert row["project_id"] == proposal["project_id"] and row["status"] == "pending"
    with Session(engine) as db:
        assert len(db.scalars(select(ManualCaptureBinding)).all()) == 2
    with Session(engine) as db, db.begin():
        db.execute(update(PersonalBotAction).where(
            PersonalBotAction.prompt_message_id == prompt["message_id"],
        ).values(expires_at=datetime.now(UTC) - timedelta(minutes=61)))
    before = len(bot.messages)
    bot.replay(event)
    assert len(bot.messages) == before + 1 and bot.messages[-1]["text"] == receipt


def test_input_rejects_foreign_forwarded_stale_and_unconfirmed_prompts(linked_scenario):
    _, _, engine, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    bot.lose_prompt_ack = True
    unbound = input_prompt(bot)
    bot.reply("Unacknowledged reply", unbound)
    bot.lose_prompt_ack = False
    prompt = input_prompt(bot)
    before = len(bot.messages)
    for extra in (
        {"forward_origin": {"type": "hidden_user"}}, {"forward_from_chat": {"id": 824}},
        {"sender_chat": {"id": CHAT}}, {"via_bot": {"id": 825}}, {"external_reply": {"origin": {}}},
        {"from": {"id": BOT.owner_user_id + 1, "is_bot": False}},
        {"chat": {"id": CHAT + 1, "type": "private"}}, {"chat": {"id": CHAT, "type": "group"}},
    ):
        bot.reply("Untrusted reply", prompt, **extra)
    bot.reply("Unrelated reply", bot.messages[0])
    assert len(bot.messages) == before
    bot.reply("/start synthetic-unusable", prompt)
    assert "своим текстом" in bot.messages[-1]["text"]
    with Session(engine) as db, db.begin():
        db.execute(update(PersonalBotAction).where(
            PersonalBotAction.prompt_message_id == prompt["message_id"],
        ).values(expires_at=datetime.now(UTC) - timedelta(seconds=10)))
    before = len(bot.messages)
    bot.reply("Late reply", prompt)
    assert len(bot.messages) == before
    with Session(engine) as db:
        assert db.scalars(select(ManualCaptureBinding)).first() is None


def test_new_confirmed_invitation_replaces_the_old_one(linked_scenario):
    bot = BotEmulator(linked_scenario)
    old = input_prompt(bot)
    bot.lose_prompt_ack = True
    lost = input_prompt(bot)
    bot.reply("Личное приглашение с подтверждением", old)
    previous_receipt = capture_id(bot)
    before = len(bot.messages)
    bot.reply("Неподтверждённое приглашение", lost)
    assert len(bot.messages) == before
    bot.lose_prompt_ack = False
    current = input_prompt(bot)
    before = len(bot.messages)
    bot.reply("Заменённое приглашение", old)
    assert len(bot.messages) == before
    bot.reply("Текущее приглашение", current)
    assert capture_id(bot) != previous_receipt


def test_bot_input_does_not_inherit_manual_sources_hosted_analysis(linked_scenario):
    client, headers, engine, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    with Session(engine) as db:
        row = db.scalars(select(Capture)).one()
        source_id = row.source_id
    user_origin = "https://telegram-input.invalid/manual-web"
    web_post = client.post("/inbox/captures", headers=headers, json={**manual(), "origin": user_origin})
    assert web_post.status_code == 201
    web_id = web_post.json()["capture_id"]
    assert client.get(f"/inbox/captures/{web_id}").json()["origin"] == user_origin
    # The existing card job may use the same source. Settle existing work without a hosted provider.
    config = client.app.state.settings.revocations
    factory = sessionmaker(engine)
    while run_once(factory, config):
        pass
    prompt = input_prompt(bot)
    bot.reply("Другая личная заметка с https://example.test/hidden", prompt)
    key = capture_id(bot)
    with Session(engine) as db:
        row = db.scalars(select(Capture).where(Capture.id == UUID(key))).one()
        revision = db.get(Revision, (row.workspace_id, row.source_id, row.revision_id))
        assert revision.local_only
        job = db.scalars(select(Job).where(Job.revision_id == row.revision_id)).one()
        assert job.stage == LOCAL_PREPARATION
    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(
        lambda _: pytest.fail("Personal input reached the hosted provider"),
    ))
    fetcher = DocumentFetcher(
        frozenset({"example.test"}),
        resolver=lambda _: pytest.fail("Personal input reached the linked URL resolver"),
    )
    runtime = AnalysisRuntime(provider, daily_token_limit=10_000, hosted_sources=frozenset({source_id}), fetcher=fetcher)
    assert run_once(factory, config, analysis=runtime)
    assert client.get(f"/inbox/captures/{key}").json()["status"] == "prepared"


def test_scope_revocation_during_capture_rolls_back_the_binding(linked_scenario, monkeypatch):
    client, _, engine, workspace, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = input_prompt(bot)
    before = len(bot.messages)
    journal = journal_for((client, None, engine, {}), workspace)
    save = interactions.save_manual_capture

    def save_then_revoke(db, config, workspace_id, body, scope, **options):
        result = save(db, config, workspace_id, body, scope, **options)
        journal.record(scope.source_id, now=datetime.now(UTC))
        return result

    monkeypatch.setattr(interactions, "save_manual_capture", save_then_revoke)
    event = bot.reply("Transient personal note", prompt)
    assert len(bot.messages) == before
    with Session(engine) as db:
        assert db.scalars(select(ManualCaptureBinding)).first() is None
        assert db.scalars(select(Capture).where(Capture.manual_request_id.is_not(None))).first() is None
    bot.replay(event)
    assert len(bot.messages) == before


def test_local_input_cannot_gain_an_ocr_analysis_job_or_lose_its_marker(linked_scenario):
    client, headers, engine, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    bot.reply("Личная заметка с локальной подготовкой.", input_prompt(bot))
    key = capture_id(bot)
    client.app.state.ocr_engine = object()
    ocr = client.post(
        f"/captures/{key}/ocr", content=b"synthetic-image",
        headers={**headers, "Content-Type": "image/png"},
    )
    assert ocr.status_code == 409 and ocr.json()["detail"] == "This capture uses local preparation"

    admin = fixture_admin(linked_scenario)
    try:
        with pytest.raises(DBAPIError, match="Cannot downgrade while local-only captures exist"), admin.begin() as conn:
            config = Config("alembic.ini")
            config.attributes["connection"] = conn
            command.downgrade(config, "019_personal_actions")
    finally:
        admin.dispose()
    with Session(engine) as db:
        row = db.scalars(select(Capture).where(Capture.id == UUID(key))).one()
        assert db.get(Revision, (row.workspace_id, row.source_id, row.revision_id)).local_only


def test_source_grants_are_separate_and_rechecked_before_receipt(linked_scenario, monkeypatch):
    client, headers, engine, workspace, link, proposal, _ = linked_scenario
    directory = FixtureDirectory()
    client.app.state.source_directory = directory
    sources = (client, headers, directory)
    source = register(sources)
    grant((client, headers, engine, None), source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    with Session(engine) as db:
        public = db.scalars(select(Capture).where(Capture.source_id == UUID(source["id"]))).one()
        manual_source = db.scalars(select(Capture.source_id).where(Capture.source_id != public.source_id)).one()
    body = proposal_body(str(public.id), proposal["project_id"])
    card = client.post("/testing/proposals", headers=headers, json=body)
    assert card.status_code == 201
    proposal = card.json()
    request = {
        "proposal_id": proposal["proposal_id"], "version": proposal["version"], "recipient_id": BOT.owner_user_id,
    }
    bot = BotEmulator((client, headers, engine, workspace, link, proposal, request))
    prompt = input_prompt(bot)
    delivered = bot_poll.deliver_effect

    def revoke_manual_before_send(factory, config, workspace_id, bot_config, effect, send):
        assert effect.kind == "input_receipt"
        journal_for(linked_scenario, workspace).record(manual_source, now=datetime.now(UTC))
        return delivered(factory, config, workspace_id, bot_config, effect, send)

    monkeypatch.setattr(bot_poll, "deliver_effect", revoke_manual_before_send)
    before = len(bot.messages)
    bot.reply("Личная заметка к публичной публикации.", prompt)
    assert len(bot.messages) == before
    with Session(engine) as db:
        captured = db.scalars(select(Capture).where(Capture.manual_request_id.is_not(None))).one()
        assert captured.source_id == manual_source
    assert client.get(f"/inbox/captures/{captured.id}").status_code == 404
    assert client.get(f"/ideas/{proposal['idea_id']}").status_code == 200
