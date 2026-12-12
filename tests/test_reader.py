from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid5

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_capture import send
from test_inbox import fixture_admin

from second_brain.capture_models import Capture, Cursor, Document, Grant, Job, Revision, Source
from second_brain.db import Owner
from second_brain.policy import AccessMode
from second_brain.telegram.album import Album
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramAlbumPart, TelegramBinding, TelegramObservation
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


def apply(context, registered, peer, updates=(), verified=None, *, closed_albums=frozenset()):
    with Session(context[2]) as db, db.begin():
        return read_batch(
            db, registered[0], registered[1], context[0].app.state.settings.revocations,
            ReadBatch(peer, 1, tuple(updates), verified, closed_albums=closed_albums),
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


def test_unknown_deletion_and_normal_post_are_reconciled_together(capture_context):
    source = register(capture_context, FEED)
    result = apply(
        capture_context, source, FEED,
        (event(), event(message=102, position=13, kind=EventKind.DELETE)),
        VerifiedRange(10, 15),
    )
    assert result.accepted == 1 and result.coverage and result.coverage.through == 15
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "15"
        assert len(db.scalars(select(Capture)).all()) == 1


def test_forwarded_album_does_not_advance_before_assembly(capture_context):
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    result = apply(capture_context, collection, COLLECTION, (
        event(COLLECTION, forwarded=True, grouped_id=71, original=MessageKey(FEED.id, 101)),
    ), VerifiedRange(10, 15))
    assert result.coverage and result.coverage.through == 11
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Capture)).all() == []
        cursor = db.get(Cursor, collection[:2])
        assert cursor and cursor.confirmed_through == "11"


def test_closed_album_repeats_and_a_new_member_without_text(capture_context):
    source = register(capture_context, FEED)
    first = event(message=101, position=13, grouped_id=71, text="First synthetic part")
    second = event(message=102, position=15, grouped_id=71, text="Second synthetic part")
    result = apply(capture_context, source, FEED, (second, first, second), VerifiedRange(12, 15), closed_albums={71})
    assert result.accepted == 1 and result.coverage and result.coverage.gap == (10, 12)
    result = apply(capture_context, source, FEED, (first, second), VerifiedRange(10, 15), closed_albums={71})
    assert result.repeats == 1 and result.coverage and result.coverage.through == 15
    member = event(message=103, position=14, grouped_id=71, text=None)
    assert apply(capture_context, source, FEED, (member,), VerifiedRange(13, 15), closed_albums={71}).accepted == 1
    advance = replace(second, position=18)
    older = replace(second, position=17, text="Stale caption")
    assert apply(capture_context, source, FEED, (advance,), VerifiedRange(15, 18), closed_albums={71}).repeats == 1
    assert apply(capture_context, source, FEED, (older,), VerifiedRange(16, 18), closed_albums={71}).repeats == 1
    with Session(capture_context[2]) as db:
        document = db.scalars(select(Document)).one()
        assert document.external_key == "telegram:album:71"
        revisions = db.scalars(select(Revision).order_by(Revision.source_order)).all()
        assert [revision.source_order for revision in revisions] == [1, 2]
        assert revisions[0].digest != revisions[1].digest
        assert [revision.body for revision in revisions] == ["First synthetic part\n\nSecond synthetic part"] * 2
        assert len(db.scalars(select(Capture)).all()) == len(db.scalars(select(Job)).all()) == 2
        parts = db.scalars(select(TelegramAlbumPart).order_by(TelegramAlbumPart.message_id)).all()
        assert [(part.message_id, part.position) for part in parts] == [(101, 13), (102, 18), (103, 14)]


def test_unsettled_album_survives_restart_and_allows_ordinary_posts(capture_context):
    source = register(capture_context, FEED)
    first = event(message=101, position=13, grouped_id=71)
    second = event(message=102, position=18, grouped_id=71)
    ordinary = event(message=103, position=15)
    result = apply(capture_context, source, FEED, (first, ordinary), VerifiedRange(10, 15))
    assert result.accepted == 1 and result.coverage and result.coverage.through == 12
    assert result.coverage.highest_seen == 15
    missed = apply(capture_context, source, FEED, (), VerifiedRange(12, 16), closed_albums={71})
    assert missed.coverage and missed.coverage.through == 12
    partial = apply(capture_context, source, FEED, (second,), VerifiedRange(12, 18), closed_albums={71})
    assert partial.coverage and partial.coverage.through == 12
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramAlbumPart)).all() == []
        assert db.scalars(select(Document.external_key)).all() == ["telegram:103"]
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.unsettled_albums == {"71": {
            "101": {"first": 13, "latest": 13, "intent": "publication"},
            "102": {"first": 18, "latest": 18, "intent": "publication"},
        }}
    closed = apply(capture_context, source, FEED, (second, first), VerifiedRange(12, 18), closed_albums={71})
    assert closed.accepted == 1 and closed.coverage and closed.coverage.through == 18
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.unsettled_albums is None


