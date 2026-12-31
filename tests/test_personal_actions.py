from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from test_capture import send
from test_decisions import proposal_body, publish, refusal
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT, CONNECTION, begin, receive, received
from test_personal_delivery import prepared, queue
from test_revocation import journal_for, stored_reference

from second_brain import decisions
from second_brain.capture_models import Grant
from second_brain.telegram import interactions
from second_brain.telegram.bot import BotUpdate
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
)
from second_brain.telegram.bot_poll import PersonalBotPoller
from second_brain.telegram.delivery import BotSendUnknown

linked_scenario = prepared


class BotEmulator:
    def __init__(self, scenario, *, lose_card_ack=False):
        self.pending = []
        self.messages = []
        self.answers = []
        self.offsets = []
        self.serial = 10
        self.lose_card_ack = lose_card_ack
        self.lose_prompt_ack = False
        client, _, engine, workspace, *_ = scenario
        self.poller = PersonalBotPoller(
            sessionmaker(engine), workspace, BOT, self, journal=client.app.state.settings.revocations, send_card=self.send,
        )
        queue(scenario)
        self.poller.poll_once()
        assert self.messages and self.messages[0]["chat"]["id"] == CHAT

    def updates(self, offset):
        self.offsets.append(offset)
        batch, self.pending = self.pending, []
        return batch

    def pairing_received(self, _):
        pytest.fail("Unexpected pairing")

    def answer_callback(self, key, answer):
        self.answers.append((key, answer))

    def send(self, chat_id, text, markup):
        message = {
            "message_id": 100 + len(self.messages), "text": text, "reply_markup": markup,
            "from": {"id": BOT.bot_id, "is_bot": True}, "chat": {"type": "private", "id": chat_id},
        }
        self.messages.append(message)
        if self.lose_card_ack and len(self.messages) == 1:
            raise BotSendUnknown("card acknowledgement lost")
        if self.lose_prompt_ack and markup and markup.get("force_reply"):
            raise BotSendUnknown("prompt acknowledgement lost")
        return message["message_id"]

    def run(self, **payload):
        self.serial += 1
        event = BotUpdate.model_validate({"update_id": self.serial, **payload})
        self.replay(event)
        return event

    def replay(self, event):
        self.pending.append(event)
        self.poller.poll_once()

    def named_button(self, label):
        for message in reversed(self.messages):
            for row in (message["reply_markup"] or {}).get("inline_keyboard", []):
                for option in row:
                    if option["text"] == label:
                        return option["callback_data"], message
        raise AssertionError(f"Button missing: {label}")

    def press(self, label, *, user=BOT.owner_user_id, patch=None):
        data, message = self.named_button(label)
        return self.run(callback_query={
            "id": f"synthetic-callback-{self.serial}", "from": {"id": user, "is_bot": False},
            "data": data, "message": {**message, **(patch or {})},
        })

    def prompt(self):
        return next(message for message in reversed(self.messages) if (message["reply_markup"] or {}).get("force_reply"))

    def reply(self, text, prompt=None, **extra):
        return self.run(message={
            "from": {"id": BOT.owner_user_id, "is_bot": False}, "chat": {"type": "private", "id": CHAT},
            "message_id": 1000 + self.serial, "text": text, "reply_to_message": prompt or self.prompt(), **extra,
        })


@pytest.mark.parametrize("constraint", [False, True])
def test_native_buttons_and_confirmation_share_web_receipt(linked_scenario, constraint):
    client, _, engine, _, _, proposal, _ = linked_scenario
    emulator = BotEmulator(linked_scenario, lose_card_ack=True)
    assert {option["text"] for row in emulator.messages[0]["reply_markup"]["inline_keyboard"] for option in row} == {
        "Посмотреть основание", "Отклонить", "Ещё",
    }
    data, _ = emulator.named_button("Посмотреть основание")
    assert len(data) == 32 and proposal["proposal_id"] not in data
    emulator.press("Посмотреть основание", patch={"reply_markup": None})
    assert len(emulator.messages) == 1 and emulator.answers[-1][1] == interactions.NEUTRAL
    emulator.press("Посмотреть основание")
    assert "Evidence for synthetic edition 1" in emulator.messages[-1]["text"]
    assert emulator.answers[-1][1] is None
    emulator.press("Ещё")
    assert "Код для журнала" in emulator.messages[-1]["text"]
    emulator.press("Отклонить")
    assert emulator.prompt()["text"] == "Почему отклоняете предложение?"
    old_prompt = emulator.prompt()
    if constraint:
        emulator.press("Use synthetic schedules")
        expected_reason = "Use synthetic schedules"
    else:
        emulator.reply("Изменился формат импорта.")
        expected_reason = "Изменился формат импорта."
    assert emulator.prompt()["text"] == "Когда вернуться к предложению?"
    before = len(emulator.messages)
    emulator.reply("Попытка использовать старую подсказку", old_prompt)
    assert len(emulator.messages) == before
    emulator.reply("После проверки исключённых дат.")
    assert client.get("/decisions").json() == []
    assert expected_reason in emulator.messages[-1]["text"]
    event = emulator.press("Сохранить отказ")
    receipt, = client.get("/decisions").json()
    assert receipt["reason"] == expected_reason and receipt["version"] == 1
    assert receipt["return_condition"] == "После проверки исключённых дат."
    assert any(receipt["id"] in message["text"] for message in emulator.messages)
    with Session(engine) as db:
        card = db.scalars(select(PersonalBotDelivery)).one()
        assert card.state == "unknown" and card.message_id is None and card.observed_card_message_id == 100
        assert db.scalars(select(PersonalBotDraft)).first() is None
        code = card.code
    assert client.get("/owner/telegram/card-code", params={"code": code}).json()["decision_id"] == receipt["id"]
    before = len(emulator.messages)
    emulator.replay(event)
    assert len(emulator.messages) == before
    emulator.press("Сохранить отказ")
    assert client.get("/decisions").json() == [receipt]
    assert any(receipt["id"] in message["text"] for message in emulator.messages[before:])


