from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid5

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_capture import send
from test_inbox import fixture_admin

from second_brain.capture_models import Capture, Cursor, Grant, Job, Revision, Source
from second_brain.db import Owner
from second_brain.policy import AccessMode
from second_brain.telegram.album import Album
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramBinding, TelegramObservation
from second_brain.telegram.normalize import (
    ActorKind,
    EventKind,
    Intent,
    MessageKey,
    Peer,
    PeerKind,
    Role,
    SourceRule,
    Update,
    normalize,
    public_handle,
)
from second_brain.telegram.reader import CoverageChanged, ReadBatch, read_batch

NOW = datetime.now(UTC)
FEED = Peer(410, "fixture_feed", PeerKind.CHANNEL, public=True)
COLLECTION = Peer(411, "fixture_selected", PeerKind.SUPERGROUP, public=True, forum=True)
EDITORIAL = Peer(412, "fixture_editorial", PeerKind.CHANNEL, public=True)


def event(peer=FEED, message=101, position=12, **changes):
    return replace(Update(
        message=MessageKey(peer.id, message), position=position, occurred_at=NOW,
        actor_kind=ActorKind.USER, actor_id=17, text="Canonical synthetic content",
    ), **changes)


def rule(peer, role, **changes):
    return replace(SourceRule(peer.id, peer.username, role, NOW - timedelta(hours=1)), **changes)


def register(context, peer, role=Role.FEED, *, topic_id=None, mode=AccessMode.ANALYZE):
    engine = fixture_admin(context)
    grant_id = uuid4()
    try:
        with Session(engine) as db, db.begin():
            workspace_id = db.scalars(select(Owner.workspace_id)).one()
            source_id = uuid5(workspace_id, f"telegram:{peer.kind}:{peer.id}:{topic_id or 0}")
            db.add(Source(
                workspace_id=workspace_id, id=source_id, kind="telegram",
                enabled=True, is_public=True,
            ))
            db.flush()
            db.add(Grant(
                workspace_id=workspace_id, source_id=source_id, id=grant_id, mode=mode,
                starts_at=NOW - timedelta(days=1), expires_at=NOW + timedelta(days=1),
            ))
            db.flush()
            db.add(TelegramBinding(
                workspace_id=workspace_id, source_id=source_id, policy_ref=grant_id, peer_id=peer.id,
                peer_kind=peer.kind, username=peer.username, topic_id=topic_id, role=role,
                owner_id=17, allowed_authors=[], since=NOW - timedelta(hours=1),
                paused=False, generation=1,
            ))
            db.add(Cursor(
                workspace_id=workspace_id, source_id=source_id, confirmed_through="10",
                highest_seen=10, verified_later=[], has_gap=False, generation=1,
            ))
    finally:
        engine.dispose()
    return workspace_id, source_id, grant_id


def apply(context, registered, peer, updates=(), verified=None):
    with Session(context[2]) as db, db.begin():
        return read_batch(
            db, registered[0], registered[1], context[0].app.state.settings.revocations,
            ReadBatch(peer, 1, tuple(updates), verified),
        )


def test_topic_sender():
    selected = rule(COLLECTION, Role.COLLECTION, topic_id=4, owner_id=17)
    forward = event(
        COLLECTION, topic_id=4, forwarded=True, original=MessageKey(FEED.id, 101),
        text="Must never be copied from forwarding",
    )
    assert normalize(replace(forward, topic_id=5), selected, COLLECTION, AccessMode.ANALYZE) is None
    assert normalize(replace(forward, actor_id=42), selected, COLLECTION, AccessMode.ANALYZE) is None
    choice = normalize(forward, selected, COLLECTION, AccessMode.ANALYZE)
    assert choice and choice.intent is Intent.SELECTION
    assert choice.text is None and choice.original == MessageKey(FEED.id, 101)


def test_anonymous_admin():
    update = event(COLLECTION, actor_kind=ActorKind.ANONYMOUS, actor_id=17)
    assert normalize(
        update, rule(COLLECTION, Role.COLLECTION, owner_id=17), COLLECTION, AccessMode.ANALYZE
    ) is None
    editorial = event(EDITORIAL, actor_kind=ActorKind.CHANNEL, actor_id=EDITORIAL.id)
    accepted = normalize(editorial, rule(EDITORIAL, Role.EDITORIAL), EDITORIAL, AccessMode.ANALYZE)
    assert accepted and accepted.intent is Intent.PUBLICATION
    assert accepted.text == editorial.text


