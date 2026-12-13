import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from test_decisions import expire_test_grant, new_project, publish, refusal
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT, CONNECTION, begin, receive, received
from test_revocation import journal_for, stored_reference
from test_sources import FixtureDirectory, change, grant, register

from second_brain.db import OwnerSession
from second_brain.telegram import bot_poll, delivery
from second_brain.telegram.bot_models import PersonalBotDelivery
from second_brain.telegram.bot_poll import BotTransportError, PersonalBotPoller, send_proposal_card
from second_brain.telegram.delivery import BotSendUnknown, dispatch_next, reserve_delivery

QUEUE = "/owner/telegram/deliveries"
STATUS = "/owner/telegram/delivery-status"
CODE = "/owner/telegram/card-code"


@pytest.fixture
def prepared(decision_context):
    client, headers, engine, _ = decision_context
    client.app.state.settings = replace(client.app.state.settings, personal_bot=BOT)
    proposal = publish(decision_context, new_project(decision_context))
    workspace = stored_reference(decision_context).scope.workspace_id
    challenge, link = begin(client, headers)
    assert receive(engine, workspace, received(challenge)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 200
    body = {key: proposal[key] for key in ("proposal_id", "version")} | {"recipient_id": BOT.owner_user_id}
    return client, headers, engine, workspace, link, proposal, body


def queue(prepared):
    response = prepared[0].post(QUEUE, json=prepared[6], headers=prepared[1])
    assert response.status_code == 202, response.text
    return response.json()


def drain(prepared, send):
    client, _, engine, workspace, *_ = prepared
    dispatch_next(sessionmaker(engine), client.app.state.settings.revocations, workspace, BOT, lambda chat, text, _: send(chat, text))


def test_unknown_ack_is_one_attempt_and_card_opens_same_edition(prepared):
    client, headers, _, _, _, proposal, body = prepared
    assert client.post(QUEUE, json=body).status_code == 403
    assert client.post(QUEUE, json={**body, "recipient_id": BOT.owner_user_id + 1}, headers=headers).status_code == 404
    assert client.post(QUEUE, json={**body, "version": 2}, headers=headers).status_code == 404
    queued = queue(prepared)
    assert queue(prepared) == queued
    calls = []

    # Read the committed reservation from another session without serializing on the live link.
    def lost_ack(chat, message):
        calls.append((chat, message))
        with Session(prepared[2]) as db:
            reserved = db.scalars(select(PersonalBotDelivery)).one()
            assert reserved.state == "unknown" and reserved.attempted_at is not None
        raise BotSendUnknown("Synthetic lost acknowledgement")

    drain(prepared, lost_ack)
    drain(prepared, lost_ack)
    assert len(calls) == 1 and calls[0][0] == CHAT
    message = calls[0][1]
    assert proposal["title"] in message and proposal["project_name"] in message
    code = delivery.CARD_CODE.search(message).group()
    state = client.get(STATUS).json()["delivery"]
    assert state["id"] == queued["id"] and state["state"] == "unknown" and state["attempted_at"]
    lookup = client.get(CODE, params={"code": code.lower()}).json()
    assert lookup == {"idea_id": proposal["idea_id"], "version": 1, "decision_id": None, "title": proposal["title"]}
    receipt = client.post("/decisions", json=refusal(proposal), headers=headers)
    assert receipt.status_code == 201
    assert client.get(CODE, params={"code": code}).json()["decision_id"] == receipt.json()["id"]
    assert queue(prepared)["id"] == queued["id"]


def test_same_generation_concurrent_enqueue_and_workers_send_one_card(prepared):
    with ThreadPoolExecutor(max_workers=2) as pool:
        queued = list(pool.map(lambda _: queue(prepared), range(2)))
    assert queued[0]["id"] == queued[1]["id"]

    sends = []

    def send(chat_id, text):
        sends.append((chat_id, text))
        return 81

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: drain(prepared, send), range(2)))
    assert len(sends) == 1
    with Session(prepared[2]) as db:
        delivery = db.scalars(select(PersonalBotDelivery)).one()
        assert delivery.state == "sent" and delivery.message_id == 81


