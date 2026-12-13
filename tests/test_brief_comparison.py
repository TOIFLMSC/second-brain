from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session
from test_brief import publish
from test_brief_schedule import open_schedule
from test_decisions import refusal
from test_reader import FEED, apply, event, register
from test_retention import approved, rules

from second_brain import brief_comparison, brief_schedule
from second_brain.brief import day_bounds
from second_brain.brief_models import BriefRun, BriefSchedule, TelegramVerifiedWindow
from second_brain.brief_schedule import report_day
from second_brain.brief_windows import PollWindow, reserve_window
from second_brain.capture_models import Cursor
from second_brain.comparison_models import PilotComparison, PilotImportance
from second_brain.decision_models import Proposal


@pytest.fixture
def comparison_case(decision_context, monkeypatch):
    client, headers, engine, _ = decision_context
    day = datetime.now(UTC).date()
    start, end = day_bounds(day, "UTC")
    other = replace(FEED, id=618, username="fixture_comparison")
    settings = [(FEED, "First neutral synthetic event"), (other, "Second neutral synthetic event")]
    sources = []
    for peer, message in settings:
        source = register(decision_context, peer)
        assert apply(decision_context, source, peer, (event(peer, text=message),)).accepted == 1
        publish(decision_context, source, title=f"Project proposal for {message}")
        sources.append(source)
    with Session(engine) as db, db.begin():
        for workspace, source_id, policy_ref in sources:
            cursor = db.get(Cursor, (workspace, source_id))
            cursor.confirmed_through = "12"
            cursor.has_gap = False
            db.add(TelegramVerifiedWindow(
                workspace_id=workspace, source_id=source_id, generation=1, policy_ref=policy_ref,
                covered_from=start, covered_until=end, confirmed_pts=12,
            ))

    class ClosedDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return (end + timedelta(seconds=1)).astimezone(tz)

    monkeypatch.setattr(brief_comparison, "datetime", ClosedDay)
    endpoint = f"/brief/comparisons/{day.isoformat()}"
    result = client.post(endpoint, headers=headers, json={"timezone": "UTC", "source_ids": [str(source[1]) for source in sources]})
    assert result.status_code == 200, result.text
    return client, headers, engine, endpoint, result.json(), sources


def all_ratings(pair):
    return [{"id": card["id"], "novelty": "yes", "correctness": "yes", "relevance": "yes", "actionable": "no"}
            for card in pair["a"] + pair["b"]]


def test_frozen_blind_pair_reveals_only_after_both_ratings(comparison_case):
    client, headers, engine, endpoint, pair, sources = comparison_case
    assert pair["state"] == "ready", pair
    assert pair["receipt"] is None and len(pair["a"]) == len(pair["b"]) == 2
    arms = [pair["a"], pair["b"]]
    for arm in arms:
        assert len({card["revision_id"] for card in arm}) == 2
        assert all(set(card) == {"id", "title", "summary", "source_id", "revision_id"} for card in arm)
    assert {card["revision_id"]: card["title"] for card in pair["a"]} == {
        card["revision_id"]: card["title"] for card in pair["b"]
    }
    assert all(not card["summary"].startswith(card["title"]) for arm in arms for card in arm)
    assert client.get(endpoint).json() == pair
    assert client.post(endpoint, headers=headers, json={"timezone": "Europe/Moscow"}).json() == pair
    with Session(engine) as db:
        saved = db.query(PilotComparison).one()
        assert all(set(slot) == {"id", "arm", "event_id", "source_id", "revision_id", "policy_ref", "idea_id", "version"}
                   for slot in saved.slots)
        assert saved.workspace_id == sources[0][0]
    command = {"action_id": str(uuid4()), "comparison_id": pair["id"], "choice": "tie", "ratings": all_ratings(pair)}
    bad = client.post(endpoint + "/vote", headers=headers, json={**command, "ratings": command["ratings"][:2]})
    assert bad.status_code == 422 and client.get(endpoint).json()["receipt"] is None
    accepted = client.post(endpoint + "/vote", headers=headers, json=command)
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["receipt"]["project_arm"] in ("a", "b")
    assert all(card["summary"] == "Check the format on synthetic schedules." for card in result[result["receipt"]["project_arm"]])
    report = client.get(f"/brief/comparisons/report/{pair['day']}")
    assert report.status_code == 200 and report.json()["tied_days"] == 1
    assert report.json()["project"] == {"shown": 2, "rated": 2, "useful": 2}
    assert client.post(endpoint + "/vote", headers=headers, json=command).json() == result
    assert client.post(endpoint + "/vote", headers=headers, json={**command, "choice": "a"}).status_code == 409


