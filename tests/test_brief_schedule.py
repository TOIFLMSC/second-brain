import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_access import PASSPHRASE, client_for
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT, CONNECTION, begin, receive, received
from test_retention import approved, rules

from second_brain import brief_schedule, restore
from second_brain.brief_models import BriefRun, BriefSchedule, BriefScheduleAction
from second_brain.brief_schedule import next_due, report_day
from second_brain.brief_windows import PollWindow, reserve_window
from second_brain.db import Owner
from second_brain.operational_sweep import sweep_operational_records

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
    client, headers, engine, _ = capture_context
    default = client.get(SCHEDULE)
    assert default.status_code == 200 and default.headers["cache-control"] == "no-store"
    assert default.json() == {
        "state": "off", "local_time": "09:00", "timezone": "Europe/Moscow", "version": 0,
        "confirmed_link_id": None, "next_due_at": None, "next_report_day": None, "pause_reason": None,
        "last_run": None, "history_available": True,
        "preview_due_at": None,
    }
    preview = client.get(SCHEDULE, params={"preview_time": "10:15"})
    assert preview.status_code == 200 and preview.json()["preview_due_at"] is not None
    assert client.get(SCHEDULE, params={"preview_time": "nonsense"}).status_code == 422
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
    # Configuration receipts written by migration 029 predate expected_due_at.
    with Session(engine) as db:
        persisted = db.scalars(select(BriefScheduleAction)).one()
        legacy = {key: enable[key] for key in ("id", "expected_version", "action", "local_time", "expected_link_id")}
        assert persisted.change_digest == sha256(json.dumps(legacy, separators=(",", ":")).encode()).hexdigest()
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