def test_crash_after_reservation_cannot_resend(prepared):
    queued = queue(prepared)
    with Session(prepared[2]) as db, db.begin():
        reserved = reserve_delivery(db, prepared[3], BOT, datetime.now(UTC))
        assert str(reserved) == queued["id"]
    drain(prepared, lambda *_: pytest.fail("a possibly attempted card was queued again"))
    assert prepared[0].get(STATUS).json()["delivery"]["state"] == "unknown"


def test_unlink_blocks_old_delivery_and_new_generation_cannot_open_its_code(prepared):
    client, headers, engine, workspace, link, *_ = prepared
    queue(prepared)
    with Session(engine) as db:
        old_code = db.scalars(select(PersonalBotDelivery.code)).one()
    assert client.request("DELETE", CONNECTION, json={**link, "action": "unlink"}, headers=headers).status_code == 204
    challenge, new_link = begin(client, headers)
    assert receive(engine, workspace, received(challenge, 2)) == CHAT
    assert new_link != link
    assert client.post(CONNECTION + "/confirm", json=new_link, headers=headers).status_code == 200
    drain(prepared, lambda *_: pytest.fail("delivery to a replaced generation"))
    assert client.get(CODE, params={"code": old_code}).status_code == 404
    assert client.get(STATUS).json()["delivery"] is None
    assert queue(prepared)["state"] == "queued"


def test_independent_revocation_during_preparation_fails_closed(prepared, decision_context, monkeypatch):
    client, _, engine, workspace, *_ = prepared
    queue(prepared)
    with Session(engine) as db:
        code = db.scalars(select(PersonalBotDelivery.code)).one()
    source_id = stored_reference(decision_context).scope.source_id
    journal = journal_for(decision_context, workspace)
    render = delivery.render_card

    def revoke_during_render(*args):
        journal.record(source_id, now=datetime.now(UTC))
        return render(*args)

    monkeypatch.setattr(delivery, "render_card", revoke_during_render)
    drain(prepared, lambda *_: pytest.fail("revoked data sent"))
    assert client.get(CODE, params={"code": code}).status_code == 404
    saved = client.get(STATUS).json()["delivery"]
    assert saved["state"] == "unavailable" and saved["card"] is None and saved["attempted_at"] is None


def test_grant_change_during_card_render_is_seen_at_send_boundary(prepared, decision_context, monkeypatch):
    queue(prepared)
    render = delivery.render_card

    def expire_during_render(*args):
        expire_test_grant(decision_context)
        return render(*args)

    monkeypatch.setattr(delivery, "render_card", expire_during_render)
    drain(prepared, lambda *_: pytest.fail("card used a cached grant"))
    saved = prepared[0].get(STATUS).json()["delivery"]
    assert saved["state"] == "unavailable" and saved["card"] is None


def test_superseded_passport_is_not_sent(prepared):
    client, headers, _, _, _, proposal, _ = prepared
    queue(prepared)
    saved = client.put(f"/projects/{proposal['project_id']}", headers=headers, json={
        "name": "Новое имя", "question": "Новый вопрос", "constraints": [],
    })
    assert saved.status_code == 200
    assert client.post(f"/projects/{proposal['project_id']}/confirm", headers=headers).status_code == 201
    drain(prepared, lambda *_: pytest.fail("card used an older passport"))
    assert client.get(STATUS).json()["delivery"]["state"] == "unavailable"


def test_undelivered_new_card_does_not_hide_an_uncertain_attempt(prepared, decision_context):
    client, headers, _, _, _, _, body = prepared
    old = queue(prepared)

    def timeout(*_):
        raise BotSendUnknown("synthetic loss")

    drain(prepared, timeout)
    newest = publish(decision_context, new_project(decision_context), source_order=2)
    new = client.post(QUEUE, headers=headers, json={**body, "proposal_id": newest["proposal_id"]})
    assert new.status_code == 202 and new.json()["id"] != old["id"]
    status = client.get(STATUS).json()["delivery"]
    assert (status["id"], status["state"]) == (old["id"], "unknown")