def test_two_channels_keep_first_reason_and_one_id(linked_scenario):
    client, headers, _, _, _, proposal, _ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить")
    emulator.reply("Причина в боте")
    emulator.reply("Перепроверить из Telegram")
    request = refusal(proposal, reason="Причина в Web", return_condition="Перепроверить из Web")
    with ThreadPoolExecutor(max_workers=2) as pool:
        bot = pool.submit(emulator.press, "Сохранить отказ")
        response = pool.submit(client.post, "/decisions", json=request, headers=headers).result(timeout=10)
        bot.result(timeout=10)
    assert response.status_code in (200, 201)
    receipt = response.json()
    assert client.get("/decisions").json() == [receipt]
    assert any(receipt["id"] in message["text"] for message in emulator.messages)
    assert any(receipt["reason"] in message["text"] for message in emulator.messages[-3:])


def test_lost_force_reply_does_not_accept_unbound_message_and_can_restart(linked_scenario):
    client, _, engine, *_ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.lose_prompt_ack = True
    emulator.press("Отклонить")
    lost_prompt = emulator.prompt()
    before = len(emulator.messages)
    emulator.reply("Причина для потерянной подсказки", lost_prompt)
    assert len(emulator.messages) == before
    with Session(engine) as db:
        assert db.scalars(select(PersonalBotDraft)).one().reason is None
    emulator.lose_prompt_ack = False
    emulator.press("Отклонить")
    assert emulator.prompt()["message_id"] != lost_prompt["message_id"]
    emulator.reply("Новая причина")
    emulator.reply("Условие")
    emulator.press("Отменить")
    assert emulator.answers[-1][1] == "Черновик отменён."
    emulator.press("Сохранить отказ")
    assert emulator.answers[-1][1] == "Шаг устарел. Откройте карточку снова."
    assert client.get("/decisions").json() == []


def test_foreign_mismatched_message_and_expired_buttons_leave_zero_decisions(linked_scenario, decision_context):
    client, _, _, _, _, _, _ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить", user=BOT.owner_user_id + 1)
    emulator.press("Посмотреть основание", patch={"chat": {"type": "group", "id": CHAT}})
    emulator.press("Посмотреть основание", patch={"message_id": 9999})
    assert len(emulator.messages) == 1 and all(answer == interactions.NEUTRAL for _, answer in emulator.answers)
    key, _ = emulator.named_button("Отклонить")
    admin = fixture_admin(decision_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(PersonalBotAction).where(PersonalBotAction.id == UUID(hex=key)).values(
                expires_at=datetime.now(UTC) - timedelta(seconds=2),
            ))
    finally:
        admin.dispose()
    emulator.press("Отклонить")
    assert emulator.answers[-1][1] == "Срок кнопки истёк. Откройте свежую карточку в Web."
    assert len(emulator.messages) == 1 and client.get("/decisions").json() == []


def test_new_revision_preserves_draft_until_second_explicit_confirmation(linked_scenario, decision_context):
    client, headers, engine, workspace, link, proposal, body = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить")
    emulator.reply("Нужен повтор эксперимента")
    emulator.reply("После повторной проверки")
    publish(decision_context, proposal["project_id"], idea_id=proposal["idea_id"], source_order=2,
            summary="В редакции 2 появился дополнительный пример.")
    emulator.press("Сохранить отказ")
    assert "Причина и условие остались в черновике." in emulator.messages[-1]["text"]
    assert client.get("/decisions").json() == []
    emulator.press("Проверить черновик для редакции 2")
    assert "Нужен повтор эксперимента" in emulator.messages[-1]["text"]
    assert client.get("/decisions").json() == []
    emulator.press("Сохранить отказ")
    receipt, = client.get("/decisions").json()
    assert receipt["version"] == 2 and receipt["reason"] == "Нужен повтор эксперимента"
    code = emulator.messages[-1]["text"].split()[-1]
    match = client.get("/owner/telegram/card-code", params={"code": code}).json()
    assert match["version"] == 2 and match["decision_id"] == receipt["id"]
    assert client.request("DELETE", CONNECTION, headers=headers, json={**link, "action": "unlink"}).status_code == 204
    challenge, next_link = begin(client, headers)
    assert receive(engine, workspace, received(challenge, 500)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=next_link, headers=headers).status_code == 200
    latest = publish(decision_context, proposal["project_id"], idea_id=proposal["idea_id"], source_order=3)
    assert client.post("/owner/telegram/deliveries", headers=headers, json={
        **body, "proposal_id": latest["proposal_id"], "version": 3,
    }).status_code == 202
    assert client.get("/owner/telegram/card-code", params={"code": code}).status_code == 404