def test_one_release_two_collections(capture_context):
    another = replace(COLLECTION, id=413, username="fixture_second_collection")
    original = register(capture_context, FEED)
    choices = (register(capture_context, COLLECTION, Role.COLLECTION, topic_id=4),
               register(capture_context, another, Role.COLLECTION, topic_id=4))
    assert apply(capture_context, original, FEED, (event(),)).accepted == 1
    replay_events = []
    for peer, binding in zip((COLLECTION, another), choices, strict=True):
        chosen = event(
            peer, message=201, topic_id=4, forwarded=True,
            original=MessageKey(FEED.id, 101), text="Forwarded copy must not be stored",
        )
        reply = event(
            peer, message=202, position=13, topic_id=4, kind=EventKind.REPLY,
            reply_to=201, text=f"Owner comment from {peer.id}",
        )
        replay_events.append(chosen)
        assert apply(capture_context, binding, peer, (chosen, reply)).accepted == 2
        result = apply(capture_context, binding, peer, (chosen, reply))
        assert result.repeats == 2 and result.accepted == 0
    with Session(capture_context[2]) as db:
        canonical = db.scalars(select(Capture).where(Capture.source_id == original[1])).one()
        relations = db.scalars(select(TelegramObservation)).all()
        selections = [item for item in relations if item.intent == "selection"]
        comments = [item for item in relations if item.intent == "comment"]
        assert len(selections) == len(comments) == 2
        assert {item.original_capture_id for item in selections} == {canonical.id}
        assert {item.reply_to_message_id for item in comments} == {201}
        bodies = db.scalars(select(Revision.body)).all()
        assert bodies.count("Canonical synthetic content") == 1
        assert bodies.count(None) == 2
        assert "Forwarded copy must not be stored" not in bodies
    client, headers, _, _ = capture_context
    assert client.post(f"/sources/{original[1]}/revoke", headers=headers).status_code == 200
    for peer, binding, chosen in zip((COLLECTION, another), choices, replay_events, strict=True):
        assert apply(capture_context, binding, peer, (chosen,)).repeats == 1
    with Session(capture_context[2]) as db:
        surviving = db.scalars(select(TelegramObservation)).all()
        assert all(item.intent == "comment" for item in surviving)
        assert len(surviving) == 2


def test_gap_then_restart(capture_context):
    source = register(capture_context, FEED)
    later = event(position=19)
    first = apply(capture_context, source, FEED, (later,), VerifiedRange(15, 20))
    assert first.coverage and first.coverage.through == 10 and first.coverage.gap == (10, 15)
    replay = apply(capture_context, source, FEED, (later,), VerifiedRange(8, 15))
    assert replay.repeats == 1
    assert replay.coverage and replay.coverage.through == 20 and replay.coverage.gap is None
    with Session(capture_context[2]) as db:
        assert len(db.scalars(select(Capture)).all()) == len(db.scalars(select(Job)).all()) == 1
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "20"
    with Session(capture_context[2]) as db, pytest.raises(CoverageChanged):
        read_batch(
            db, source[0], source[1], capture_context[0].app.state.settings.revocations,
            ReadBatch(FEED, 2, (), VerifiedRange(20, 25)),
        )


def test_late_album():
    source = rule(FEED, Role.FEED)
    current = normalize(event(message=2, position=15, grouped_id=71), source, FEED, AccessMode.ANALYZE)
    late = normalize(event(message=1, position=13, grouped_id=71), source, FEED, AccessMode.ANALYZE)
    assert current and late
    archive = Album(FEED.id, 71).apply(current).apply(late).apply(late)
    assert archive.version == 2
    assert [part.place.message_id for part in archive.parts] == [1, 2]


def test_reused_handle(capture_context):
    source = register(capture_context, FEED)
    assert apply(capture_context, source, FEED, (event(),)).accepted == 1
    with Session(capture_context[2]) as db:
        revision = db.scalars(select(Revision).where(Revision.source_id == source[1])).one()
        location = f"/evidence/{source[1]}/{revision.id}"
    assert capture_context[0].get(location).status_code == 200
    rebound = replace(FEED, id=710)
    result = apply(capture_context, source, rebound, (event(rebound),), VerifiedRange(10, 15))
    assert result.stopped == "address_reassigned"
    assert capture_context[0].get(location).status_code == 404
    assert apply(capture_context, source, FEED).stopped == "address_reassigned"
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "10"


def test_private_addresses_and_public_http_capture_are_rejected(capture_context):
    for private in ["https://t.me/+invite", "https://t.me/c/101/22", "https://other.test/fixture"]:
        with pytest.raises(ValueError):
            public_handle(private)
    assert public_handle("https://t.me/Fixture_Feed") == "fixture_feed"
    source = register(capture_context, FEED)
    client, headers, _, manual = capture_context
    reply = client.post("/captures", headers=headers, json={
        **manual, "source_id": str(source[1]), "policy_ref": str(source[2]),
    })
    assert reply.status_code == 403