def test_skip_preserves_blindness_and_revocation_hides_old_cards(comparison_case):
    client, headers, _, endpoint, pair, sources = comparison_case
    command = {"action_id": str(uuid4()), "comparison_id": pair["id"], "choice": "skipped", "ratings": all_ratings(pair)[:1]}
    receipt = client.post(endpoint + "/vote", headers=headers, json=command)
    assert receipt.status_code == 200
    assert receipt.json()["receipt"]["project_arm"] is None
    report = client.get(f"/brief/comparisons/report/{pair['day']}").json()
    assert report["skipped_days"] == 1
    assert report["project"]["rated"] == report["control"]["rated"] == 0
    assert client.post(f"/sources/{sources[0][1]}/revoke", headers=headers).status_code == 200
    masked = client.get(endpoint).json()
    assert masked["state"] == "incomplete" and masked["a"] == masked["b"] == []
    assert masked["receipt"]["id"] == command["action_id"]
    assert masked["receipt"]["project_arm"] is None
    assert client.post(endpoint + "/vote", headers=headers, json=command).json() == masked


def test_unknown_source_and_open_day_are_rejected(decision_context):
    client, headers, _, _ = decision_context
    today = datetime.now(UTC).date()
    assert client.post(f"/brief/comparisons/{today}", headers=headers, json={"timezone": "UTC"}).status_code == 409
    previous = today - timedelta(days=1)
    assert client.post(f"/brief/comparisons/{previous}", headers=headers, json={
        "timezone": "UTC", "source_ids": [str(uuid4())],
    }).status_code == 404


