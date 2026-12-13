import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session
from telethon import functions, types
from test_decisions import new_project, proposal_body
from test_mtproto_adapter import resolved
from test_reader import COLLECTION, FEED, apply, event, register, rule

from second_brain import brief
from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.capture_models import Capture, Cursor
from second_brain.telegram import mtproto_directory, reader
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import EventKind, MessageKey, Role
from second_brain.telegram.reader import ReadBatch, read_batch

UTC_ZONE = "UTC"


def overview(context, **params):
    visit = context[0].get("/brief", params={"day": datetime.now(UTC).date().isoformat(), "timezone": UTC_ZONE, **params})
    assert visit.status_code == 200, visit.text
    assert visit.headers["cache-control"] == "no-store"
    return visit.json()


def publish(context, source, project=None, title="Synthetic release", idea_id=None, *, source_order=None):
    client, headers, engine, _ = context
    if project is None:
        project = new_project(context)
    with Session(engine) as db:
        captures = select(Capture).where(Capture.source_id == source[1]).order_by(Capture.source_order.desc())
        if source_order is not None:
            captures = captures.where(Capture.source_order == source_order)
        capture = db.scalars(captures).first()
        assert capture is not None
        capture_id = str(capture.id)
    result = client.post("/testing/proposals", headers=headers, json={
        **proposal_body(capture_id, project), "title": title, "idea_id": idea_id,
    })
    assert result.status_code == 201, result.text
    return result.json()


def associate(context, anchor, member, relation):
    result = context[0].post("/brief/links", headers=context[1], json={
        "id": str(uuid4()), "anchor_source_id": anchor["source_id"], "anchor_revision_id": anchor["revision_id"],
        "member_source_id": member["source_id"], "member_revision_id": member["revision_id"], "relation": relation,
    })
    assert result.status_code == 201, result.text
    return result.json()


def test_two_inboxes_one_release(decision_context):
    capture_context = decision_context
    alternate = replace(COLLECTION, id=413, username="fixture_other_topic")
    repost_peer = replace(FEED, id=419, username="fixture_repost")
    original = register(capture_context, FEED)
    repost = register(capture_context, repost_peer)
    assert apply(capture_context, original, FEED, (event(),)).accepted == 1
    assert apply(capture_context, repost, repost_peer, (event(repost_peer, text="Synthetic republication"),)).accepted == 1
    for peer in (COLLECTION, alternate):
        shelf = register(capture_context, peer, Role.COLLECTION, topic_id=4)
        forward = event(peer, message=201, topic_id=4, forwarded=True,
                        original=MessageKey(FEED.id, 101), text="Synthetic supplied forward")
        comment = event(peer, message=202, position=13, topic_id=4, kind=EventKind.REPLY,
                        reply_to=201, text=f"Independent comment for synthetic shelf {peer.id}")
        assert apply(capture_context, shelf, peer, (forward, comment)).accepted == 2
    first = publish(capture_context, original)
    copy = publish(capture_context, repost, project=first["project_id"])
    relation = associate(capture_context, first, copy, "republish")
    [item] = overview(capture_context)["cards"]
    assert (item["publication_count"], item["selection_count"], item["comment_count"]) == (2, 2, 2)
    assert item["independent_confirmations"] == 0
    assert {row["excerpt"] for row in item["evidence"] if row["role"] == "comment"} == {
        "Independent comment for synthetic shelf 411", "Independent comment for synthetic shelf 413",
    }
    assert all(row["excerpt"] is None for row in item["evidence"] if row["role"] == "selection")
    repeat = capture_context[0].post("/brief/links", headers=capture_context[1], json=relation)
    assert repeat.status_code == 200
    associate(capture_context, first, copy, "detached")
    assert len(overview(capture_context)["cards"]) == 2
    associate(capture_context, first, copy, "republish")
    assert len(overview(capture_context)["cards"]) == 1
    client, headers, _, _ = capture_context
    assert client.post(f"/sources/{original[1]}/revoke", headers=headers).status_code == 200
    [survivor] = overview(capture_context)["cards"]
    assert survivor["publication_count"] == 1
    assert all(row["source_id"] != str(original[1]) for row in survivor["evidence"])


