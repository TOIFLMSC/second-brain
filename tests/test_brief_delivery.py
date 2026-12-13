import asyncio
import json
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_brief_schedule import ACTIONS, SCHEDULE, change, pair
from test_decisions import new_project, publish
from test_personal_bot import BOT, CHAT
from test_reader import FEED, register

from second_brain import brief_delivery
from second_brain.brief_delivery import dispatch_brief
from second_brain.brief_models import BriefRun, TelegramVerifiedWindow
from second_brain.brief_windows import PollWindow
from second_brain.comparison_models import PilotComparison
from second_brain.db import Owner
from second_brain.telegram import bot_poll
from second_brain.telegram.bot_poll import BotTransportError, PersonalBotPoller, send_proposal_card
from second_brain.telegram.delivery import BotSendUnknown


def activate(context):
    client, headers, engine, _ = context
    link = pair(context)
    result = client.post(ACTIONS, json=change("enable", 0, "00:00", link["link_id"]), headers=headers)
    assert result.status_code == 201, result.text
    due = datetime.fromisoformat(client.get(SCHEDULE).json()["next_due_at"])
    factory = sessionmaker(engine)
    with factory() as db:
        workspace = db.scalars(select(Owner.workspace_id)).one()
    return factory, client.app.state.settings.revocations, workspace, due


def send_at_due(schedule, send, clock=None, comparison_origin=None, *, local_comparison=False):
    factory, journal, workspace, due = schedule
    at = due + timedelta(seconds=2)
    dispatch_brief(factory, journal, workspace, BOT, PollWindow(at, due - timedelta(seconds=2)),
                   send, require_worker=lambda: None, clock=clock or (lambda: at), comparison_origin=comparison_origin,
                   local_comparison=local_comparison)


def run_state(schedule):
    with schedule[0]() as db:
        row = db.scalars(select(BriefRun)).one()
        return row.state, row.message_id, row.coverage_complete


def test_scheduled_brief_sends_only_one_guarded_message(decision_context):
    context = decision_context
    publish(context, new_project(context), title="Synthetic calendar release",
            next_step="Check https://example.test/temporary and token=fixture_value before importing.")
    schedule = activate(context)
    calls = []

    async def transport(request):
        assert run_state(schedule) == ("unknown", None, None)
        await request.aread()
        data = json.loads(request.content)
        assert data["chat_id"] == CHAT and data["protect_content"] is True
        assert "Synthetic calendar release" in data["text"]
        assert data["text"].index("Покрытие дня не подтверждено.") < data["text"].index("1. Synthetic")
        assert "https://example.test" not in data["text"] and "fixture_value" not in data["text"]
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 81, "chat": {"id": CHAT, "type": "private"}}})

    def send(chat, message, before_body):
        async def run():
            async with httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(transport)) as client:
                return await send_proposal_card(client, chat, message, before_body=before_body)
        return asyncio.run(run())

    send_at_due(schedule, send)
    send_at_due(schedule, send)
    assert calls == ["/sendMessage"]
    assert run_state(schedule) == ("sent", 81, False)


def test_comparison_mode_sends_a_single_private_link_without_review_content(decision_context):
    publish(decision_context, new_project(decision_context), title="Synthetic project information")
    schedule = activate(decision_context)
    messages = []

    def send(chat, message, before_body):
        before_body()
        assert chat == CHAT
        messages.append(message)
        return 81

    send_at_due(schedule, send, comparison_origin="https://private.example.test/")
    send_at_due(schedule, send, comparison_origin="https://private.example.test/")
    with schedule[0]() as db:
        row = db.scalars(select(BriefRun)).one()
        pair = db.scalars(select(PilotComparison)).one()
        assert row.day == pair.day and row.delivered_at == schedule[3] + timedelta(seconds=2)
        assert messages == [f"Second Brain · Сравнение обзоров\nhttps://private.example.test/?view=brief-comparison&day={pair.day}"]
        assert row.state == "sent"


