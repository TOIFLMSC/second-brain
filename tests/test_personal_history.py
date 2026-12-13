import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_decisions import new_project, proposal_body, publish, refusal
from test_inbox import fixture_admin
from test_personal_actions import BotEmulator
from test_personal_bot import CHAT, CONNECTION, begin, receive, received
from test_personal_delivery import CODE, prepared
from test_revocation import journal_for
from test_sources import FixtureDirectory, change, grant, register

from second_brain.capture_models import Capture, ManualCaptureBinding
from second_brain.db import grant_runtime_privileges
from second_brain.telegram import interactions
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotReceiptCode,
)
from second_brain.telegram.delivery import BotSendUnknown

linked_scenario = prepared
EMPTY = "Решений по запросу нет"


def save_decision(client, headers, proposal, reason):
    response = client.post("/decisions", headers=headers, json=refusal(proposal, reason=reason))
    assert response.status_code == 201, response.text
    return response.json()


def history_prompt(bot):
    bot.press("Ещё")
    bot.press("Найти прошлую причину")
    return bot.prompt()


def result_code(bot):
    match = re.search(r"RD-[0-9A-F]{12}", bot.messages[-1]["text"])
    assert match is not None, bot.messages[-1]["text"]
    return match.group()


def test_search_returns_last_readable_decision_across_ideas_and_pins_the_edition(linked_scenario, decision_context):
    client, headers, engine, workspace, link, anchor, _ = linked_scenario
    bot = BotEmulator(linked_scenario)
    prompt = history_prompt(bot)
    bot.press("Найти по этому проекту")
    assert EMPTY in bot.messages[-1]["text"]
    save_decision(client, headers, anchor, "Первая причина в проекте")
    target = publish(decision_context, anchor["project_id"], source_order=2)
    assert target["idea_id"] != anchor["idea_id"] and target["version"] == anchor["version"]
    earlier = save_decision(client, headers, target, "Причина по другой идее")
    newer = publish(decision_context, anchor["project_id"], idea_id=target["idea_id"], source_order=3)
    assert newer["version"] == 2
    other_name = anchor["project_name"] + " II"
    other_project = client.post("/projects", headers=headers, json={
        "name": other_name, "question": "Проверка похожего названия",
    })
    assert other_project.status_code == 201
    other = other_project.json()["id"]
    assert client.post(f"/projects/{other}/confirm", headers=headers).status_code == 201
    other_target = publish(decision_context, other, source_order=4)
    other_receipt = save_decision(client, headers, other_target, "Более новая причина в другом проекте")

    bot.reply("неполное название", prompt)
    assert EMPTY in bot.messages[-1]["text"] and "неполное название" not in bot.messages[-1]["text"]
    event = bot.reply(f"  {anchor['project_name'].upper()}  ", prompt)
    code = result_code(bot)
    assert earlier["reason"] in bot.messages[-1]["text"]
    assert earlier["return_condition"] in bot.messages[-1]["text"]
    assert "редакция 1" in bot.messages[-1]["text"]
    before = len(bot.messages)
    bot.replay(event)
    assert len(bot.messages) == before
    bot.press("Найти по этому проекту")
    assert result_code(bot) == code
    assert client.get(CODE, params={"code": code.lower()}).json() == {
        "decision_id": earlier["id"], "version": 1, "idea_id": target["idea_id"], "title": target["title"],
    }
    bot.reply(f"  {other_name.upper()}  ", prompt)
    other_code = result_code(bot)
    assert other_code != code and other_receipt["reason"] in bot.messages[-1]["text"]
    assert client.get(CODE, params={"code": other_code}).json()["decision_id"] == other_receipt["id"]
    with Session(engine) as db:
        assert len(db.scalars(select(PersonalBotDelivery)).all()) == 1
        assert len(db.scalars(select(PersonalBotReceiptCode)).all()) == 2
        assert db.scalars(select(ManualCaptureBinding)).first() is None

    admin = fixture_admin(linked_scenario)
    try:
        with pytest.raises(DBAPIError, match="Cannot downgrade while cross-idea"), admin.begin() as conn:
            config = Config("alembic.ini")
            config.attributes["connection"] = conn
            command.downgrade(config, "020_personal_input")
    finally:
        admin.dispose()
    assert client.get(CODE, params={"code": code}).json()["decision_id"] == earlier["id"]

    assert client.request("DELETE", CONNECTION, headers=headers, json={**link, "action": "unlink"}).status_code == 204
    challenge, next_link = begin(client, headers)
    assert receive(engine, workspace, received(challenge, 531)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=next_link, headers=headers).status_code == 200
    assert client.get(CODE, params={"code": code}).status_code == 404
    assert client.get(CODE, params={"code": other_code}).status_code == 404
    before = len(bot.messages)
    bot.reply(anchor["project_name"], prompt)
    assert len(bot.messages) == before