def test_independent_disagreement(decision_context):
    capture_context = decision_context
    challenge = replace(FEED, id=418, username="fixture_check")
    supporting = replace(FEED, id=419, username="fixture_supporting")
    original = register(capture_context, FEED)
    other = register(capture_context, challenge)
    third = register(capture_context, supporting)
    apply(capture_context, original, FEED, (event(),))
    apply(capture_context, other, challenge, (event(challenge, text="Synthetic test gives a different result."),))
    apply(capture_context, third, supporting, (event(supporting, text="A separate synthetic test confirms the result."),))
    first = publish(capture_context, original)
    opposing = publish(capture_context, other, title="Synthetic opposing view")
    support = publish(capture_context, third, project=first["project_id"])
    associate(capture_context, first, opposing, "challenges")
    associate(capture_context, first, support, "supports")
    [card] = overview(capture_context)["cards"]
    assert card["independent_disagreements"] == card["independent_confirmations"] == 1
    assert {row["role"] for row in card["evidence"]} == {"primary", "challenges", "supports"}
    assert any("different result" in (row["excerpt"] or "") for row in card["evidence"] if row["role"] == "challenges")
    [filtered] = overview(capture_context, project_id=opposing["project_id"])["cards"]
    assert filtered["proposal_id"] == opposing["proposal_id"] and filtered["independent_confirmations"] == 0
    assert "Есть независимое подтверждение" not in filtered["priority_reasons"]


def test_no_signal_vs_gap_uses_real_empty_difference_envelopes(capture_context, monkeypatch):
    workspace, source, _ = register(capture_context, FEED)
    config = capture_context[0].app.state.settings.revocations
    engine = capture_context[2]
    day = datetime.now(UTC).date()
    start, end = brief.day_bounds(day, UTC_ZONE)

    class Clock(datetime):
        fixed_now = start - timedelta(minutes=2)

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    for module in (mtproto_directory, reader, brief):
        monkeypatch.setattr(module, "datetime", Clock)
    remote = 10
    delay = timedelta(seconds=2)

    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved()
        assert isinstance(request, functions.updates.GetChannelDifferenceRequest)
        Clock.fixed_now += delay
        return types.updates.ChannelDifferenceEmpty(remote, final=True)

    async def reconcile():
        return await MtprotoDirectory(rpc, 17).reconcile(rule(FEED, Role.FEED), FEED, 1, 10)

    def store(batch):
        with Session(engine) as db, db.begin():
            return read_batch(db, workspace, source, config, batch)

    first = asyncio.run(reconcile())
    assert first.verified is None and first.snapshot is not None
    assert store(first).coverage.through == 10
    Clock.fixed_now = end - timedelta(seconds=1)
    second = asyncio.run(reconcile())
    assert Clock.fixed_now > end
    store(second)
    partial = overview(capture_context)
    assert partial["cards"] == [] and not partial["coverage_complete"]
    assert datetime.fromisoformat(partial["coverage"][0]["covered_until"]) == end - timedelta(seconds=1)
    store(asyncio.run(reconcile()))
    quiet = overview(capture_context)
    assert quiet["cards"] == [] and quiet["coverage_complete"] and quiet["coverage"][0]["status"] == "complete"
    with Session(engine) as db:
        assert not db.scalars(select(Capture.id)).all()
    remote = 12
    gap = asyncio.run(reconcile())
    assert gap.snapshot is None
    assert store(gap).coverage.gap == (10, 12)
    assert not overview(capture_context)["coverage_complete"]
    with Session(engine) as db:
        cursor = db.get(Cursor, (workspace, source))
        window = db.get(TelegramVerifiedWindow, (workspace, source, 1))
        assert int(cursor.confirmed_through) == window.confirmed_pts == 10
    passive = ReadBatch(FEED, 1, (), observed_through=12)
    assert store(passive).coverage.gap is not None


def test_brief_day_bounds_use_both_local_midnights():
    spring, next_spring = brief.day_bounds(date(2026, 3, 8), "America/New_York")
    autumn, next_autumn = brief.day_bounds(date(2026, 11, 1), "America/New_York")
    assert next_spring - spring == timedelta(hours=23)
    assert next_autumn - autumn == timedelta(hours=25)