def test_local_comparison_sends_one_protected_reminder_and_records_the_acknowledgement(decision_context):
    publish(decision_context, new_project(decision_context), title="Synthetic ordinary brief card")
    schedule = activate(decision_context)
    factory, _, _, due = schedule
    requested = []

    async def transport(request):
        body = json.loads(await request.aread())
        with factory() as db:
            row = db.scalars(select(BriefRun)).one()
            pair = db.scalars(select(PilotComparison)).one()
            assert row.day == pair.day and row.state == "unknown"
        assert body["chat_id"] == CHAT and body["protect_content"] is True
        assert body["text"] == (
            f"Second Brain · Сравнение обзоров\nДень сравнения · {pair.day:%d.%m.%Y}\n"
            "На компьютере откройте «Сегодня» → «Сравнить обзоры» и выберите указанный день."
        )
        requested.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 81, "chat": {"id": CHAT, "type": "private"}}})

    def send(chat, message, before_body):
        async def run():
            async with httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(transport)) as client:
                return await send_proposal_card(client, chat, message, before_body=before_body)
        return asyncio.run(run())

    send_at_due(schedule, send, local_comparison=True)
    send_at_due(schedule, send, local_comparison=True)
    assert requested == ["/sendMessage"]
    with factory() as db:
        row = db.scalars(select(BriefRun)).one()
        assert (row.state, row.message_id, row.delivered_at) == ("sent", 81, due + timedelta(seconds=2))


@pytest.mark.parametrize("local_comparison", [False, True])
def test_comparison_stays_frozen_when_private_acknowledgement_is_lost(capture_context, local_comparison):
    schedule = activate(capture_context)
    attempts = []

    def send(chat, message, before_body):
        before_body()
        attempts.append(message)
        raise BotSendUnknown("Synthetic lost acknowledgement")

    for _ in range(2):
        origin = None if local_comparison else "https://private.example.test"
        send_at_due(schedule, send, comparison_origin=origin, local_comparison=local_comparison)
    with schedule[0]() as db:
        row = db.scalars(select(BriefRun)).one()
        pair = db.scalars(select(PilotComparison)).one()
        assert row.state == "unknown" and row.day == pair.day and len(attempts) == 1
    result = capture_context[0].get(f"/brief/comparisons/{pair.day}")
    assert result.status_code == 200 and result.json()["id"] == str(pair.id)


def test_local_comparison_keeps_missed_window_without_a_catch_up_reminder(capture_context):
    factory, journal, workspace, due = activate(capture_context)
    now = due + timedelta(minutes=5)

    def forbidden(*_):
        pytest.fail("A missed window attempted a late Telegram reminder")

    dispatch_brief(factory, journal, workspace, BOT, PollWindow(now, None), forbidden,
                   require_worker=lambda: None, clock=lambda: now, local_comparison=True)
    with factory() as db:
        assert db.scalars(select(BriefRun)).one().state == "missed"
        assert db.scalars(select(PilotComparison)).one_or_none() is None


@pytest.mark.parametrize(("local", "origin"), [
    ("1", "https://private.example.test"), ("yes", ""), ("0", "http://example.test"),
])
def test_invalid_comparison_configuration_stops_the_poller_before_startup(monkeypatch, local, origin):
    monkeypatch.setenv("SECOND_BRAIN_COMPARISON_LOCAL", local)
    monkeypatch.setenv("SECOND_BRAIN_COMPARISON_WEB_ORIGIN", origin)

    def forbidden(*_, **__):
        pytest.fail("The worker tried to open a connection with an invalid comparison configuration")

    monkeypatch.setattr(bot_poll.Settings, "from_env", forbidden)
    monkeypatch.setattr(bot_poll, "create_engine", forbidden)
    with pytest.raises(SystemExit, match="comparison"):
        bot_poll.main()


