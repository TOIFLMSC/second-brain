from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy.orm import Session
from test_brief import associate, overview, publish
from test_capture import send
from test_decisions import new_project
from test_decisions import publish as publish_manual
from test_reader import COLLECTION, FEED, NOW, apply, event, register
from test_retention import approved, rules

from second_brain import brief
from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.telegram import reader
from second_brain.telegram.coverage import VerifiedSnapshot
from second_brain.telegram.normalize import EventKind, MessageKey, Role
from second_brain.telegram.reader import ReadBatch, read_batch


def test_unchanged_edition_preserves_proposal_but_return_after_change_does_not(decision_context):
    proposal = publish_manual(decision_context, new_project(decision_context))
    [original] = overview(decision_context)["cards"]
    note = "Evidence for synthetic edition 1."
    same = send(decision_context, source_order=2, delivery_key="same", note=note)
    assert same.status_code == 201 and same.json()["status"] == "unchanged"
    current_view = overview(decision_context)
    [current] = current_view["cards"]
    assert current["proposal_id"] == original["proposal_id"] == proposal["proposal_id"]
    assert current["event_id"] == original["event_id"] and current["publication_count"] == 1
    exact = overview(decision_context, idea_id=current["idea_id"], version=current["version"],
                     selected_as_of=current_view["as_of"])["selected_card"]
    assert exact == current
    assert send(decision_context, source_order=3, delivery_key="changed", note="Different").status_code == 201
    assert send(decision_context, source_order=4, delivery_key="back", note=note).status_code == 201
    assert overview(decision_context)["cards"] == []


def test_revoking_latest_anchor_does_not_restore_superseded_support(decision_context):
    client, headers, _, _ = decision_context
    project = new_project(decision_context)

    def post(peer):
        source = register(decision_context, peer)
        assert apply(decision_context, source, peer, (event(peer, text=f"Synthetic {peer.id}"),)).accepted == 1
        return publish(decision_context, source, project)

    old = post(FEED)
    new = post(replace(FEED, id=416, username="fixture_new"))
    member = post(replace(FEED, id=417, username="fixture_member"))
    associate(decision_context, old, member, "supports")
    assert sum(c["independent_confirmations"] for c in overview(decision_context)["cards"]) == 1
    associate(decision_context, new, member, "republish")
    assert all(c["independent_confirmations"] == 0 for c in overview(decision_context)["cards"])
    assert client.post(f"/sources/{new['source_id']}/revoke", headers=headers).status_code == 200
    cards = overview(decision_context)["cards"]
    assert {c["proposal_id"] for c in cards} == {old["proposal_id"], member["proposal_id"]}
    assert all(c["publication_count"] == 1 and c["independent_confirmations"] == 0 for c in cards)


def test_grant_expires_during_brief_assembly(decision_context, monkeypatch):
    source = register(decision_context, FEED)
    assert apply(decision_context, source, FEED, (event(text="Synthetic expired evidence"),)).accepted == 1
    proposal = publish(decision_context, source, title="Synthetic expired title")
    assert overview(decision_context)["cards"][0]["proposal_id"] == proposal["proposal_id"]

    class Clock(datetime):
        instant = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    original = brief.event_cards

    def expire(*args, **kwargs):
        cards = original(*args, **kwargs)
        Clock.instant = NOW + timedelta(days=1)
        return cards

    monkeypatch.setattr(brief, "datetime", Clock)
    monkeypatch.setattr(brief, "event_cards", expire)
    result = decision_context[0].get("/brief", params={"day": Clock.instant.date().isoformat(), "timezone": "UTC"})
    assert Clock.instant == NOW + timedelta(days=1)
    assert result.status_code == 503
    assert "Synthetic expired" not in result.text and proposal["proposal_id"] not in result.text


def test_link_resolution_after_cutoff_does_not_change_past_brief(decision_context, monkeypatch):
    original = register(decision_context, FEED)
    first = register(decision_context, COLLECTION, Role.COLLECTION, topic_id=4)
    other_peer = replace(COLLECTION, id=416, username="fixture_second_shelf")
    second = register(decision_context, other_peer, Role.COLLECTION, topic_id=4)
    item = event(COLLECTION, message=201, topic_id=4, forwarded=True, original=MessageKey(FEED.id, 101))
    assert apply(decision_context, first, COLLECTION, (item,)).accepted == 1
    assert apply(decision_context, original, FEED, (event(),)).accepted == 1
    other = replace(item, message=MessageKey(other_peer.id, 201))
    assert apply(decision_context, second, other_peer, (other,)).accepted == 1
    publish(decision_context, original)
    before_repeat = datetime.now(UTC)
    assert overview(decision_context)["cards"][0]["selection_count"] == 1
    assert apply(decision_context, first, COLLECTION, (item,)).repeats == 1
    assert overview(decision_context)["cards"][0]["selection_count"] == 2

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return before_repeat.astimezone(tz)

    monkeypatch.setattr(brief, "datetime", Clock)
    assert overview(decision_context)["cards"][0]["selection_count"] == 1