def test_comparison_does_not_send_newer_scope_that_expires_after_render(linked_scenario, decision_context, monkeypatch):
    client, headers, _, workspace_id, _, current, _ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить")
    emulator.reply("Сначала повторить проверку")
    emulator.reply("После нового опыта")
    scope = stored_reference(decision_context).scope
    policy_id = uuid4()
    now = datetime.now(UTC)
    admin = fixture_admin(decision_context)
    try:
        with Session(admin) as db, db.begin():
            db.add(Grant(workspace_id=workspace_id, source_id=scope.source_id, id=policy_id, mode="analyze",
                         starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=1)))
        capture = send(decision_context, source_order=2, policy_ref=str(policy_id), delivery_key="new-grant", note="Новое основание.")
        assert capture.status_code == 201
        newer = client.post("/testing/proposals", headers=headers, json={
            **proposal_body(capture.json()["capture_id"], current["project_id"]), "idea_id": current["idea_id"],
        })
        assert newer.status_code == 201
        render = interactions.render_effect

        def expire_after_render(*args):
            parts = render(*args)
            with admin.begin() as conn:
                conn.execute(update(Grant).where(Grant.id == policy_id).values(expires_at=now - timedelta(seconds=1)))
            return parts

        monkeypatch.setattr(interactions, "render_effect", expire_after_render)
        before = len(emulator.messages)
        emulator.press("Сохранить отказ")
        assert len(emulator.messages) == before
        assert client.get("/decisions").json() == []
    finally:
        admin.dispose()


def test_closed_draft_yields_web_receipt_when_old_prompt_is_answered(linked_scenario):
    client, headers, engine, _, _, proposal, _ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить")
    prompt = emulator.prompt()
    saved = client.post("/decisions", json=refusal(proposal), headers=headers)
    assert saved.status_code == 201
    emulator.reply("Лишний текст не должен попасть в журнал", prompt)
    assert any(saved.json()["id"] in message["text"] for message in emulator.messages)
    assert client.get("/decisions").json() == [saved.json()]
    with Session(engine) as db:
        assert db.scalars(select(PersonalBotDraft)).first() is None


def test_incomplete_card_only_offers_basis_and_journal(linked_scenario, decision_context):
    *_, proposal, previous = linked_scenario
    latest = publish(decision_context, proposal["project_id"], idea_id=proposal["idea_id"], source_order=2,
                     missing_evidence="Нужен ещё один пример.")
    emulator = BotEmulator((*linked_scenario[:-1], {**previous, "proposal_id": latest["proposal_id"], "version": 2}))
    menu = emulator.messages[0]["reply_markup"]["inline_keyboard"]
    assert {button["text"] for row in menu for button in row} == {"Посмотреть основание", "Ещё"}


def test_independent_revocation_between_write_and_commit_rolls_back_receipt(linked_scenario, decision_context, monkeypatch):
    client, _, _, workspace_id, *_ = linked_scenario
    emulator = BotEmulator(linked_scenario)
    emulator.press("Отклонить")
    emulator.reply("Причина")
    emulator.reply("Условие")
    journal = journal_for(decision_context, workspace_id)
    revision = stored_reference(decision_context)
    record = interactions.record_decline

    def delete_before_commit(*args):
        result = record(*args)
        journal.record(revision.scope.source_id, now=datetime.now(UTC))
        return result

    monkeypatch.setattr(interactions, "record_decline", delete_before_commit)
    before = len(emulator.messages)
    emulator.press("Сохранить отказ")
    assert len(emulator.messages) == before and emulator.answers[-1][1] == interactions.NEUTRAL
    assert client.get("/decisions").json() == []
    emulator.press("Посмотреть основание")
    assert len(emulator.messages) == before and emulator.answers[-1][1] == interactions.NEUTRAL


def test_web_commit_uses_same_independent_revocation_barrier(linked_scenario, decision_context, monkeypatch):
    client, headers, _, workspace_id, _, proposal, _ = linked_scenario
    journal = journal_for(decision_context, workspace_id)
    ref = stored_reference(decision_context)
    record = decisions.record_decline

    def delete_before_commit(*args):
        result = record(*args)
        journal.record(ref.scope.source_id, now=datetime.now(UTC))
        return result

    monkeypatch.setattr(decisions, "record_decline", delete_before_commit)
    reply = client.post("/decisions", json=refusal(proposal), headers=headers)
    assert reply.status_code == 503
    assert client.get("/decisions").json() == []