def test_history_rejects_unconfirmed_foreign_ambiguous_and_expired_queries(linked_scenario, decision_context):
    client, headers, engine, _, _, anchor, _ = linked_scenario
    bot = BotEmulator(linked_scenario, lose_card_ack=True)
    save_decision(client, headers, anchor, "Скрытая причина")
    bot.lose_prompt_ack = True
    unbound = history_prompt(bot)
    before = len(bot.messages)
    bot.reply(anchor["project_name"], unbound)
    assert len(bot.messages) == before
    bot.lose_prompt_ack = False
    prompt = history_prompt(bot)
    before = len(bot.messages)
    bot.reply(anchor["project_name"], prompt, forward_origin={"type": "hidden_user"})
    bot.reply(anchor["project_name"], prompt, chat={"id": CHAT, "type": "group"})
    assert len(bot.messages) == before
    new_project(decision_context)
    bot.reply(anchor["project_name"], prompt)
    assert EMPTY in bot.messages[-1]["text"] and "Скрытая причина" not in bot.messages[-1]["text"]
    bot.press("Найти по этому проекту")
    assert "Скрытая причина" in bot.messages[-1]["text"]
    with Session(engine) as db, db.begin():
        db.execute(update(PersonalBotAction).where(
            PersonalBotAction.prompt_message_id == prompt["message_id"],
        ).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
    before = len(bot.messages)
    bot.reply(anchor["project_name"], prompt)
    assert len(bot.messages) == before


def test_target_scope_is_rechecked_after_preparing_the_telegram_result(linked_scenario, monkeypatch):
    client, headers, engine, workspace, _, anchor, _ = linked_scenario
    bot = BotEmulator(linked_scenario)
    save_decision(client, headers, anchor, "Более ранняя разрешённая причина")
    directory = FixtureDirectory()
    client.app.state.source_directory = directory
    sources = (client, headers, directory)
    source = register(sources)
    grant((client, headers, engine, None), source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    with Session(engine) as db:
        capture = db.scalars(select(Capture).where(Capture.source_id == UUID(source["id"]))).one()
    target = client.post("/testing/proposals", headers=headers, json=proposal_body(str(capture.id), anchor["project_id"]))
    assert target.status_code == 201
    receipt = save_decision(client, headers, target.json(), "Причина из отзываемого источника")

    prompt = history_prompt(bot)
    bot.reply(anchor["project_name"], prompt)
    code = result_code(bot)
    assert client.get(CODE, params={"code": code}).json()["decision_id"] == receipt["id"]
    before = len(bot.messages)
    send_history = interactions.send_history

    def revoke_before_send(*args):
        journal_for(linked_scenario, workspace).record(UUID(source["id"]), now=datetime.now(UTC))
        return send_history(*args)

    with monkeypatch.context() as context:
        context.setattr(interactions, "send_history", revoke_before_send)
        bot.reply(anchor["project_name"], prompt)
    assert len(bot.messages) == before
    assert client.get(CODE, params={"code": code}).status_code == 404
    bot.reply(anchor["project_name"], prompt)
    assert "Более ранняя разрешённая причина" in bot.messages[-1]["text"]
    assert receipt["reason"] not in bot.messages[-1]["text"]


def test_lost_ack_keeps_old_style_code_through_upgrade(linked_scenario):
    client, headers, _, _, _, anchor, _ = linked_scenario
    bot = BotEmulator(linked_scenario)
    saved = save_decision(client, headers, anchor, "Решение с кодом")
    prompt = history_prompt(bot)

    def lose_ack(chat_id, text, markup):
        bot.send(chat_id, text, markup)
        raise BotSendUnknown("Synthetic history acknowledgement lost")

    bot.poller.send_card = lose_ack
    bot.reply(anchor["project_name"], prompt)
    code = result_code(bot)
    assert client.get(CODE, params={"code": code}).json()["decision_id"] == saved["id"]
    admin = fixture_admin(linked_scenario)
    try:
        with admin.begin() as conn:
            config = Config("alembic.ini")
            config.attributes["connection"] = conn
            command.downgrade(config, "020_personal_input")
            command.upgrade(config, "head")
            schema = conn.exec_driver_sql("SELECT current_schema()").scalar_one()
            grant_runtime_privileges(conn, "sb_runtime", schema)
    finally:
        admin.dispose()
    assert client.get(CODE, params={"code": code}).json()["decision_id"] == saved["id"]