def test_importance_binds_to_exact_pending_window(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    _, _, due = open_schedule(capture_context)
    day = report_day(due, "Europe/Moscow")
    endpoint = f"/brief/comparisons/{day.isoformat()}/window"
    before = client.get(endpoint).json()
    assert before["state"] == "pending" and before["important"] is None
    payload = {"due_at": before["due_at"], "version": before["version"], "important": False}
    assert client.post(endpoint, headers=headers, json={**payload, "version": before["version"] + 1}).status_code == 409
    marked = client.post(endpoint, headers=headers, json=payload)
    assert marked.status_code == 200 and marked.json()["important"] is False
    assert client.post(endpoint, headers=headers, json=payload).json() == marked.json()

    class Elapsed(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz)

    monkeypatch.setattr(brief_comparison, "datetime", Elapsed)
    assert client.post(endpoint, headers=headers, json={**payload, "important": True}).status_code == 409
    assert client.get(endpoint).json()["important"] is False


def test_upcoming_open_day_importance_counts_a_confirmed_missed_window(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    evening = datetime.now(UTC).replace(hour=18, minute=0, second=0, microsecond=0)

    class PilotClock(datetime):
        fixed_now = evening

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    for module in (brief_schedule, brief_comparison):
        monkeypatch.setattr(module, "datetime", PilotClock)
    factory, workspace, due = open_schedule(capture_context)
    schedule = client.get("/brief/schedule").json()
    day = schedule["next_report_day"]
    assert day == evening.date().isoformat()
    endpoint = f"/brief/comparisons/{day}"
    assert client.post(endpoint, headers=headers, json={}).status_code == 409
    mark = {"due_at": schedule["next_due_at"], "version": schedule["version"], "important": True}
    stored = client.post(endpoint + "/window", headers=headers, json=mark)
    assert stored.status_code == 200 and stored.json()["important"] is True

    PilotClock.fixed_now = due + timedelta(minutes=3)
    with factory.begin() as db:
        assert reserve_window(db, workspace, client.app.state.settings.personal_bot, PollWindow(PilotClock.fixed_now, None)) is None
    missed = client.get(endpoint + "/window").json()
    assert missed["state"] == "missed" and missed["marked_at"] == stored.json()["marked_at"]
    assert client.post(endpoint + "/window", headers=headers, json={**mark, "important": False}).status_code == 409

    recovered_at = PilotClock.fixed_now
    PilotClock.fixed_now = due + timedelta(days=19)
    review_day = date.fromisoformat(day)
    first_pair = client.post(f"/brief/comparisons/{review_day + timedelta(days=6)}", headers=headers, json={})
    assert first_pair.status_code == 200
    report_path = f"/brief/comparisons/report/{review_day + timedelta(days=18)}"
    initial = client.get(report_path).json()
    assert initial["calendar_days"] == 19
    assert initial["delivery"]["important_unknown_delay"] == 1

    observation = client.post(endpoint + "/observations", headers=headers, json={"expected_version": 0, "facts": {
        "known_delay": "pc_offline",
        "observed_pc_offline": [evening.isoformat(), (due + timedelta(minutes=2)).isoformat()],
        "queue_recovered_at": recovered_at.isoformat(),
    }})
    assert observation.status_code == 200, observation.text
    result = client.get(report_path)
    assert result.status_code == 200, result.text
    assert result.json()["calendar_days"] == 19
    delivery = result.json()["delivery"]
    assert delivery["important"] == delivery["important_late"] == delivery["important_confirmed_pc_delay"] == 1


def test_default_report_starts_with_a_retained_observation_before_any_comparison(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    observed_at = datetime.now(UTC)
    end = observed_at.date() - timedelta(days=1)
    incident_day = end - timedelta(days=20)
    approved(capture_context, rules(operational_seconds=3600))
    observation = client.post(f"/brief/comparisons/{incident_day}/observations", headers=headers, json={
        "expected_version": 0, "facts": {"access_violation": True},
    })
    assert observation.status_code == 200, observation.text
    first_pair = client.post(f"/brief/comparisons/{end - timedelta(days=3)}", headers=headers, json={})
    assert first_pair.status_code == 200
    path = f"/brief/comparisons/report/{end}"
    report = client.get(path).json()
    assert report["calendar_days"] == 21 and report["recommendation"] == "stop"
    explicit = client.get(path, params={"start": end - timedelta(days=13)}).json()
    assert explicit["calendar_days"] == 14 and explicit["recommendation"] == "extend"

    before_horizon = end - timedelta(days=100)
    assert client.post(f"/brief/comparisons/{before_horizon}/observations", headers=headers, json={
        "expected_version": 0, "facts": {"cost": "0", "cost_unit": "USD"},
    }).status_code == 200
    assert client.get(path).json()["calendar_days"] == 90
    assert client.get(path, params={"start": before_horizon}).status_code == 422

    class AfterExpiry(datetime):
        @classmethod
        def now(cls, tz=None):
            return (observed_at + timedelta(hours=2)).astimezone(tz)

    monkeypatch.setattr(brief_comparison, "datetime", AfterExpiry)
    expired = client.get(path).json()
    assert expired["calendar_days"] == 14 and expired["recommendation"] == "extend"


def test_default_report_requires_an_exact_retained_window_mark(capture_context):
    client, _, _, _ = capture_context
    now = datetime.now(UTC)
    end = now.date() - timedelta(days=1)
    approved(capture_context, rules(operational_seconds=30 * 24 * 3600))
    factory, workspace, due = open_schedule(capture_context)
    with factory.begin() as db:
        schedule = db.get(BriefSchedule, workspace)
        assert schedule is not None
        for days_ago, mark_offset, mark_version in (
            (18, None, None), (21, timedelta(hours=-1), 2), (23, timedelta(0), 1), (45, timedelta(0), 2),
        ):
            elapsed_due = due - timedelta(days=days_ago)
            day = report_day(elapsed_due, schedule.timezone)
            db.add(BriefRun(
                workspace_id=workspace, day=day, schedule_version=2, link_id=schedule.link_id,
                due_at=elapsed_due, recorded_at=now, state="missed",
            ))
            if mark_offset is not None:
                marked_due = elapsed_due + mark_offset
                db.add(PilotImportance(
                    workspace_id=workspace, day=day, due_at=marked_due, schedule_version=mark_version,
                    recorded_at=marked_due - timedelta(minutes=5), important=True,
                ))
    result = client.get(f"/brief/comparisons/report/{end}")
    assert result.status_code == 200, result.text
    report = result.json()
    assert report["calendar_days"] == 14 and report["delivery"]["windows"] == 0

    elapsed_due = due - timedelta(days=18)
    day = report_day(elapsed_due, "Europe/Moscow")
    with factory.begin() as db:
        db.add(PilotImportance(
            workspace_id=workspace, day=day, due_at=elapsed_due, schedule_version=2,
            recorded_at=elapsed_due - timedelta(minutes=5), important=False,
        ))
    report = client.get(f"/brief/comparisons/report/{end}").json()
    assert report["calendar_days"] == (end - day).days + 1
    assert report["delivery"]["windows"] == report["delivery"]["importance_answers"] == 1
    assert report["delivery"]["important"] == 0


def test_report_keeps_period_and_deduplicates_frozen_holdout(decision_context):
    client, headers, _, _ = decision_context
    end = datetime.now(UTC).date() - timedelta(days=1)
    start = end - timedelta(days=18)
    facts = {"holdout": [{"id": str(uuid4()), "found_in_top_five": True, "frozen_settings": "a" * 64}]}
    for day in (start + timedelta(days=1), end - timedelta(days=1)):
        endpoint = f"/brief/comparisons/{day}/observations"
        payload = {"expected_version": 0, "facts": facts}
        result = client.post(endpoint, headers=headers, json=payload)
        assert result.status_code == 200 and result.json()["version"] == 1
        assert client.post(endpoint, headers=headers, json=payload).json() == result.json()
    report = client.get(f"/brief/comparisons/report/{end}", params={"start": start}).json()
    assert (report["calendar_days"], report["missing_days"]) == (19, 17)
    assert (report["holdout_cases"], report["holdout_hits"]) == (1, 1)
    assert client.get(f"/brief/comparisons/report/{end + timedelta(days=4)}").status_code == 422


def test_observation_cannot_count_an_unrelated_follow_up(comparison_case):
    client, headers, _, endpoint, pair, _ = comparison_case
    result = client.post(endpoint + "/observations", headers=headers, json={"expected_version": 0, "facts": {
        "follow_ups": [{"decision_id": str(uuid4()), "ballot_id": str(uuid4()), "card_id": pair["a"][0]["id"], "useful": True}],
    }})
    assert result.status_code == 404


def test_report_rechecks_a_confirmed_effect_after_source_revocation(comparison_case):
    client, headers, engine, endpoint, pair, _ = comparison_case
    command = {"action_id": str(uuid4()), "comparison_id": pair["id"], "choice": "a", "ratings": all_ratings(pair)}
    assert client.post(endpoint + "/vote", headers=headers, json=command).status_code == 200
    with Session(engine) as db:
        comparison = db.query(PilotComparison).one()
        slot = next(brief_comparison.Slot.model_validate(item) for item in comparison.slots if item["idea_id"] is not None)
        proposal = db.get(Proposal, (comparison.workspace_id, slot.idea_id, slot.version))
        refusal_data = refusal({"proposal_id": str(proposal.id), "version": proposal.version})
    decision = client.post("/decisions", headers=headers, json=refusal_data)
    assert decision.status_code == 201, decision.text
    follow_up = {"decision_id": decision.json()["id"], "ballot_id": command["action_id"], "card_id": str(slot.id), "useful": True}
    payload = {"expected_version": 0, "facts": {"follow_ups": [follow_up]}}
    stored = client.post(endpoint + "/observations", headers=headers, json=payload)
    assert stored.status_code == 200, stored.text
    report_path = f"/brief/comparisons/report/{pair['day']}"
    assert client.get(report_path).json()["confirmed_useful_decisions"] == 1
    assert client.post(f"/sources/{slot.source_id}/revoke", headers=headers).status_code == 200
    assert client.get(report_path).json()["confirmed_useful_decisions"] == 0
    assert client.post(endpoint + "/observations", headers=headers, json=payload).status_code == 404
    assert client.post(endpoint + "/observations", headers=headers, json={
        "expected_version": 1, "facts": {"follow_ups": [{**follow_up, "useful": False}]},
    }).status_code == 404