def test_prior_acknowledged_card_does_not_hide_new_queue_or_unavailability(prepared, decision_context):
    client, headers, _, _, _, _, body = prepared
    queue(prepared)
    drain(prepared, lambda *_: 77)
    assert client.get(STATUS).json()["delivery"]["state"] == "sent"
    project = new_project(decision_context)
    newest = publish(decision_context, project, source_order=2)
    new = client.post(QUEUE, headers=headers, json={**body, "proposal_id": newest["proposal_id"]})
    assert new.status_code == 202
    visible = client.get(STATUS).json()["delivery"]
    assert (visible["id"], visible["state"]) == (new.json()["id"], "queued")
    assert client.post(f"/projects/{project}/archive", headers=headers).status_code == 200
    drain(prepared, lambda *_: pytest.fail("card from archived project was sent"))
    visible = client.get(STATUS).json()["delivery"]
    assert (visible["id"], visible["state"]) == (new.json()["id"], "unavailable")


@pytest.mark.parametrize("path", [CODE, STATUS])
def test_read_drops_card_if_session_expires_during_authorization(prepared, decision_context, monkeypatch, path):
    client, _, engine, *_ = prepared
    queue(prepared)
    with Session(engine) as db:
        code = db.scalars(select(PersonalBotDelivery.code)).one()
    show = delivery.visible_card

    def expire_after_read(*args):
        visible = show(*args)
        assert visible is not None
        admin = fixture_admin(decision_context)
        try:
            with admin.begin() as conn:
                conn.execute(update(OwnerSession).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        finally:
            admin.dispose()
        return visible

    monkeypatch.setattr(delivery, "visible_card", expire_after_read)
    reply = client.get(path, params={"code": code} if path == CODE else None)
    assert reply.status_code == 401 and "title" not in reply.json()


def test_26_hour_outage_survives_recovery_and_keeps_source_coverage(prepared, decision_context, monkeypatch):
    client, headers, engine, workspace, *_ = prepared
    adapter = FixtureDirectory()
    client.app.state.source_directory = adapter
    source = register((client, headers, adapter))
    grant(decision_context, source["id"], "analyze")
    assert change((client, headers, adapter), source, "coverage").status_code == 200
    first = client.get(STATUS).json()
    assert first["source_checked_at"] and first["last_poll"] is None and first["gap_after"] is None

    class Clock(datetime):
        position = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.position.astimezone(tz)

    class Transport:
        unavailable = False

        def updates(self, _):
            if self.unavailable:
                raise BotTransportError("synthetic outage")
            return []

    monkeypatch.setattr(bot_poll, "datetime", Clock)
    monkeypatch.setattr(delivery, "datetime", Clock)
    transport = Transport()
    poller = PersonalBotPoller(sessionmaker(engine), workspace, BOT, transport)
    poller.poll_once()
    baseline = client.get(STATUS).json()["last_poll"]
    Clock.position += timedelta(hours=26)
    transport.unavailable = True
    with pytest.raises(BotTransportError):
        poller.poll_once()
    status = client.get(STATUS).json()
    assert status["gap_after"] == baseline and status["gap_until"] is None
    assert status["source_checked_at"] == first["source_checked_at"]
    transport.unavailable = False
    PersonalBotPoller(sessionmaker(engine), workspace, BOT, transport).poll_once()
    status = client.get(STATUS).json()
    assert status["gap_after"] == baseline and status["last_poll"] == status["gap_until"]
    assert status["source_checked_at"] == first["source_checked_at"]


def test_card_transport_checks_identity_and_hard_deadline(monkeypatch):
    async def verify():
        async def handler(request):
            assert request.url.path.endswith("/sendMessage")
            if delay:
                await asyncio.sleep(10)
            return httpx.Response(200, json={"ok": True, "result": {
                "message_id": 19, "chat": {"id": recipient, "type": "private"},
            }})

        async with httpx.AsyncClient(base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(handler)) as client:
            recipient, delay = CHAT, False
            assert await send_proposal_card(client, CHAT, "Synthetic") == 19
            recipient = CHAT + 1
            with pytest.raises(BotSendUnknown):
                await send_proposal_card(client, CHAT, "Synthetic")
            delay = True
            monkeypatch.setattr(bot_poll, "CARD_SEND_SECONDS", .02)
            with pytest.raises(BotSendUnknown):
                await send_proposal_card(client, CHAT, "Synthetic")

    asyncio.run(verify())