@pytest.mark.parametrize("complete", [True, False])
def test_empty_daily_run_records_quiet_or_gap_without_sending(capture_context, complete):
    workspace, source, grant = register(capture_context, FEED)
    schedule = activate(capture_context)
    factory, _, _, due = schedule
    with factory.begin() as db:
        db.add(TelegramVerifiedWindow(
            workspace_id=workspace, source_id=source, generation=1, policy_ref=grant,
            covered_from=due - timedelta(hours=24 if complete else 12), covered_until=due,
            confirmed_pts=10,
        ))

    def forbidden(*args):
        pytest.fail("An empty scheduled brief must not call Telegram")

    send_at_due(schedule, forbidden)
    assert run_state(schedule) == ("quiet" if complete else "gap", None, complete)


@pytest.mark.parametrize("body_started", [True, False])
def test_scheduled_transport_failures_keep_conservative_receipts(decision_context, body_started):
    publish(decision_context, new_project(decision_context))
    schedule = activate(decision_context)
    calls = []

    def send(_chat, _message, before_body):
        calls.append(True)
        if body_started:
            before_body()
        raise BotSendUnknown("Synthetic lost acknowledgement")

    send_at_due(schedule, send)
    send_at_due(schedule, send)
    assert calls == [True]
    assert run_state(schedule) == ("unknown" if body_started else "unavailable", None, None)


def test_deadline_is_checked_at_the_guarded_request_body(decision_context):
    publish(decision_context, new_project(decision_context))
    schedule = activate(decision_context)
    now = schedule[3] + timedelta(seconds=2)
    released = []

    def send(_chat, message, before_body):
        nonlocal now
        now += timedelta(minutes=2)
        before_body()
        released.append(message)
        return 81

    send_at_due(schedule, send, clock=lambda: now)
    assert released == []
    assert run_state(schedule) == ("unavailable", None, None)


def test_closed_database_transaction_cannot_release_the_body(decision_context, monkeypatch):
    publish(decision_context, new_project(decision_context))
    schedule = activate(decision_context)
    held = []
    original = brief_delivery.delivery_scopes

    def observe(db, workspace):
        held.append(db)
        return original(db, workspace)

    monkeypatch.setattr(brief_delivery, "delivery_scopes", observe)

    def send(_chat, _message, before_body):
        held[0].connection().invalidate()
        before_body()
        pytest.fail("The recipient and evidence locks were released before the body")

    send_at_due(schedule, send)
    assert run_state(schedule) == ("unavailable", None, None)


@pytest.mark.parametrize("scenario", ["healthy", "outage", "clock_rollback"])
def test_ordinary_bot_poller_requires_continuity(decision_context, monkeypatch, scenario):
    publish(decision_context, new_project(decision_context))
    factory, journal, workspace, due = schedule = activate(decision_context)
    now, elapsed = due - timedelta(seconds=6), 100.0
    monkeypatch.setattr(bot_poll, "monotonic", lambda: elapsed)

    class Transport:
        failed = False

        def updates(self, _offset):
            if self.failed:
                raise BotTransportError("Synthetic outage")
            return []

    transport = Transport()
    calls = []

    def send(chat, _message, before_body):
        nonlocal now, elapsed
        if scenario == "clock_rollback":
            elapsed += 90
            now += timedelta(seconds=30)
        before_body()
        calls.append(chat)
        return 82

    poller = PersonalBotPoller(factory, workspace, BOT, transport, journal=journal,
                              send_brief=send, require_worker=lambda: None, clock=lambda: now)
    poller.poll_once()
    if scenario == "outage":
        transport.failed = True
        with pytest.raises(BotTransportError):
            poller.poll_once()
        transport.failed = False
    now, elapsed = due + timedelta(seconds=4), 110.0
    poller.poll_once()
    assert calls == ([CHAT] if scenario == "healthy" else [])
    expected = {"healthy": ("sent", 82, False), "outage": ("missed", None, None), "clock_rollback": ("unavailable", None, None)}
    assert run_state(schedule) == expected[scenario]
