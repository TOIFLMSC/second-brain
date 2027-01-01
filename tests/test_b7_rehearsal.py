from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker
from test_brief import publish
from test_brief_comparison import all_ratings
from test_brief_schedule import ACTIONS, SCHEDULE, change, pair
from test_decisions import new_project, refusal
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT
from test_reader import FEED, apply, event, register
from test_retention import approved, rules

from second_brain import (
    brief_comparison,
    brief_omissions,
    brief_schedule,
    captures,
    decisions,
    proposal_store,
    revoke,
    sources,
)
from second_brain.brief import day_bounds
from second_brain.brief_delivery import dispatch_brief
from second_brain.brief_windows import PollWindow
from second_brain.capture_models import Grant
from second_brain.telegram import reader
from second_brain.telegram.coverage import VerifiedRange, VerifiedSnapshot
from second_brain.telegram.reader import ReadBatch, read_batch

DAY = timedelta(days=1)
ZONE = "Europe/Moscow"
COMPARE = "/brief/comparisons"


def response_json(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()


def test_scheduled_b7_from_verified_reads_to_fourteen_day_report(decision_context, monkeypatch):
    client, headers, engine, _ = decision_context
    project = new_project(decision_context)
    link = pair(decision_context)
    start_day = datetime.now(ZoneInfo(ZONE)).date() + DAY
    start, _ = day_bounds(start_day, ZONE)
    last_day = start_day + 13 * DAY
    peers = (FEED, replace(FEED, id=617, username="fixture_b7_west"), replace(FEED, id=618, username="fixture_b7_east"))
    feeds = [register(decision_context, peer) for peer in peers]
    outside_peer = replace(FEED, id=619, username="fixture_outside_measured_scope")
    outside = register(decision_context, outside_peer)
    workspace = feeds[0][0]
    journal = client.app.state.settings.revocations
    factory = sessionmaker(engine)
    admin = fixture_admin(decision_context)
    try:
        with admin.begin() as connection:
            connection.execute(update(Grant).where(Grant.id.in_([feed[2] for feed in feeds])).values(expires_at=start + 30 * DAY))
            # The out-of-scope control is read at noon on the first simulated day.
            # A grant lasting 24 hours from collection can expire before that read.
            connection.execute(update(Grant).where(Grant.id == outside[2]).values(expires_at=start + DAY))
    finally:
        admin.dispose()
    period_seconds = int((30 * DAY).total_seconds())
    approved(decision_context, rules(telegram_text_seconds=period_seconds, derived_seconds=period_seconds,
                                     operational_seconds=period_seconds))
    roster = {"start": str(start_day), "end": str(last_day), "source_ids": [str(feed[1]) for feed in feeds]}
    response_json(client.post(f"{COMPARE}/scope", headers=headers, json=roster), 201)

    class Clock(datetime):
        instant = start

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    for module in (reader, captures, sources, proposal_store, revoke, decisions, brief_schedule, brief_comparison, brief_omissions):
        monkeypatch.setattr(module, "datetime", Clock)

    positions = [10] * len(feeds)

    def verified_read(feed_index, texts=()):
        peer = peers[feed_index]
        _, source_id, _ = feeds[feed_index]
        after = positions[feed_index]
        through = after + len(texts)
        updates = tuple(event(peer, message=position + 100, position=position, occurred_at=Clock.instant, text=text)
                        for position, text in enumerate(texts, after + 1))
        snapshot = VerifiedSnapshot(Clock.instant, Clock.instant, through)
        window = VerifiedRange(after, through) if updates else None
        with Session(engine) as db, db.begin():
            result = read_batch(db, workspace, source_id, journal, ReadBatch(
                peer, 1, updates, window, track_transport=True, requested_after=after, snapshot=snapshot,
            ))
            assert result.accepted == len(updates) and result.stopped is None
        positions[feed_index] = through

    for feed_index in range(len(feeds)):
        verified_read(feed_index)
    Clock.instant = start + timedelta(hours=10)
    response_json(client.post(ACTIONS, headers=headers, json=change("enable", 0, "09:00", link["link_id"])), 201)

    sent = []

    def send(chat, message, before_body):
        before_body()
        assert chat == CHAT
        sent.append(message)
        return 800 + len(sent)

    follow_ups = []
    holdout_cases = []
    seen_editions: set[str] = set()
    frozen_search = sha256(b"Synthetic case-insensitive decision-reason lookup").hexdigest()

    for index in range(14):
        day = start_day + index * DAY
        _, midnight = day_bounds(day, ZONE)
        endpoint = f"{COMPARE}/{day}"
        due = midnight + timedelta(hours=9)
        Clock.instant = midnight - timedelta(hours=12)
        schedule = response_json(client.get(SCHEDULE))
        assert schedule["next_report_day"] == str(day)
        mark = response_json(client.post(endpoint + "/window", headers=headers, json={
            "due_at": schedule["next_due_at"], "version": schedule["version"], "important": index == 10,
        }))
        assert datetime.fromisoformat(mark["due_at"]) == due

        if index < 10:
            titles = [f"Synthetic ranking evidence {index}.{card}" for card in range(2)]
            verified_read(0, titles)
            proposals = [publish(decision_context, feeds[0], project=project, title=title,
                                 source_order=positions[0] - 1 + card) for card, title in enumerate(titles)]
            Clock.instant += timedelta(minutes=1)
            for feed_index in (1, 2):
                verified_read(feed_index, tuple(f"Synthetic unranked evidence {index}.{feed_index}.{item}" for item in range(3)))
            if index == 0:
                Clock.instant += timedelta(minutes=1)
                unrelated = event(outside_peer, occurred_at=Clock.instant, text="Fictional finding outside the measured pilot.")
                assert apply(decision_context, outside, outside_peer, (unrelated,)).accepted == 1
        Clock.instant = midnight
        for feed_index in range(len(feeds)):
            verified_read(feed_index)

        if index == 10:
            Clock.instant = due + timedelta(minutes=5)
            poll = PollWindow(Clock.instant, None)
        else:
            Clock.instant = due + timedelta(seconds=2)
            poll = PollWindow(Clock.instant, due - timedelta(seconds=2))
        dispatch_brief(factory, journal, workspace, BOT, poll, send, require_worker=lambda: None,
                       clock=lambda: Clock.instant, local_comparison=True)
        window = response_json(client.get(endpoint + "/window"))
        assert window["state"] == ("missed" if index == 10 else "sent")
        facts: dict[str, object] = {
            "cost": "0.072" if index < 10 else "0", "cost_unit": "USD", "last_source_sync": midnight.isoformat(),
        }

        if index < 10:
            review = response_json(client.get(endpoint))
            assert review["state"] == "ready" and review["receipt"] is None
            assert len(review["a"]) == len(review["b"]) == 2
            assert all(card["source_id"] in roster["source_ids"] for card in review["a"] + review["b"])
            seen_editions.update(card["revision_id"] for card in review["a"] + review["b"])
            ranked_editions = {proposal["revision_id"] for proposal in proposals}
            ranked_arms = [arm for arm in ("a", "b") if {card["revision_id"] for card in review[arm]} == ranked_editions]
            assert len(ranked_arms) == 1, review
            project_arm = ranked_arms[0]
            control_arm = "b" if project_arm == "a" else "a"
            ratings = all_ratings(review)
            for rating in ratings:
                if rating["id"] == review[control_arm][0]["id"]:
                    rating["relevance"] = "no"
            vote = {"action_id": str(uuid4()), "comparison_id": review["id"],
                    "choice": project_arm if index < 6 else control_arm,
                    "ratings": ratings, "active_seconds": 144, "longest_pause_seconds": 0}
            receipt = response_json(client.post(endpoint + "/vote", headers=headers, json=vote))["receipt"]
            assert receipt["project_arm"] == project_arm
            assert response_json(client.get(endpoint))["receipt"] == receipt
            query = f"Synthetic review outcome {index}"
            decision = response_json(client.post("/decisions", headers=headers, json=refusal(proposals[0], reason=query)), 201)
            holdout_cases.append((query, decision["id"]))
            if index < 2:
                card = next(card for card in review[project_arm] if card["revision_id"] == proposals[0]["revision_id"])
                follow_ups.append({"decision_id": decision["id"], "ballot_id": receipt["id"], "card_id": card["id"], "useful": True})
        elif index == 10:
            assert client.get(endpoint).status_code == 404
            facts.update(known_delay="pc_offline", observed_pc_offline=[(due - timedelta(minutes=1)).isoformat(), Clock.instant.isoformat()])
        else:
            assert response_json(client.get(endpoint))["state"] == "quiet"

        if index == 8:
            facts["follow_ups"] = follow_ups
        if index == 13:
            holdout = []
            for query, decision_id in holdout_cases:
                results = response_json(client.get("/decisions", params={"q": query}))
                holdout.append({"id": str(uuid5(NAMESPACE_URL, query)), "frozen_settings": frozen_search,
                                "found_in_top_five": any(row["id"] == decision_id for row in results[:5])})
            facts["holdout"] = holdout
        response_json(client.post(endpoint + "/observations", headers=headers, json={"expected_version": 0, "facts": facts}))

        if index in (6, 13):
            omissions = response_json(client.get(f"{COMPARE}/omissions/{day}"))["sample"]
            assert len({item["event_id"] for item in omissions}) == 10
            assert seen_editions.isdisjoint(item["revision_id"] for item in omissions)

        if index == 6:
            week_one = response_json(client.get(f"{COMPARE}/report/{day}", params={"start": str(start_day)}))
            assert week_one["recommendation"] == "extend" and week_one["comparable_days"] == 7

    assert len(sent) == 13 and all("День сравнения" in message and "Synthetic" not in message for message in sent)
    report = response_json(client.get(f"{COMPARE}/report/{last_day}", params={"start": str(start_day)}))
    assert response_json(client.get(f"{COMPARE}/report/{last_day}")) == report
    assert client.get(f"{COMPARE}/report/{last_day}", params={"start": str(start_day - DAY)}).status_code == 422
    assert report["recommendation"] == "continue", report
    assert (report["calendar_days"], report["comparable_days"], report["quiet_days"], report["incomplete_days"]) == (14, 10, 3, 1)
    assert report["project"] == {"shown": 20, "rated": 20, "useful": 20}
    assert report["control"] == {"shown": 20, "rated": 20, "useful": 10}
    assert report["first_ten_project_wins"] == 6 and report["median_active_seconds"] == 144
    assert (report["confirmed_useful_decisions"], report["holdout_hits"], report["holdout_cases"]) == (2, 10, 10)
    assert Decimal(report["cost_per_useful_decision"]) == Decimal("0.36")
    assert (report["delivery"]["windows"], report["delivery"]["late"], report["delivery"]["important_confirmed_pc_delay"]) == (14, 1, 1)