def test_forward_replay_links_an_original_that_arrived_late(capture_context):
    source = register(capture_context, FEED)
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    chosen = event(
        COLLECTION, message=201, forwarded=True,
        original=MessageKey(FEED.id, 101), text="Forwarded copy must not be stored",
    )
    assert apply(capture_context, collection, COLLECTION, (chosen,)).accepted == 1
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramObservation)).one().original_capture_id is None
    assert apply(capture_context, source, FEED, (event(),)).accepted == 1
    assert apply(capture_context, collection, COLLECTION, (chosen,)).repeats == 1
    with Session(capture_context[2]) as db:
        relation = db.scalars(select(TelegramObservation)).one()
        assert relation.original_source_id == source[1] and relation.original_capture_id
        canonical = db.scalars(select(Capture).where(Capture.source_id == source[1])).one()
        assert relation.original_capture_id == canonical.id
    with pytest.raises(HTTPException, match="Delivery key was already used") as conflict:
        apply(
            capture_context, collection, COLLECTION,
            (replace(chosen, original=MessageKey(FEED.id, 123)),),
            VerifiedRange(10, 15),
        )
    assert conflict.value.status_code == 409
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, collection[:2])
        assert cursor and cursor.confirmed_through == "10"


@pytest.mark.parametrize("comment_first", [True, False])
def test_changed_delivery_intent_does_not_confirm_coverage(capture_context, comment_first):
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    publication = event(COLLECTION, message=202, text="Same synthetic text")
    comment = replace(publication, kind=EventKind.REPLY, reply_to=201)
    first, changed = (comment, publication) if comment_first else (publication, comment)
    assert apply(capture_context, collection, COLLECTION, (first,)).accepted == 1
    with pytest.raises(HTTPException, match="Delivery key was already used") as conflict:
        apply(capture_context, collection, COLLECTION, (changed,), VerifiedRange(10, 15))
    assert conflict.value.status_code == 409
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, collection[:2])
        assert cursor and cursor.confirmed_through == "10"


def test_unapplied_deletion_does_not_confirm_a_batch(capture_context):
    source = register(capture_context, FEED)
    result = apply(
        capture_context, source, FEED,
        (event(), event(message=102, position=13, kind=EventKind.DELETE)),
        VerifiedRange(10, 15),
    )
    assert result.stopped == "requires_reconciliation"
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "10"
        assert db.scalars(select(Capture)).all() == []


def test_forwarded_album_does_not_advance_before_assembly(capture_context):
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    result = apply(capture_context, collection, COLLECTION, (
        event(COLLECTION, forwarded=True, grouped_id=71, original=MessageKey(FEED.id, 101)),
    ), VerifiedRange(10, 15))
    assert result.stopped == "requires_reconciliation"
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Capture)).all() == []
        cursor = db.get(Cursor, collection[:2])
        assert cursor and cursor.confirmed_through == "10"


def test_copy_restriction_stops_access_and_does_not_hide_unrelated_inbox_rows(capture_context):
    manual = send(capture_context)
    assert manual.status_code == 201
    source = register(capture_context, FEED)
    assert apply(capture_context, source, FEED, (event(), event(message=102, position=13))).accepted == 2
    with Session(capture_context[2]) as db:
        revision = db.scalars(
            select(Revision).where(Revision.source_id == source[1], Revision.source_order == 12)
        ).one()
        location = f"/evidence/{source[1]}/{revision.id}"
    assert capture_context[0].get(location).status_code == 200
    result = apply(
        capture_context, source, FEED,
        (event(position=14, copy_protected=True),), VerifiedRange(10, 14),
    )
    assert result.stopped == "copy_restricted"
    assert capture_context[0].get(location).status_code == 404
    page = capture_context[0].get("/inbox", params={"limit": 1})
    assert page.status_code == 200
    assert [row["id"] for row in page.json()["items"]] == [manual.json()["capture_id"]]


def test_revoking_an_original_purges_unresolved_origin_pointers(capture_context):
    source = register(capture_context, FEED)
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    choice = event(COLLECTION, forwarded=True, original=MessageKey(FEED.id, 101))
    assert apply(capture_context, collection, COLLECTION, (choice,)).accepted == 1
    with Session(capture_context[2]) as db:
        relation = db.scalars(select(TelegramObservation)).one()
        assert relation.original_source_id == source[1] and relation.original_capture_id is None
    client, headers, _, _ = capture_context
    assert client.post(f"/sources/{source[1]}/revoke", headers=headers).status_code == 200
    assert apply(capture_context, collection, COLLECTION, (choice,)).repeats == 1
    with pytest.raises(HTTPException, match="Delivery key was already used") as conflict:
        apply(
            capture_context, collection, COLLECTION,
            (replace(choice, original=MessageKey(FEED.id, 123)),),
        )
    assert conflict.value.status_code == 409
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramObservation)).all() == []