def test_preview_does_not_authorize_a_different_first_window(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    link = pair(capture_context)
    now = datetime(2026, 12, 13, 5, 59, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(brief_schedule, "datetime", Clock)
    preview = client.get(SCHEDULE, params={"preview_time": "09:00"}).json()["preview_due_at"]
    action = change("enable", 0, "09:00", link["link_id"]) | {"expected_due_at": preview}
    now += timedelta(minutes=2)
    saved = client.post(ACTIONS, json=action, headers=headers)
    assert saved.status_code == 409, saved.text
    assert client.get(SCHEDULE).json()["state"] == "off"
    assert client.get(ACTIONS + "/" + action["id"]).status_code == 404


def open_schedule(context):
    client, headers, engine, _ = context
    link = pair(context)
    assert client.post(ACTIONS, json=change("enable", 0, "09:00", link["link_id"]), headers=headers).status_code == 201
    due = datetime.fromisoformat(client.get(SCHEDULE).json()["next_due_at"])
    factory = sessionmaker(engine)
    with factory() as db:
        workspace = db.scalars(select(Owner.workspace_id)).one()
    return factory, workspace, due


def test_restart_records_missing_windows_and_only_claims_the_observed_crossing(capture_context):
    client = capture_context[0]
    factory, workspace, due = open_schedule(capture_context)
    caught_up_at = due + timedelta(days=2, seconds=3)
    with factory.begin() as db:
        assert reserve_window(db, workspace, BOT, PollWindow(caught_up_at, None)) is None
    with factory() as db:
        rows = list(db.scalars(select(BriefRun).order_by(BriefRun.day)))
        assert len(rows) == 3 and {row.state for row in rows} == {"missed"}
        assert db.get(BriefSchedule, workspace).next_due_at == due + timedelta(days=3)
    assert client.get(SCHEDULE).json()["last_run"]["state"] == "missed"
    next_check = due + timedelta(days=3)
    window = PollWindow(next_check + timedelta(seconds=5), next_check - timedelta(seconds=5))

    def reserve():
        with factory.begin() as db:
            return reserve_window(db, workspace, BOT, window)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(reserve), pool.submit(reserve)
        assert {first.result(), second.result()} == {None, report_day(next_check, "Europe/Moscow")}
    with factory() as db:
        runs = list(db.scalars(select(BriefRun).where(BriefRun.state == "unknown")))
        assert len(runs) == 1 and runs[0].due_at == next_check


def test_edit_after_claim_does_not_schedule_a_second_copy_for_same_report_day(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    factory, workspace, due = open_schedule(capture_context)
    checked = due + timedelta(seconds=5)
    with factory.begin() as db:
        reserve_window(db, workspace, BOT, PollWindow(checked, due - timedelta(seconds=5)))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return checked.astimezone(tz)

    monkeypatch.setattr(brief_schedule, "datetime", Clock)
    result = client.post(ACTIONS, json=change("set_time", 1, "10:00"), headers=headers)
    assert result.status_code == 201, result.text
    amended_due = datetime.fromisoformat(client.get(SCHEDULE).json()["next_due_at"])
    assert amended_due == due + timedelta(days=1, hours=1)


def test_expired_run_diagnostics_keep_the_day_fence(capture_context):
    client = capture_context[0]
    approved(capture_context, rules(operational_seconds=60))
    factory, workspace, due = open_schedule(capture_context)
    checked = due + timedelta(seconds=5)
    with factory.begin() as db:
        assert reserve_window(db, workspace, BOT, PollWindow(checked, None)) is None
    snapshot = client.app.state.settings.revocations.open(workspace).snapshot()
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            sweep_operational_records(db, workspace, snapshot, checked + timedelta(minutes=2))
    finally:
        admin.dispose()
    with factory.begin() as db:
        assert db.scalars(select(BriefRun)).first() is None
        assert db.get(BriefSchedule, workspace).last_run_day == report_day(due, "Europe/Moscow")
        assert reserve_window(db, workspace, BOT, PollWindow(checked, due - timedelta(seconds=5))) is None


@pytest.mark.parametrize("action", ["set_time", "pause"])
def test_change_after_downtime_records_the_elapsed_window(capture_context, monkeypatch, action):
    client, headers, _, _ = capture_context
    _, _, due = open_schedule(capture_context)
    now = due + timedelta(minutes=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(brief_schedule, "datetime", Clock)
    if action == "set_time":
        proposed = client.get(SCHEDULE, params={"preview_time": "10:00"}).json()["preview_due_at"]
        assert datetime.fromisoformat(proposed) == due + timedelta(days=1, hours=1)
    receipt = client.post(ACTIONS, json=change(action, 1, "10:00" if action == "set_time" else None), headers=headers)
    assert receipt.status_code == 201, receipt.text
    view = client.get(SCHEDULE).json()
    assert view["last_run"]["state"] == "missed"
    if action == "set_time":
        assert view["next_due_at"] == proposed
    else:
        assert view["next_due_at"] is None


@pytest.mark.parametrize("had_schedule", [True, False])
def test_restored_schedule_cannot_reopen_todays_outbound_slot(capture_context, monkeypatch, had_schedule):
    client, _, engine, request_body = capture_context
    if had_schedule:
        _, workspace, due = open_schedule(capture_context)
    else:
        with Session(engine) as db:
            workspace = db.scalars(select(Owner.workspace_id)).one()
        due = datetime(2026, 12, 14, 6, tzinfo=UTC)
    now = due + timedelta(minutes=5)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(brief_schedule, "datetime", Clock)
    monkeypatch.setattr(restore, "datetime", Clock)
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            restore.replay(db, client.app.state.settings.revocations.open(workspace), minimum_epoch=0)
    finally:
        admin.dispose()
    signed = client.post("/session", json={"passphrase": PASSPHRASE})
    assert signed.status_code == 201
    headers = {"X-CSRF-Token": signed.json()["csrf_token"]}
    view = client.get(SCHEDULE).json()
    assert view["state"] == ("paused" if had_schedule else "off") and view["confirmed_link_id"] is None
    new_link = pair((client, headers, engine, request_body), update_id=2)
    preview = client.get(SCHEDULE, params={"preview_time": "10:00"}).json()["preview_due_at"]
    action = "resume" if had_schedule else "enable"
    resumed = client.post(ACTIONS, json=change(action, view["version"], "10:00", new_link["link_id"])
                          | {"expected_due_at": preview}, headers=headers)
    assert resumed.status_code == 201, resumed.text
    assert datetime.fromisoformat(client.get(SCHEDULE).json()["next_due_at"]) == due + timedelta(days=1, hours=1)