def test_album_conflict_rolls_back_other_albums_jobs_and_cursor(capture_context):
    source = register(capture_context, FEED)
    safe = event(message=108, position=13, grouped_id=70)
    conflict = event(message=109, position=14, grouped_id=71)
    with pytest.raises(CoverageChanged, match="Album edition conflicts"):
        apply(capture_context, source, FEED, (safe, conflict, replace(conflict, text="Different synthetic caption")),
              VerifiedRange(10, 15), closed_albums={70, 71})
    with Session(capture_context[2]) as db:
        for model in (Document, Capture, Revision, Job, TelegramAlbumPart):
            assert db.scalars(select(model)).all() == []
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "10" and cursor.unsettled_albums is None


@pytest.mark.parametrize("forward_first", [False, True])
def test_pending_album_cannot_change_publication_intent(capture_context, forward_first):
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    native = event(COLLECTION, message=201, position=12, grouped_id=71, text="Example pending caption")
    forwarded = replace(native, forwarded=True, original=MessageKey(FEED.id, 101))
    initial, changed = (forwarded, native) if forward_first else (native, forwarded)
    pending = apply(capture_context, collection, COLLECTION, (initial,), VerifiedRange(10, 15))
    assert pending.coverage and pending.coverage.through == 11
    with pytest.raises(CoverageChanged, match="pending message changed album membership"):
        apply(capture_context, collection, COLLECTION, (changed,), VerifiedRange(10, 15), closed_albums={71})
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Revision)).all() == []
        assert db.scalars(select(Job)).all() == []
        cursor = db.get(Cursor, collection[:2])
        assert cursor and cursor.confirmed_through == "11"


def test_zero_position_does_not_create_an_unclosable_album(capture_context):
    source = register(capture_context, FEED)
    with pytest.raises(CoverageChanged, match="no positive position"):
        apply(capture_context, source, FEED, (event(position=0, grouped_id=71),), VerifiedRange(10, 15))
    with Session(capture_context[2]) as db:
        cursor = db.get(Cursor, source[:2])
        assert cursor and cursor.confirmed_through == "10" and cursor.unsettled_albums is None


@pytest.mark.parametrize("grouped_first", [True, False])
def test_message_cannot_move_between_an_album_and_an_ordinary_document(capture_context, grouped_first):
    source = register(capture_context, FEED)
    ordinary = event(position=13)
    grouped = replace(ordinary, grouped_id=71)
    original, changed = (grouped, ordinary) if grouped_first else (ordinary, grouped)
    assert apply(capture_context, source, FEED, (original,), VerifiedRange(10, 13), closed_albums={71}).accepted == 1
    with pytest.raises(CoverageChanged, match="captured"):
        apply(capture_context, source, FEED, (replace(changed, position=14),), VerifiedRange(13, 14), closed_albums={71})


@pytest.mark.parametrize("grouped_selection", [False, True])
def test_reference_album_selection_links_to_original_without_copying_text(capture_context, grouped_selection):
    source = register(capture_context, FEED, mode=AccessMode.REFERENCE)
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    client, headers, _, _ = capture_context
    first = event(message=101, position=13, grouped_id=71, text="Omit original reference text")
    second = event(message=102, position=14, grouped_id=71, text="Omit second reference text")
    forwarded = event(COLLECTION, message=203, position=15, forwarded=True,
                      original=MessageKey(FEED.id, 102), text="Omit forwarded reference text",
                      grouped_id=83 if grouped_selection else None)
    assert apply(capture_context, source, FEED, (first, second), VerifiedRange(10, 15), closed_albums={71}).accepted == 1
    assert apply(capture_context, collection, COLLECTION, (forwarded,), VerifiedRange(10, 15), closed_albums={83}).accepted == 1
    with Session(capture_context[2]) as db:
        album_capture = db.scalars(select(Capture).where(Capture.source_id == source[1])).one()
        link = db.scalars(select(TelegramObservation)).one()
        assert link.original_capture_id == album_capture.id and link.original_message_id == 102
        assert all(part.body is None for part in db.scalars(select(TelegramAlbumPart)))
        assert all(revision.body is None for revision in db.scalars(select(Revision)))
        assert db.scalars(select(Job)).all() == []
    assert client.post(f"/sources/{source[1]}/revoke", headers=headers).status_code == 200
    assert apply(capture_context, collection, COLLECTION, (forwarded,), VerifiedRange(10, 15), closed_albums={83}).repeats == 1
    if grouped_selection:
        with pytest.raises(CoverageChanged, match="captured message changed album membership"):
            apply(capture_context, collection, COLLECTION, (
                replace(forwarded, position=16, grouped_id=None, forwarded=False, original=None),
            ), VerifiedRange(15, 16))
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramAlbumPart.source_id)).all() == ([collection[1]] if grouped_selection else [])
        assert db.scalars(select(TelegramObservation)).all() == []
        assert db.scalars(select(Capture.source_id)).all() == [collection[1]]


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
