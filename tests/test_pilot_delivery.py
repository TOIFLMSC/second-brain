import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from test_pilot_analysis import NOTE, configured, response_content
from test_pilot_analysis import directory_fixture as shared_directory
from test_pilot_analysis import pilot_setup as shared_pilot
from test_pilot_analysis import scoped_analysis as shared_analysis
from test_pilot_analysis import scoped_pilot as shared_scoped_pilot
from test_pilot_grant import point_observations

from second_brain import pilot_delivery
from second_brain.backup import BackupError
from second_brain.pilot_analysis import analyze_approved_post
from second_brain.pilot_delivery import deliver_approved_card
from second_brain.pilot_probe import ProbeUnavailable
from second_brain.telegram.bot_models import PersonalBotAction, PersonalBotDelivery, PersonalBotLink
from second_brain.telegram.bot_poll import send_proposal_card
from second_brain.telegram.buttons import PILOT_DECLINE
from second_brain.telegram.delivery import dispatch_next
from second_brain.telegram.pilot_intake import store_approved_posts

directory_fixture = shared_directory
pilot_setup = shared_pilot
scoped_analysis = shared_analysis
scoped_pilot = shared_scoped_pilot


@pytest.fixture
def published_card(scoped_analysis):
    local, factory, config = scoped_analysis
    ready = configured(local, lambda _: httpx.Response(200, content=response_content(local.approval)))
    result = analyze_approved_post(ready, factory, 105, lambda: None)
    assert result.proposal_id is not None
    return ready, factory, config, result.proposal_id


def bot_fixture(transport, chat_id, text, markup, before_body=None):
    async def run():
        async with httpx.AsyncClient(base_url="https://api.telegram.org/synthetic/", transport=transport) as client:
            return await send_proposal_card(client, chat_id, text, markup, before_body=before_body)

    return asyncio.run(run())


def test_pilot_delivery_transfers_one_code_and_web_opens_original_decision(capture_context, published_card):
    client, headers, _, _ = capture_context
    local, factory, config, proposal_id = published_card
    chat_id = local.approval.selection.chat_id
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.path.endswith("/sendMessage")
        payload = json.loads(request.content)
        assert payload["chat_id"] == chat_id
        assert payload["protect_content"] and payload["link_preview_options"]["is_disabled"]
        with factory() as witness:
            saved = witness.scalars(select(PersonalBotDelivery)).one()
            assert saved.state == "unknown" and saved.attempted_at is not None and saved.message_id is None
            assert payload["text"].split("\n\n") == [
                "Synthetic finding", saved.code,
                "В Second Brain откройте «Решения». Введите код в поле «Причина решения или код» и нажмите «Найти».",
            ]
            action = witness.scalars(select(PersonalBotAction)).one()
            assert action.kind == PILOT_DECLINE and action.prompt_message_id is None
            assert payload["reply_markup"]["inline_keyboard"] == [
                [{"text": "Скопировать код", "copy_text": {"text": saved.code}}],
                [{"text": "Отклонить", "callback_data": action.id.hex}],
            ]
        return httpx.Response(200, json={
            "ok": True, "result": {"message_id": 149, "chat": {"type": "private", "id": chat_id}},
        })

    send = partial(bot_fixture, httpx.MockTransport(respond))
    deliver = partial(deliver_approved_card, local, factory, 105, proposal_id, lambda: None, send)
    outcome = deliver()
    assert outcome.state == "sent" and outcome.code.startswith("SB-")
    assert deliver() == replace(outcome, repeated=True)
    dispatch_next(factory, config, local.identity.workspace_id, local.bot, send)
    with factory() as db:
        saved = db.scalars(select(PersonalBotDelivery)).one()
        assert saved.state == "sent" and saved.message_id == 149
        action = db.scalars(select(PersonalBotAction)).one()
        assert action.kind == PILOT_DECLINE and action.prompt_message_id == 149
    lookup = client.get("/owner/telegram/card-code", params={"code": outcome.code.lower()})
    assert lookup.status_code == 200 and lookup.json()["version"] == 1
    original = client.get(f"/ideas/{lookup.json()['idea_id']}", params={"version": 1})
    assert original.status_code == 200 and original.json()["title"] == "Synthetic finding"
    decision = client.post("/decisions", headers=headers, json={
        "proposal_id": str(proposal_id), "expected_version": 1, "action_key": str(uuid4()),
        "reason": "Synthetic initial reason", "return_condition": "Confirm the fixture on another export",
    })
    assert decision.status_code == 201
    assert deliver() == replace(outcome, repeated=True)
    edit = local.approval.approved_at + timedelta(days=7)
    points = point_observations(local.approval, edit_at=edit, second_body=NOTE + " Edit.")
    store_approved_posts(factory, config, local.approval, points)
    updated = analyze_approved_post(local, factory, 105, lambda: None)
    assert updated.state == "published" and updated.proposal_id != proposal_id
    by_code = client.get("/owner/telegram/card-code", params={"code": outcome.code}).json()
    assert by_code["version"] == 1 and by_code["decision_id"] == decision.json()["id"]
    with pytest.raises(ProbeUnavailable):
        deliver()
    assert len(requests) == 1
    revoked = client.post(f"/sources/{local.approval.selection.source_id}/revoke", headers=headers)
    assert revoked.status_code == 200
    assert client.get("/owner/telegram/card-code", params={"code": outcome.code}).status_code == 404


