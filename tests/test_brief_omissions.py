from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_brief import publish
from test_brief_comparison import all_ratings
from test_inbox import fixture_admin
from test_reader import FEED, apply, event, register
from test_retention import approved, rules

from second_brain import brief_comparison, brief_omissions
from second_brain.brief import day_bounds
from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.capture_models import Cursor
from second_brain.comparison_models import PilotComparison
from second_brain.operational_sweep import sweep_operational_records
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal
from second_brain.telegram.coverage import VerifiedRange


def test_weekly_omissions_use_the_frozen_unshown_events_and_current_access(decision_context, monkeypatch):
    client, headers, engine, _ = decision_context
    day = datetime.now(UTC).date()
    start, end = day_bounds(day, "UTC")
    feed = register(decision_context, FEED)
    assert apply(decision_context, feed, FEED, (event(text="Synthetic ranked event"),)).accepted == 1
    publish(decision_context, feed)

    other = replace(FEED, id=618, username="fixture_omissions")
    omitted_feed = register(decision_context, other)
    updates = tuple(event(other, message=101 + index, position=12 + index, text=f"Synthetic audit event {index}")
                    for index in range(13))
    assert apply(decision_context, omitted_feed, other, updates, VerifiedRange(10, 24)).accepted == 13
    another = replace(FEED, id=619, username="fixture_more_omissions")
    other_omitted_feed = register(decision_context, another)
    updates = tuple(event(another, message=101 + index, position=12 + index, text=f"Another audit event {index}")
                    for index in range(3))
    assert apply(decision_context, other_omitted_feed, another, updates, VerifiedRange(10, 14)).accepted == 3
    with Session(engine) as db, db.begin():
        for (workspace, source, grant), position in ((feed, 12), (omitted_feed, 24), (other_omitted_feed, 14)):
            cursor = db.get(Cursor, (workspace, source))
            cursor.confirmed_through, cursor.has_gap = str(position), False
            db.add(TelegramVerifiedWindow(
                workspace_id=workspace, source_id=source, generation=1, policy_ref=grant,
                covered_from=start, covered_until=end, confirmed_pts=position,
            ))

    class ClosedDay(datetime):
        fixed_now = end + timedelta(seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    for module in (brief_comparison, brief_omissions):
        monkeypatch.setattr(module, "datetime", ClosedDay)
    comparison = f"/brief/comparisons/{day}"
    frozen = client.post(comparison, headers=headers, json={"timezone": "UTC"})
    assert frozen.status_code == 200 and frozen.json()["state"] == "ready", frozen.text
    pair = frozen.json()
    path = f"/brief/comparisons/omissions/{day}"
    with TestClient(client.app, base_url=str(client.base_url)) as stranger:
        assert stranger.get(path).status_code == 401
    waiting = client.get(path)
    assert waiting.status_code == 200, waiting.text
    assert waiting.json()["days"][-1] == {"day": day.isoformat(), "state": "awaiting_review"}
    assert waiting.json()["sample"] == []

    assert client.post(comparison + "/vote", headers=headers, json={
        "action_id": str(uuid4()), "comparison_id": pair["id"], "choice": "tie", "ratings": all_ratings(pair),
    }).status_code == 200
    report = client.get(path)
    assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
    sample = report.json()["sample"]
    assert len(sample) == len({row["event_id"] for row in sample}) == 10
    shown = {card["revision_id"] for card in pair["a"] + pair["b"]}
    assert shown.isdisjoint(row["revision_id"] for row in sample)
    assert all(set(row) == {"day", "event_id", "source_id", "revision_id", "stage"} for row in sample)
    assert {row["source_id"] for row in sample[:2]} == {str(omitted_feed[1]), str(other_omitted_feed[1])}
    assert {row["stage"] for row in sample} == {"no_eligible_proposal"}
    assert report.json() == client.get(path).json()
    assert client.get(f"/evidence/{sample[0]['source_id']}/{sample[0]['revision_id']}").status_code == 200

    workspace = feed[0]
    legacy_day = day - timedelta(days=2)
    legacy_id = uuid4()
    with Session(engine) as db, db.begin():
        saved = db.get(PilotComparison, (workspace, day))
        assert saved is not None and saved.omission_refs
        by_event = {row["event_id"]: row for row in saved.omission_refs}
        previously_shown = by_event[sample[0]["event_id"]]
        old_slot = {key: previously_shown[key] for key in ("event_id", "source_id", "revision_id", "policy_ref")}
        repeated = by_event[sample[1]["event_id"]]
        for days_ago, coverage, refs, slots in (
            (1, True, [repeated], []),
            (2, True, None, [{**old_slot, "arm": arm, "id": str(uuid4())} for arm in ("a", "b")]),
            (3, False, None, []),
            (4, True, [], []),
        ):
            db.add(PilotComparison(
                workspace_id=workspace, day=day - timedelta(days=days_ago), id=legacy_id if slots else uuid4(),
                timezone=saved.timezone,
                created_at=saved.created_at - timedelta(days=days_ago), cutoff=saved.cutoff - timedelta(days=days_ago),
                state="ready" if slots else "quiet" if coverage else "incomplete", coverage_complete=coverage,
                project_first=saved.project_first, corpus_digest=saved.corpus_digest, slots=slots, omission_refs=refs,
            ))
    legacy = client.get(path).json()
    assert legacy["days"][4] == {"day": legacy_day.isoformat(), "state": "awaiting_review"}
    assert legacy["sample"] == []
    assert client.post(f"/brief/comparisons/{legacy_day}/vote", headers=headers, json={
        "action_id": str(uuid4()), "comparison_id": str(legacy_id), "choice": "skipped", "ratings": [],
    }).status_code == 200
    weekly = client.get(path).json()
    assert [row["state"] for row in weekly["days"]] == [
        "missing", "missing", "auditable", "incomplete_coverage", "unavailable", "auditable", "auditable",
    ]
    assert len(weekly["sample"]) == len({row["event_id"] for row in weekly["sample"]}) == 10
    assert sample[0]["event_id"] not in {row["event_id"] for row in weekly["sample"]}
    assert next(row for row in weekly["sample"] if row["event_id"] == sample[1]["event_id"]) == sample[1]

    pending_day = day - timedelta(days=5)
    pending_id = uuid4()
    with Session(engine) as db, db.begin():
        saved = db.get(PilotComparison, (workspace, day))
        db.add(PilotComparison(
            workspace_id=workspace, day=pending_day, id=pending_id, timezone=saved.timezone,
            created_at=saved.created_at - timedelta(days=5), cutoff=saved.cutoff - timedelta(days=5),
            state="ready", coverage_complete=True, project_first=saved.project_first, corpus_digest=saved.corpus_digest,
            slots=saved.slots, omission_refs=[],
        ))
    pending = client.get(path).json()
    assert pending["days"][1]["state"] == "awaiting_review"
    assert pending["sample"] == []
    skipped = client.post(f"/brief/comparisons/{pending_day}/vote", headers=headers, json={
        "action_id": str(uuid4()), "comparison_id": str(pending_id), "choice": "skipped", "ratings": [],
    })
    assert skipped.status_code == 200 and skipped.json()["receipt"]["project_arm"] is None
    assert client.get(path).json()["sample"] == weekly["sample"]

    assert client.post(f"/sources/{omitted_feed[1]}/revoke", headers=headers).status_code == 200
    remaining = client.get(path).json()["sample"]
    assert {row["source_id"] for row in remaining} == {str(other_omitted_feed[1])}
    assert client.post(f"/sources/{other_omitted_feed[1]}/revoke", headers=headers).status_code == 200
    assert client.get(path).json()["sample"] == []

    approved(decision_context, rules(operational_seconds=60))
    ClosedDay.fixed_now += timedelta(hours=2)
    admin = fixture_admin(decision_context)
    try:
        with Session(admin) as db, db.begin():
            _, snapshot = checked_journal(db, client.app.state.settings.revocations, workspace)
            sweep_operational_records(db, workspace, snapshot, ClosedDay.fixed_now)
        with Session(engine) as db:
            retained = db.get(PilotComparison, (workspace, day))
            assert retained is not None and retained.slots == [] and retained.omission_refs is None
    finally:
        admin.dispose()
    assert client.get(path).json()["days"][-1]["state"] == "unavailable"
    assert client.get(f"/brief/comparisons/omissions/{day + timedelta(days=2)}").status_code == 422


def test_source_priority_is_based_on_the_first_currently_available_event(monkeypatch):
    now = datetime.now(UTC)
    day = now.date()
    first_source, second_source, workspace, policy = (uuid4() for _ in range(4))
    denied = UUID(int=1)
    candidates = {}
    for index in range(1, 14):
        identifier = UUID(int=index)
        candidates[identifier] = [(day, brief_comparison.OmissionReference(
            event_id=identifier, revision_id=identifier, policy_ref=policy, topic_id=None,
            source_id=second_source if index in (1, 13) else first_source, stage="no_eligible_proposal",
        ))]
    monkeypatch.setattr(brief_omissions, "digest", lambda value: value[-1])
    monkeypatch.setattr(brief_omissions, "evidence_available",
                        lambda _db, _snapshot, refs, _operation, **_kwargs: refs[0].revision_id != denied)
    sample = brief_omissions.sample_omissions(None, workspace, JournalSnapshot(0, ()), day, now, candidates)
    assert len(sample) == 10
    assert [row.source_id for row in sample[:2]] == [first_source, second_source]
    assert sample[1].event_id == UUID(int=13)
