import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_access import PASSPHRASE
from test_inbox import fixture_admin
from test_revocation import journal_for

from second_brain import auth
from second_brain.db import Owner
from second_brain.restore import replay
from second_brain.telegram import bot
from second_brain.telegram.bot import BotUpdate, receive_start
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import PersonalBotLink, PersonalBotUpdate
from second_brain.telegram.bot_poll import BotTransportError, PersonalBotPoller, TelegramBotAPI

BOT = BotConfig(9101, "synthetic_reminders_bot", 4550)
CHAT = 4551
CONNECTION = "/owner/telegram/connection"


@pytest.fixture
def personal(capture_context):
    client, headers, engine, _ = capture_context
    client.app.state.settings = replace(client.app.state.settings, personal_bot=BOT)
    with Session(engine) as db:
        workspace_id = db.scalars(select(Owner.workspace_id)).one()
    return client, headers, engine, workspace_id


def begin(client, headers):
    response = client.post(CONNECTION, headers=headers)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    url = urlparse(result["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "t.me", f"/{BOT.username}")
    return parse_qs(url.query)["start"][0], {"link_id": result["link_id"]}


def received(token, update_id=1, *, user=BOT.owner_user_id, chat=CHAT, kind="private", **message):
    return BotUpdate.model_validate({"update_id": update_id, "message": {
        "from": {"id": user, "is_bot": False}, "chat": {"id": chat, "type": kind},
        "text": f"/start {token}", **message,
    }})


def receive(engine, workspace_id, update, *, now=None, config=BOT):
    with Session(engine) as db, db.begin():
        return receive_start(db, workspace_id, config, update, now or datetime.now(UTC))


def test_personal_pairing_requires_own_web_session_and_private_numeric_sender(personal):
    client, headers, engine, workspace_id = personal
    assert client.post(CONNECTION).status_code == 403
    token, link = begin(client, headers)
    status = client.get(CONNECTION)
    assert status.json()["state"] == "waiting_start" and token not in status.text
    assert status.headers["cache-control"] == "no-store"
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 409

    for event in (
        received(token, 1, user=BOT.owner_user_id + 1),
        received(token, 2, chat=-1001, kind="supergroup"),
        received(token, 3, forward_origin={"type": "user"}),
        received(token, 4, text=f"/start@other_bot {token}"),
    ):
        assert receive(engine, workspace_id, event) is None
        assert client.get(CONNECTION).json()["state"] == "waiting_start"

    valid = received(token, 5, text=f"/start@{BOT.username.upper()} {token}")
    assert receive(engine, workspace_id, valid) == CHAT
    assert receive(engine, workspace_id, valid) is None
    assert receive(engine, workspace_id, received(token, 6, chat=CHAT + 1)) is None
    assert client.get(CONNECTION).json()["state"] == "waiting_confirmation"

    original = client.cookies.get("sb_session")
    assert original is not None
    other = client.post("/session", json={"passphrase": PASSPHRASE})
    assert other.status_code == 201
    assert client.get(CONNECTION).json()["state"] == "unlinked"
    assert client.post(CONNECTION + "/confirm", json=link, headers={
        "X-CSRF-Token": other.json()["csrf_token"],
    }).status_code == 409
    client.cookies.clear()
    client.cookies.set("sb_session", original)

    confirmed = client.post(CONNECTION + "/confirm", json=link, headers=headers)
    repeat = client.post(CONNECTION + "/confirm", json=link, headers=headers)
    assert confirmed.status_code == 200 and confirmed.json() == repeat.json()
    assert confirmed.json() == {"state": "linked", **link, "expires_at": None}
    assert client.post(CONNECTION, headers=headers).status_code == 409
    with Session(engine) as db:
        saved = db.get(PersonalBotLink, (workspace_id, BOT.bot_id))
        assert (saved.user_id, saved.chat_id) == (BOT.owner_user_id, CHAT)
        assert saved.challenge_digest is None and saved.session_digest is None
        assert len(db.scalars(select(PersonalBotUpdate)).all()) == 6

    assert client.request("DELETE", CONNECTION, json={**link, "action": "cancel"}, headers=headers).status_code == 409
    assert client.get(CONNECTION).json()["state"] == "linked"
    assert client.request("DELETE", CONNECTION, json={**link, "action": "unlink"}, headers=headers).status_code == 204
    assert client.get(CONNECTION).json()["state"] == "unlinked"
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 409
    another, new_link = begin(client, headers)
    assert client.request("DELETE", CONNECTION, json={**link, "action": "unlink"}, headers=headers).status_code == 409
    assert receive(engine, workspace_id, received(token, 7)) is None
    assert receive(engine, workspace_id, received(another, 8)) == CHAT
    assert new_link != link


def test_unconfigured_and_expired_identity_fail_closed(personal):
    client, headers, engine, workspace_id = personal
    client.app.state.settings = replace(client.app.state.settings, personal_bot=None)
    assert client.get(CONNECTION).json()["state"] == "unconfigured"
    assert client.post(CONNECTION, headers=headers).status_code == 503
    client.app.state.settings = replace(client.app.state.settings, personal_bot=BOT)

    token, link = begin(client, headers)
    future = datetime.now(UTC) + timedelta(minutes=11)
    assert receive(engine, workspace_id, received(token), now=future) is None
    changed = replace(BOT, owner_user_id=BOT.owner_user_id + 1)
    assert receive(engine, workspace_id, received(token, 2, user=changed.owner_user_id), config=changed) is None
    assert receive(engine, workspace_id, received(token, 3)) == CHAT
    assert client.delete("/session", headers=headers).status_code == 204
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 401
    with Session(engine) as db:
        assert db.get(PersonalBotLink, (workspace_id, BOT.bot_id)) is None


def test_parallel_updates_claim_once_and_rollback_preserves_retry(personal):
    client, headers, engine, workspace_id = personal
    token, _ = begin(client, headers)
    first = received(token, 1)
    with Session(engine) as db:
        assert receive_start(db, workspace_id, BOT, first, datetime.now(UTC)) == CHAT
        db.rollback()
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(receive, engine, workspace_id, event) for event in [first, received(token, 2)]]
        assert [call.result() for call in calls].count(CHAT) == 1
    assert client.get(CONNECTION).json()["state"] == "waiting_confirmation"
    with Session(engine) as db:
        assert len(db.scalars(select(PersonalBotUpdate)).all()) == 2


def test_logout_serializes_with_challenge_creation(personal, monkeypatch):
    client, headers, engine, workspace_id = personal
    issue_locked, logout_entered, release = Event(), Event(), Event()
    lock_link, lock_session = bot.lock_link, auth.lock_owner_session

    def wait_in_start(*args):
        value = lock_link(*args)
        issue_locked.set()
        assert release.wait(5)
        return value

    def notice_logout(*args):
        logout_entered.set()
        lock_session(*args)

    monkeypatch.setattr(bot, "lock_link", wait_in_start)
    monkeypatch.setattr(auth, "lock_owner_session", notice_logout)
    with ThreadPoolExecutor(max_workers=2) as pool:
        issue = pool.submit(client.post, CONNECTION, headers=headers)
        try:
            assert issue_locked.wait(5)
            logout = pool.submit(client.delete, "/session", headers=headers)
            assert logout_entered.wait(5)
        finally:
            release.set()
        assert issue.result().status_code == 201
        assert logout.result().status_code == 204
    with Session(engine) as db:
        assert db.get(PersonalBotLink, (workspace_id, BOT.bot_id)) is None


def test_restore_disables_link_even_if_snapshot_had_active_recipient(personal, capture_context):
    client, headers, engine, workspace_id = personal
    token, link = begin(client, headers)
    assert receive(engine, workspace_id, received(token)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 200
    journal = journal_for(capture_context, workspace_id)
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            assert replay(db, journal, minimum_epoch=0) == 0
    finally:
        admin.dispose()
    assert client.get(CONNECTION).status_code == 401
    assert client.post("/session", json={"passphrase": PASSPHRASE}).status_code == 201
    assert client.get(CONNECTION).json()["state"] == "unlinked"
    assert receive(engine, workspace_id, received(token, 2)) is None


def test_poll_acknowledges_after_commit_and_does_not_repeat_uncertain_reply(personal):
    client, headers, engine, workspace_id = personal
    token, _ = begin(client, headers)
    event = received(token, 35)
    calls = []

    class Transport:
        polls = 0

        def updates(self, offset):
            self.polls += 1
            calls.append(offset)
            return [event] if self.polls <= 2 else []

        def pairing_received(self, chat_id):
            assert chat_id == CHAT
            assert client.get(CONNECTION).json()["state"] == "waiting_confirmation"
            calls.append("reply")
            raise BotTransportError("synthetic ambiguous delivery")

    transport = Transport()
    poller = PersonalBotPoller(sessionmaker(engine), workspace_id, BOT, transport)
    poller.poll_once()
    # The worker exits before sending the next offset. Telegram redelivers the update.
    poller = PersonalBotPoller(sessionmaker(engine), workspace_id, BOT, transport)
    poller.poll_once()
    poller.poll_once()
    poller.poll_once()
    assert calls == [None, "reply", None, 36, None]
    with Session(engine) as db:
        assert [row.update_id for row in db.scalars(select(PersonalBotUpdate)).all()] == [35]


def test_bot_api_verifies_account_and_uses_only_allowed_update_type():
    calls = []

    def handle(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append((method, json.loads(request.content)))
        if method == "getMe":
            result = {"id": BOT.bot_id, "username": BOT.username, "is_bot": True}
        elif method == "getUpdates":
            result = [{"update_id": 49, "channel_post": {"text": "ignored"}}]
        else:
            result = {"message_id": 11}
        return httpx.Response(200, json={"ok": True, "result": result})

    with httpx.Client(base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(handle)) as client:
        api = TelegramBotAPI(client)
        api.verify_identity(BOT)
        with pytest.raises(BotTransportError, match="differs from configuration"):
            api.verify_identity(replace(BOT, bot_id=1002))
        events = api.updates(49)
        assert [(event.update_id, event.message) for event in events] == [(49, None)]
        api.pairing_received(CHAT)
    assert calls[-2] == ("getUpdates", {"timeout": 25, "allowed_updates": ["message", "callback_query"], "offset": 49})
    assert calls[-1][0] == "sendMessage" and calls[-1][1]["protect_content"] is True
