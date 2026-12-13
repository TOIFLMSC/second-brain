from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_access import PASSPHRASE, client_for
from test_personal_bot import BOT, CHAT, CONNECTION, begin, receive, received

from second_brain.brief_schedule import next_due
from second_brain.db import Owner

SCHEDULE = "/brief/schedule"
ACTIONS = SCHEDULE + "/actions"


def pair(context, update_id=1):
    client, headers, engine, _ = context
    client.app.state.settings = replace(client.app.state.settings, personal_bot=BOT)
    with Session(engine) as db:
        workspace = db.scalars(select(Owner.workspace_id)).one()
    challenge, link = begin(client, headers)
    assert receive(engine, workspace, received(challenge, update_id=update_id)) == CHAT
    assert client.post(CONNECTION + "/confirm", json=link, headers=headers).status_code == 200
    return link


def change(action, version, clock=None, link_id=None):
    return {"id": str(uuid4()), "action": action, "expected_version": version, "local_time": clock,
            "expected_link_id": link_id}


def test_schedule_defaults_to_off_and_requires_explicit_paired_enable(capture_context):
    client, headers, _, _ = capture_context
    default = client.get(SCHEDULE)
    assert default.status_code == 200 and default.headers["cache-control"] == "no-store"
    assert default.json() == {
        "state": "off", "local_time": "09:00", "timezone": "Europe/Moscow", "version": 0,
        "confirmed_link_id": None, "next_due_at": None, "pause_reason": None,
    }
    enable = change("enable", 0, "09:20", str(uuid4()))
    assert client.post(ACTIONS, json=enable).status_code == 403
    assert client.post(ACTIONS, json=enable, headers=headers).status_code == 409
    assert client.get(ACTIONS + "/" + enable["id"]).status_code == 404
    link = pair(capture_context)
    enable["expected_link_id"] = link["link_id"]
    assert client.get(SCHEDULE).json()["state"] == "off"
    assert client.get(SCHEDULE).json()["confirmed_link_id"] == link["link_id"]
    assert client.post(ACTIONS, json=enable | {"local_time": "24:80"}, headers=headers).status_code == 422
    first = client.post(ACTIONS, json=enable, headers=headers)
    assert first.status_code == 201 and first.json()["version"] == 1
    active = client.get(SCHEDULE).json()
    assert active["state"] == "active" and active["local_time"] == "09:20"
    assert datetime.fromisoformat(active["next_due_at"]) > datetime.fromisoformat(first.json()["saved_at"])
    repeat = client.post(ACTIONS, json=enable, headers=headers)
    assert repeat.status_code == 200 and repeat.json() == first.json()
    assert client.get(ACTIONS + "/" + enable["id"]).json() == first.json()
    assert client.get(SCHEDULE).json() == active
    assert client.post(ACTIONS, json=enable | {"local_time": "09:30"}, headers=headers).status_code == 409


def test_pairing_rotation_keeps_time_and_requires_resume(capture_context):
    client, headers, _, _ = capture_context
    link = pair(capture_context)
    enable = change("enable", 0, "08:10", link["link_id"])
    assert client.post(ACTIONS, json=enable, headers=headers).status_code == 201
    assert client.request("DELETE", CONNECTION, json=link | {"action": "unlink"}, headers=headers).status_code == 204
    paused = client.get(SCHEDULE).json()
    assert paused["state"] == "paused" and paused["pause_reason"] == "link_changed"
    assert paused["local_time"] == "08:10" and paused["next_due_at"] is None
    replacement = pair(capture_context, update_id=2)
    assert client.get(SCHEDULE).json()["state"] == "paused"
    assert client.post(ACTIONS, json=change("set_time", 1, "07:35"), headers=headers).status_code == 409
    assert client.post(ACTIONS, json=change("resume", 1, "08:10", replacement["link_id"]), headers=headers).status_code == 201
    assert client.get(SCHEDULE).json()["state"] == "active"
    assert client.post(ACTIONS, json=change("pause", 2), headers=headers).status_code == 201
    assert client.post(ACTIONS, json=change("set_time", 3, "07:35"), headers=headers).status_code == 201
    final = client.get(SCHEDULE).json()
    assert final["state"] == "paused" and final["local_time"] == "07:35" and final["next_due_at"] is None


def test_concurrent_schedule_writes_require_current_version(capture_context, database_url):
    client, headers, _, _ = capture_context
    link = pair(capture_context)
    assert client.post(ACTIONS, json=change("enable", 0, "09:00", link["link_id"]), headers=headers).status_code == 201
    edits = (change("set_time", 1, "09:30"), change("set_time", 1, "08:30"))
    with client_for(database_url, setup_key=None) as second:
        second.app.state.settings = replace(second.app.state.settings, personal_bot=BOT)
        assert second.get(SCHEDULE).status_code == 401
        signed = second.post("/session", json={"passphrase": PASSPHRASE})
        assert signed.status_code == 201
        second_headers = {"X-CSRF-Token": signed.json()["csrf_token"]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = (
                pool.submit(client.post, ACTIONS, json=edits[0], headers=headers),
                pool.submit(second.post, ACTIONS, json=edits[1], headers=second_headers),
            )
            replies = [call.result() for call in calls]
    assert sorted(reply.status_code for reply in replies) == [201, 409]
    active = client.get(SCHEDULE).json()
    assert active["version"] == 2
    assert active["local_time"] == next(body["local_time"] for body, reply in zip(edits, replies, strict=True)
                                        if reply.status_code == 201)


def test_stale_preview_cannot_confirm_a_replacement_chat(capture_context):
    client, headers, _, _ = capture_context

    def unlink(link):
        assert client.request("DELETE", CONNECTION, json=link | {"action": "unlink"}, headers=headers).status_code == 204

    def reject_stale(action):
        assert client.post(ACTIONS, json=action, headers=headers).status_code == 409
        assert client.get(ACTIONS + "/" + action["id"]).status_code == 404

    first = pair(capture_context)
    old_enable = change("enable", 0, "08:10", first["link_id"])
    unlink(first)
    second = pair(capture_context, update_id=2)
    reject_stale(old_enable)
    enable = change("enable", 0, "08:10", second["link_id"])
    committed = client.post(ACTIONS, json=enable, headers=headers)
    assert committed.status_code == 201
    assert client.post(ACTIONS, json=change("pause", 1), headers=headers).status_code == 201
    old_resume = change("resume", 2, "08:10", second["link_id"])
    unlink(second)
    third = pair(capture_context, update_id=3)
    reject_stale(old_resume)
    retry = client.post(ACTIONS, json=enable, headers=headers)
    assert retry.status_code == 200 and retry.json() == committed.json()
    state = client.get(SCHEDULE).json()
    assert state["confirmed_link_id"] == third["link_id"] and state["state"] == "paused"


def test_next_due_uses_local_day_and_strictly_future_time():
    now = datetime(2026, 12, 14, 7, tzinfo=UTC)
    assert next_due(now, "10:00", "Europe/Moscow") == datetime(2026, 12, 15, 7, tzinfo=UTC)
    assert next_due(now, "10:30", "Europe/Moscow") == datetime(2026, 12, 14, 7, 30, tzinfo=UTC)