def test_feed_forward_and_forum_reply_keep_separate_roles(decision_context):
    original = register(decision_context, COLLECTION, Role.FEED)
    syndication = register(decision_context, FEED, Role.FEED)
    post = event(COLLECTION, topic_id=4)
    reply = event(COLLECTION, topic_id=4, message=102, position=13, kind=EventKind.REPLY, reply_to=101)
    wrong_topic = replace(reply, topic_id=5, message=MessageKey(COLLECTION.id, 103), position=14)
    assert apply(decision_context, original, COLLECTION, (post, reply, wrong_topic)).accepted == 3
    forward = event(FEED, forwarded=True, original=post.message)
    assert apply(decision_context, syndication, FEED, (forward,)).accepted == 1
    main = publish(decision_context, original, source_order=12)
    [card] = overview(decision_context)["cards"]
    assert card["publication_count"] == 2
    assert card["selection_count"] == 0
    assert card["comment_count"] == 1
    assert {row["role"] for row in card["evidence"]} == {"primary", "republish", "comment"}
    comment = publish(decision_context, original, project=main["project_id"], source_order=13)
    rejected = decision_context[0].post("/brief/links", headers=decision_context[1], json={
        "id": str(uuid4()), "relation": "republish", "anchor_source_id": comment["source_id"],
        "anchor_revision_id": comment["revision_id"], "member_source_id": main["source_id"],
        "member_revision_id": main["revision_id"],
    })
    assert rejected.status_code == 409, rejected.text


def test_links_refuse_indirect_support_and_cycles(decision_context):
    project = new_project(decision_context)
    peers = (FEED, replace(FEED, id=416, username="fixture_counter"), replace(FEED, id=417, username="fixture_check"))
    editions = []
    for peer in peers:
        source = register(decision_context, peer)
        assert apply(decision_context, source, peer, (event(peer),)).accepted == 1
        editions.append(publish(decision_context, source, project))
    primary, disagreement, verification = editions
    associate(decision_context, primary, disagreement, "challenges")
    for member in (primary, verification):
        response = decision_context[0].post("/brief/links", headers=decision_context[1], json={
            "id": str(uuid4()), "relation": "supports", "anchor_source_id": disagreement["source_id"],
            "anchor_revision_id": disagreement["revision_id"], "member_source_id": member["source_id"],
            "member_revision_id": member["revision_id"],
        })
        assert response.status_code == 409, response.text
    card = next(row for row in overview(decision_context)["cards"] if row["independent_disagreements"])
    assert card["proposal_id"] == primary["proposal_id"] and card["independent_confirmations"] == 0


def test_ongoing_reads_do_not_extend_the_lifetime_of_old_coverage(capture_context, monkeypatch):
    client, _, engine, _ = capture_context
    workspace, source, _ = register(capture_context, FEED)
    approved(capture_context, rules(operational_seconds=3600))
    seed = datetime.now(UTC)
    config = client.app.state.settings.revocations

    class Clock(datetime):
        instant = seed

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    for module in (reader, brief):
        monkeypatch.setattr(module, "datetime", Clock)

    def verify_at(minute):
        Clock.instant = seed + timedelta(minutes=minute)
        verification = VerifiedSnapshot(Clock.instant, Clock.instant, 10)
        with Session(engine) as db, db.begin():
            read_batch(db, workspace, source, config, ReadBatch(
                FEED, 1, (), requested_after=10, track_transport=True, snapshot=verification,
            ))

    for minute in (0, 15, 30, 45):
        verify_at(minute)
    Clock.instant = seed + timedelta(minutes=60)
    day = seed.date().isoformat()
    response = client.get("/brief", params={"timezone": "UTC", "day": day})
    assert response.status_code == 200 and response.json()["coverage"][0]["status"] == "unknown"
    verify_at(61)
    with Session(engine) as db:
        window = db.get(TelegramVerifiedWindow, (workspace, source, 1))
        assert window.covered_from == window.covered_until == Clock.instant
