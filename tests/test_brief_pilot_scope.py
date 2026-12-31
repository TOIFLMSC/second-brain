from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_brief_delivery import activate, run_state, send_at_due
from test_reader import FEED, register

from second_brain import brief_comparison
from second_brain.brief import day_bounds
from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.brief_schedule import TIMEZONE, report_day
from second_brain.capture_models import Cursor
from second_brain.comparison_models import PilotComparison


def scope_body(day, sources):
    return {"start": str(day), "end": str(day + timedelta(days=13)), "source_ids": [str(source[1]) for source in sources]}


@pytest.mark.parametrize("comparison_mode", [True, False])
def test_measured_window_does_not_send_an_ordinary_brief(capture_context, comparison_mode):
    client, headers, engine, _ = capture_context
    feed = register(capture_context, FEED)
    schedule = activate(capture_context)
    day = report_day(schedule[3], TIMEZONE)
    body = scope_body(day, [feed])
    assert client.post("/brief/comparisons/scope", headers=headers, json=body).status_code == 201
    sent = []

    def send(chat, message, before_body):
        before_body()
        sent.append(message)
        return 81

    send_at_due(schedule, send, local_comparison=comparison_mode)
    with Session(engine) as db:
        pair = db.scalars(select(PilotComparison)).one_or_none()
        if comparison_mode:
            assert pair is not None and pair.scope_start_day == day and pair.state == "incomplete"
            assert len(sent) == 1 and "День сравнения" in sent[0]
            assert run_state(schedule) == ("sent", 81, False)
        else:
            assert pair is None and sent == []
            assert run_state(schedule)[:2] == ("unavailable", None)


def test_manual_preparation_keeps_every_recorded_source_in_the_coverage_check(capture_context, monkeypatch):
    client, headers, engine, _ = capture_context
    feed = register(capture_context, FEED)
    alternate = register(capture_context, replace(FEED, id=618, username="fixture_pilot_other"))
    schedule = activate(capture_context)
    day = report_day(schedule[3], TIMEZONE)
    begin, end = day_bounds(day, TIMEZONE)
    body = scope_body(day, [feed, alternate])
    path = "/brief/comparisons/scope"
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, headers=headers, json={**body, "source_ids": [str(uuid4())]}).status_code == 422
    assert client.post(path, headers=headers, json={**body, "source_ids": [str(feed[1])] * 2}).status_code == 422
    assert client.post(path, headers=headers, json=body).status_code == 201
    assert client.post(path, headers=headers, json=body).status_code == 200
    assert client.post(path, headers=headers, json=scope_body(day, [feed])).status_code == 409

    class ClosedDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return (end + timedelta(minutes=1)).astimezone(tz or UTC)

    monkeypatch.setattr(brief_comparison, "datetime", ClosedDay)
    with Session(engine) as db, db.begin():
        cursor = db.get(Cursor, feed[:2])
        db.add(TelegramVerifiedWindow(workspace_id=feed[0], source_id=feed[1], policy_ref=feed[2], generation=1,
                                     covered_from=begin, covered_until=end, confirmed_pts=int(cursor.confirmed_through)))
    endpoint = f"/brief/comparisons/{day}"
    assert client.post(endpoint, headers=headers, json={"source_ids": [str(feed[1])]}).status_code == 422
    assert client.post(endpoint, headers=headers, json={"timezone": "UTC"}).status_code == 422
    prepared = client.post(endpoint, headers=headers, json={})
    assert prepared.status_code == 200 and prepared.json()["state"] == "incomplete", prepared.text
    with Session(engine) as db:
        pair = db.get(PilotComparison, (feed[0], day))
        assert pair.scope_start_day == day and not pair.coverage_complete


@pytest.mark.parametrize("revoke_source", [False, True])
def test_scheduled_release_rejects_legacy_pair_or_revoked_measured_source(capture_context, revoke_source):
    client, headers, engine, _ = capture_context
    feed = register(capture_context, FEED)
    schedule = activate(capture_context)
    due = schedule[3]
    day = report_day(due, TIMEZONE)
    assert client.post("/brief/comparisons/scope", headers=headers, json=scope_body(day, [feed])).status_code == 201
    with Session(engine) as db, db.begin():
        db.add(PilotComparison(workspace_id=feed[0], day=day, id=uuid4(), timezone=TIMEZONE,
                               created_at=due, cutoff=due - timedelta(hours=5), state="quiet", coverage_complete=True,
                               project_first=False, corpus_digest="0" * 64, slots=[], omission_refs=[],
                               scope_start_day=day if revoke_source else None))
    if revoke_source:
        assert client.post(f"/sources/{feed[1]}/revoke", headers=headers).status_code == 200

    def forbidden(*_):
        pytest.fail("A comparison created outside the measured scope must not be sent")

    send_at_due(schedule, forbidden, local_comparison=True)
    assert run_state(schedule)[:2] == ("unavailable", None)
    if not revoke_source:
        assert client.get(f"/brief/comparisons/{day}").status_code == 404


def test_existing_observation_blocks_a_new_measured_period(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    feed = register(capture_context, FEED)
    schedule = activate(capture_context)
    day = report_day(schedule[3], TIMEZONE)

    class ObservationDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return (schedule[3] - timedelta(hours=12)).astimezone(tz or UTC)

    monkeypatch.setattr(brief_comparison, "datetime", ObservationDay)
    response = client.post(f"/brief/comparisons/{day}/observations", headers=headers,
                           json={"expected_version": 0, "facts": {"cost": "1", "cost_unit": "USD"}})
    assert response.status_code == 200, response.text
    assert client.post("/brief/comparisons/scope", headers=headers, json=scope_body(day, [feed])).status_code == 409