def test_concurrent_pilot_deliveries_share_one_code(published_card):
    local, factory, _, proposal_id = published_card
    simultaneous = Barrier(2, timeout=5)

    def run():
        initial = True

        def gate():
            nonlocal initial
            if initial:
                initial = False
                simultaneous.wait()

        def send(chat_id, _text, _markup, before_body):
            before_body()
            assert chat_id == local.approval.selection.chat_id
            return 149

        return deliver_approved_card(local, factory, 105, proposal_id, gate, send)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_run = executor.submit(run)
        second_run = executor.submit(run)
        first, second = first_run.result(timeout=10), second_run.result(timeout=10)
    assert first.code == second.code
    assert first.repeated != second.repeated
    assert (second if first.repeated else first).state == "sent"


@pytest.mark.parametrize("response", ["timeout", "wrong_chat", "wrong_type", "float_id", "error_after_send"])
def test_pilot_delivery_uncertain_attempt_is_never_replayed(published_card, response):
    local, factory, config, proposal_id = published_card
    requests = []

    def respond(request):
        requests.append(request)
        if response == "timeout":
            raise httpx.ReadTimeout("Synthetic timeout")
        if response == "error_after_send":
            raise ProbeUnavailable("Synthetic failure after reaching transport")
        chat_id = local.approval.selection.chat_id
        chat = {"type": "private", "id": chat_id}
        chat.update({
            "wrong_chat": {"id": chat_id + 1}, "wrong_type": {"type": "group"}, "float_id": {"id": float(chat_id)},
        }[response])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 149, "chat": chat}})

    send = partial(bot_fixture, httpx.MockTransport(respond))
    deliver = partial(deliver_approved_card, local, factory, 105, proposal_id, lambda: None, send)
    outcome = deliver()
    assert outcome.state == "unknown"
    assert deliver() == replace(outcome, repeated=True)
    dispatch_next(factory, config, local.identity.workspace_id, local.bot, send)
    with factory() as db:
        assert db.scalars(select(PersonalBotDelivery.state)).one() == "unknown"
    assert len(requests) == 1


@pytest.mark.parametrize("change", ["proof", "key", "time", "edit", "recipient"])
def test_pilot_delivery_rejects_changes_after_reserving(published_card, monkeypatch, change):
    local, factory, config, proposal_id = published_card
    base_time = datetime.now(UTC)

    class Clock(datetime):
        fixed_now = base_time

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    monkeypatch.setattr(pilot_delivery, "datetime", Clock)
    gates = 0

    def gate():
        nonlocal gates
        gates += 1
        if gates == 2 and change == "proof":
            raise ValueError("Synthetic damaged proof")
        if gates == 2 and change == "key":
            raise BackupError("Synthetic damaged key")
        if gates == 2 and change == "time":
            Clock.fixed_now += timedelta(minutes=2)

    load_card = pilot_delivery.load_card
    loads = 0

    def changed_card(*args):
        nonlocal loads
        loads += 1
        if loads == 2 and change == "edit":
            edit = local.approval.approved_at + timedelta(days=7)
            points = point_observations(local.approval, edit_at=edit, second_body=NOTE)
            store_approved_posts(factory, config, local.approval, points)
        if loads == 2 and change == "recipient":
            with factory.begin() as db:
                link = db.get(PersonalBotLink, (local.identity.workspace_id, local.bot.bot_id))
                link.chat_id += 1
        return load_card(*args)

    monkeypatch.setattr(pilot_delivery, "load_card", changed_card)
    outcome = deliver_approved_card(
        local, factory, 105, proposal_id, gate, lambda *_: pytest.fail("Invalid card reached Telegram"),
    )
    assert outcome.state == "unavailable"
    with factory() as db:
        saved = db.scalars(select(PersonalBotDelivery)).one()
        assert saved.attempted_at is None and saved.message_id is None


@pytest.mark.parametrize("failure", ["time", "proof", "archive"])
def test_pilot_delivery_checks_authority_at_the_request_body(published_card, monkeypatch, failure):
    local, factory, _, proposal_id = published_card
    base_time = datetime.now(UTC)
    writing = False
    if failure == "archive":
        local = replace(local, recovery=replace(
            local.recovery, archive_created_at=base_time - timedelta(days=1) + timedelta(seconds=1),
        ))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            delay = {"time": timedelta(minutes=2), "archive": timedelta(seconds=2)}
            now = base_time + delay.get(failure, timedelta()) if writing else base_time
            return now.astimezone(tz)

    def gate():
        if writing and failure == "proof":
            raise ValueError("Synthetic proof changes during connection setup")

    class SlowConnection(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            nonlocal writing
            writing = True
            with pytest.raises(ProbeUnavailable):
                await request.aread()
            raise ProbeUnavailable("No body bytes were released")

    monkeypatch.setattr(pilot_delivery, "datetime", Clock)
    outcome = deliver_approved_card(local, factory, 105, proposal_id, gate, partial(bot_fixture, SlowConnection()))
    assert writing and outcome.state == "unavailable"
    with factory() as db:
        assert db.scalars(select(PersonalBotDelivery.state)).one() == "unavailable"


def test_pilot_delivery_requires_the_explicit_message_and_proposal(published_card):
    local, factory, _, proposal_id = published_card
    for message, proposal in [(101, proposal_id), (105, uuid4())]:
        with pytest.raises(ProbeUnavailable, match="published for the approved edition"):
            deliver_approved_card(local, factory, message, proposal, lambda: None, lambda *_: pytest.fail("Wrong card sent"))
    with factory() as db:
        assert not db.scalars(select(PersonalBotDelivery)).all()


def test_delivery_cli_requires_the_full_network_confirmation_flag(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pilot_delivery", "--confirm-network-del"])
    monkeypatch.setattr(pilot_delivery, "inspect_local_pilot", lambda *_: pytest.fail("Entered preflight"))
    with pytest.raises(SystemExit) as stopped:
        pilot_delivery.main()
    assert stopped.value.code == 2
    assert "--confirm-network-delivery" in capsys.readouterr().err
