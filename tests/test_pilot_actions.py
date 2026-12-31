import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

import httpx
import pytest
import test_pilot_grant
from sqlalchemy import select
from test_pilot_analysis import NOTE, configured, response_content
from test_pilot_delivery import bot_fixture
from test_pilot_delivery import directory_fixture as shared_directory
from test_pilot_delivery import pilot_setup as shared_pilot
from test_pilot_delivery import published_card as shared_card
from test_pilot_delivery import scoped_analysis as shared_analysis
from test_pilot_delivery import scoped_pilot as shared_scoped_pilot
from test_pilot_grant import point_observations
from test_retention import rules

from second_brain import captures, decisions, ideas, pilot_actions, pilot_analysis, pilot_bot
from second_brain.analysis import revisit
from second_brain.auth import digest
from second_brain.capture_models import Revision
from second_brain.decision_models import Decision, Proposal, ProposalContent
from second_brain.pilot_actions import PilotActions
from second_brain.pilot_analysis import analyze_approved_post
from second_brain.pilot_delivery import deliver_approved_card
from second_brain.pilot_probe import ProbeUnavailable
from second_brain.telegram import delivery, pilot_intake
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDraft,
    PersonalBotUpdate,
    PersonalBotUpdateFence,
)
from second_brain.telegram.bot_poll import (
    BotTransportError,
    PersonalBotPoller,
    TelegramBotAPI,
    locked_personal_poller,
)
from second_brain.telegram.pilot_intake import store_approved_posts

directory_fixture = shared_directory
pilot_setup = shared_pilot
scoped_analysis = shared_analysis
scoped_pilot = shared_scoped_pilot
published_card = shared_card

REASON = "The synthetic export loses dates."
CONDITION = "The export preserves recurring dates."


class PilotBotFixture:
    def __init__(self, published_card, client, *, readiness=None):
        self.local, self.factory, self.config, self.proposal_id = published_card
        self.bot = self.local.bot
        self.selection = self.local.approval.selection
        self.chat = {"type": "private", "id": self.selection.chat_id}
        self.owner = {"id": self.selection.owner_user_id, "is_bot": False}
        self.sender = {"id": self.bot.bot_id, "is_bot": True}
        self.messages = []
        self.answers = []
        self.batch = []
        self.offsets = []
        self.next_update = 0
        self.lose = None
        self.gate = readiness or (lambda: None)
        transport = TelegramBotAPI(client, before_body=readiness)
        self.send = partial(bot_fixture, httpx.MockTransport(self.outbound))
        self.actions = PilotActions(self.local, self.factory, lambda: self.gate(), self.send, transport.answer_callback)
        self.poller = PersonalBotPoller(
            self.factory, self.selection.workspace_id, self.bot, transport, pilot=self.actions,
        )
        self.outcome = deliver_approved_card(self.local, self.factory, 105, self.proposal_id, self.gate, self.send)
        assert self.outcome.state == "sent"

    def service(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        if method == "getUpdates":
            self.offsets.append(payload.get("offset"))
            batch, self.batch = self.batch, []
            return httpx.Response(200, json={"ok": True, "result": batch})
        assert method == "answerCallbackQuery"
        self.answers.append(payload)
        return httpx.Response(200, json={"ok": True, "result": True})

    def outbound(self, request):
        assert request.url.path.endswith("/sendMessage")
        payload = json.loads(request.content)
        assert payload["chat_id"] == self.chat["id"] and payload["protect_content"]
        row = {
            "message_id": 100 + len(self.messages), "chat": self.chat, "from": self.sender, "text": payload["text"],
            "reply_markup": payload.get("reply_markup"),
        }
        self.messages.append(row)
        if self.lose and self.lose in row["text"]:
            self.lose = None
            raise httpx.ReadTimeout("Synthetic lost acknowledgement")
        return httpx.Response(200, json={"ok": True, "result": row})

    def update(self, **payload):
        self.next_update += 1
        return {"update_id": self.next_update, **payload}

    def enqueue(self, update):
        self.batch.append(update)
        self.poller.poll_once()

    def button(self, label):
        for row in reversed(self.messages):
            for buttons in (row["reply_markup"] or {}).get("inline_keyboard", ()):
                for button in buttons:
                    if button["text"] == label:
                        return button["callback_data"], row
        raise AssertionError(f"Missing fixture button {label}")

    def draft_prompt(self):
        return next(row for row in reversed(self.messages) if (row["reply_markup"] or {}).get("force_reply"))

    def click(self, label, *, acknowledge=True, **message_override):
        token, anchor = self.button(label)
        update = self.update(callback_query={
            "id": f"synthetic-{self.next_update + 1}", "from": self.owner, "data": token,
            "message": {**anchor, **message_override},
        })
        if acknowledge:
            self.enqueue(update)
        return update

    def reply(self, text, *, acknowledge=True, **reference_override):
        anchor = self.draft_prompt()
        update = self.update(message={
            "message_id": 2000 + self.next_update, "from": self.owner, "chat": self.chat, "text": text,
            "reply_to_message": {**anchor, **reference_override},
        })
        if acknowledge:
            self.enqueue(update)
        return update


@pytest.fixture
def pilot_bot_fixture(published_card):
    fixture = None

    def emulate(request):
        return fixture.service(request)

    with httpx.Client(base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(emulate)) as client:
        fixture = PilotBotFixture(published_card, client)
        yield fixture


def enter_review(bot):
    bot.click("Отклонить")
    bot.reply(REASON)
    bot.reply(CONDITION)
    return bot.button("Сохранить отказ")


def test_pilot_refusal_uses_acknowledged_messages_and_opens_same_web_receipt(pilot_bot_fixture, capture_context):
    bot = pilot_bot_fixture
    client, _, _, _ = capture_context
    bot.click("Отклонить", message_id=999)
    bot.click("Отклонить", chat={"type": "group", "id": bot.chat["id"]})
    assert len(bot.messages) == 1
    bot.click("Отклонить")
    bot.reply("Wrong prompt", message_id=999)
    with bot.factory() as db:
        [draft] = db.scalars(select(PersonalBotDraft)).all()
        assert draft.reason is None
    bot.reply(REASON)
    bot.click("К причине")
    bot.reply(REASON)
    bot.reply(CONDITION)
    action, anchor = bot.button("Сохранить отказ")
    bot.click("Сохранить отказ", message_id=999)
    with bot.factory() as db:
        assert not db.scalars(select(Decision)).all()
    update = bot.click("Сохранить отказ")
    assert bot.messages[-1]["text"] == f"Отказ сохранён · редакция 1\nКод карточки {bot.outcome.code}."
    assert REASON not in bot.messages[-1]["text"]
    sent_count = len(bot.messages)
    bot.enqueue(update)
    assert len(bot.messages) == sent_count
    bot.click("Сохранить отказ")
    assert bot.outcome.code in bot.answers[-1]["text"]
    assert len(bot.messages) == sent_count
    with bot.factory() as db:
        saved = db.scalars(select(Decision)).one()
        assert saved.action_key == UUID(hex=action)
        assert db.get(PersonalBotAction, UUID(hex=action)).prompt_message_id == anchor["message_id"]
        assert not db.scalars(select(PersonalBotDraft)).all()
    lookup = client.get("/owner/telegram/card-code", params={"code": bot.outcome.code}).json()
    receipt = client.get(f"/decisions/{lookup['decision_id']}").json()
    assert lookup["version"] == 1 and lookup["decision_id"] == str(saved.id)
    assert (receipt["reason"], receipt["return_condition"]) == (REASON, CONDITION)


@pytest.mark.parametrize("drop", ["Почему отклоняете", "Проверьте решение"])
def test_unconfirmed_pilot_prompt_cannot_collect_a_reply_or_save_decision(pilot_bot_fixture, drop):
    bot = pilot_bot_fixture
    bot.lose = drop
    if drop.startswith("Почему"):
        bot.click("Отклонить")
        bot.reply(REASON)
        with bot.factory() as db:
            draft = db.scalars(select(PersonalBotDraft)).one()
            assert draft.reason is None and draft.prompt_message_id is None
        bot.click("Отклонить")
        bot.reply(REASON)
        bot.reply(CONDITION)
        bot.click("Сохранить отказ")
        with bot.factory() as db:
            assert db.scalars(select(Decision)).one().version == 1
    else:
        token, anchor = enter_review(bot)
        bot.click("Сохранить отказ")
        with bot.factory() as db:
            action = db.get(PersonalBotAction, UUID(hex=token))
            assert action.prompt_message_id is None
            assert not db.scalars(select(Decision)).all()
        bot.click("Отклонить")
        _, replacement = bot.button("Сохранить отказ")
        assert replacement["message_id"] != anchor["message_id"]
        bot.click("Сохранить отказ")
        with bot.factory() as db:
            assert db.scalars(select(Decision)).one().version == 1


def test_proof_loss_rolls_back_reason_and_unacknowledged_offset(pilot_bot_fixture):
    bot = pilot_bot_fixture
    bot.click("Отклонить")
    update = bot.reply(REASON, acknowledge=False)
    calls = 0

    def gate():
        nonlocal calls
        calls += 1
        if calls == 4:
            raise ProbeUnavailable("Synthetic proof loss before commit")

    bot.gate = gate
    with pytest.raises(ProbeUnavailable, match="before commit"):
        bot.enqueue(update)
    assert bot.poller.offset is None
    with bot.factory() as db:
        assert db.scalars(select(PersonalBotDraft.reason)).one() is None
        assert db.get(PersonalBotUpdate, (bot.selection.workspace_id, bot.bot.bot_id, update["update_id"])) is None
        assert db.get(PersonalBotUpdateFence, (
            bot.selection.workspace_id, bot.bot.bot_id, digest(str(update["update_id"])),
        )) is None
    bot.gate = lambda: None
    bot.enqueue(update)
    assert bot.poller.offset == update["update_id"] + 1
    with bot.factory() as db:
        assert db.scalars(select(PersonalBotDraft.reason)).one() == REASON


def test_old_pilot_confirmation_stays_read_only_after_identical_edit(pilot_bot_fixture):
    bot = pilot_bot_fixture
    token, anchor = enter_review(bot)
    edit = bot.local.approval.approved_at + timedelta(days=7)
    points = point_observations(bot.local.approval, edit_at=edit, second_body=NOTE)
    store_approved_posts(bot.factory, bot.config, bot.local.approval, points)
    assert analyze_approved_post(bot.local, bot.factory, 105, bot.gate).state == "published"
    bot.click("Сохранить отказ")
    assert "Появилась новая редакция" in bot.answers[-1]["text"]
    with bot.factory() as db:
        assert not db.scalars(select(Decision)).all()
        assert db.get(PersonalBotAction, UUID(hex=token)).prompt_message_id == anchor["message_id"]


@pytest.mark.parametrize("reported_after", [True, False])
def test_virtual_week_checks_when_the_edit_was_published(request, monkeypatch, capture_context, reported_after):
    month = 30 * 24 * 3600
    monkeypatch.setattr(test_pilot_grant, "rules", lambda: rules(
        telegram_text_seconds=month, derived_seconds=month, operational_seconds=month,
    ))
    bot = request.getfixturevalue("pilot_bot_fixture")
    client, _, _, _ = capture_context

    class Clock(datetime):
        fixed_now = datetime.now(UTC) + timedelta(minutes=1)

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    for module in (captures, decisions, ideas, pilot_actions, pilot_analysis, pilot_intake, revisit, delivery):
        monkeypatch.setattr(module, "datetime", Clock)
    enter_review(bot)
    bot.click("Сохранить отказ")
    token, _ = bot.button("Отклонить")
    with bot.factory() as db:
        old_button = db.get(PersonalBotAction, UUID(hex=token))
        old_decision = db.scalars(select(Decision)).one()
        old_content = db.get(ProposalContent, (old_decision.workspace_id, old_decision.idea_id, old_decision.version))
        revision_key = old_content.workspace_id, old_content.source_id, old_content.revision_id
        first_observed = db.get(Revision, revision_key).observed_at
    Clock.fixed_now = old_button.expires_at - timedelta(seconds=2)
    refreshed = replace(bot.local, recovery=replace(bot.local.recovery, archive_created_at=Clock.fixed_now))
    bot.actions.local = refreshed
    repeat = point_observations(refreshed.approval, second_body=NOTE)
    store_approved_posts(bot.factory, bot.config, refreshed.approval, repeat)
    with bot.factory() as db:
        assert db.get(Revision, revision_key).observed_at == first_observed
    edit_at = Clock.fixed_now if reported_after else old_decision.decided_at - timedelta(seconds=1)
    points = point_observations(refreshed.approval, edit_at=edit_at, second_body=CONDITION)
    store_approved_posts(bot.factory, bot.config, refreshed.approval, points)
    analytical = configured(refreshed, lambda _: httpx.Response(200, content=response_content(refreshed.approval, quote=CONDITION)))
    newer = analyze_approved_post(analytical, bot.factory, 105, bot.gate)
    assert newer.state == "published" and newer.proposal_id is not None
    with bot.factory() as db:
        proposal = db.scalar(select(Proposal).where(Proposal.id == newer.proposal_id))
        content = db.get(ProposalContent, (proposal.workspace_id, proposal.idea_id, proposal.version))
        assert proposal.version == 2
        assert content.revisit_state == ("condition_observed" if reported_after else "awaiting_condition")
        assert content.previous_decision_id == old_decision.id
    bot.click("Отклонить")
    assert "Появилась новая редакция" in bot.answers[-1]["text"]
    Clock.fixed_now = old_button.expires_at
    bot.click("Отклонить")
    assert "Срок кнопки истёк" in bot.answers[-1]["text"]
    Clock.fixed_now = old_decision.decided_at + timedelta(days=7)
    lookup = client.get("/owner/telegram/card-code", params={"code": bot.outcome.code}).json()
    assert lookup["version"] == 1 and lookup["decision_id"] == str(old_decision.id)
    receipt = client.get(f"/decisions/{old_decision.id}").json()
    assert (receipt["reason"], receipt["return_condition"]) == (REASON, CONDITION)


@pytest.mark.parametrize("call", ["getUpdates", "answerCallbackQuery"])
def test_pilot_control_methods_check_authority_before_body(call):
    def permit():
        raise ProbeUnavailable("Synthetic proof expires during setup")

    with httpx.Client(
        base_url="https://api.telegram.org/synthetic/",
        transport=httpx.MockTransport(lambda _: pytest.fail("A poll or acknowledgement reached the Bot API")),
    ) as client:
        transport = TelegramBotAPI(client, before_body=permit)
        with pytest.raises(ProbeUnavailable, match="expires during setup"):
            if call == "getUpdates":
                transport.updates(700)
            else:
                transport.answer_callback("synthetic", "Fixed status")


def test_pilot_and_normal_worker_cannot_own_two_polling_sessions(capture_context, pilot_bot_fixture):
    _, _, engine, _ = capture_context
    bot = pilot_bot_fixture
    with engine.connect() as control, engine.connect() as other:
        with locked_personal_poller(control, bot.selection.workspace_id, bot.bot.bot_id) as verify:
            verify()
            with pytest.raises(BotTransportError, match="already holds"), locked_personal_poller(
                other, bot.selection.workspace_id, bot.bot.bot_id,
            ):
                pytest.fail("The second consumer got the update lock")
        with locked_personal_poller(other, bot.selection.workspace_id, bot.bot.bot_id) as verify:
            verify()


def test_cli_requires_explicit_pilot_polling_confirmation(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pilot_bot", "--confirm-network-act"])
    monkeypatch.setattr(pilot_bot, "inspect_local_pilot", lambda *_: pytest.fail("Entered preflight"))
    with pytest.raises(SystemExit) as stopped:
        pilot_bot.main()
    assert stopped.value.code == 2
    assert "--confirm-network-actions" in capsys.readouterr().err
