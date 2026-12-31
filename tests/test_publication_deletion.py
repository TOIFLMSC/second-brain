import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from shutil import copyfile
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_decisions import new_project, proposal_body, refusal
from test_inbox import fixture_admin
from test_reader import COLLECTION, EDITORIAL, FEED, apply, event, register
from test_revocation import journal_for

from second_brain import worker
from second_brain.capture_models import Capture, Document, Job, Revision
from second_brain.jobs import claim
from second_brain.revocation_journal import Journal, JournalConfig, JournalUnavailable
from second_brain.revocation_models import PublicationDeletionReceipt
from second_brain.revoke import checked_journal
from second_brain.telegram import reader
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramAlbumPart, TelegramBinding, TelegramObservation
from second_brain.telegram.normalize import EventKind, MessageKey, Role


def test_source_and_publication_receipts_share_one_contiguous_epoch(tmp_path):
    journal = Journal.initialize(tmp_path / "journal.sqlite3", uuid4())
    now = datetime.now(UTC)
    first = journal.record(uuid4(), now=now)
    with ThreadPoolExecutor(max_workers=2) as pool:
        repeated = list(pool.map(lambda _: journal.record_publication("channel", 41, 5, (71,), now=now), range(2)))
    last = journal.record(uuid4(), now=now)
    assert repeated[0] == repeated[1] and [first.epoch, repeated[0].epoch, last.epoch] == [1, 2, 3]
    snapshot = journal.snapshot(minimum_epoch=3)
    assert snapshot.entries == (first, last) and snapshot.deletions == (repeated[0],)


def test_deletion_is_shared_by_the_same_peer_even_when_one_scope_is_paused(capture_context):
    first = register(capture_context, COLLECTION)
    second = register(capture_context, COLLECTION, Role.COLLECTION, topic_id=41)
    unrelated = register(capture_context, EDITORIAL)
    member = event(COLLECTION, message=101, position=12, topic_id=41)
    neighbor = event(COLLECTION, message=102, position=13, topic_id=41, kind=EventKind.REPLY, reply_to=101)
    assert apply(capture_context, first, COLLECTION, (member, neighbor)).accepted == 2
    assert apply(capture_context, second, COLLECTION, (member,)).accepted == 1
    assert apply(capture_context, unrelated, EDITORIAL, (event(EDITORIAL, message=101),)).accepted == 1
    engine = fixture_admin(capture_context)
    try:
        with Session(engine) as db, db.begin():
            binding = db.get(TelegramBinding, first[:2])
            assert binding is not None
            binding.paused = True
    finally:
        engine.dispose()
    deletion = event(COLLECTION, message=101, position=15, kind=EventKind.DELETE)
    assert apply(capture_context, first, COLLECTION, (deletion,)).stopped == "paused"
    repeated = apply(capture_context, second, COLLECTION, (member, deletion), VerifiedRange(10, 15))
    assert repeated.accepted == 0 and repeated.coverage and repeated.coverage.through == 15
    with Session(capture_context[2]) as db:
        actual = set(db.execute(select(Document.source_id, Document.external_key)))
        assert actual == {(first[1], "telegram:102"), (unrelated[1], "telegram:101")}
        deletion_receipt = db.scalars(select(PublicationDeletionReceipt)).one()
        assert deletion_receipt.epoch == 1 and deletion_receipt.peer_id == COLLECTION.id


def test_journal_denies_publication_during_postgres_failure(decision_context, monkeypatch):
    client, headers, engine, _ = decision_context
    source = register(decision_context, FEED)
    neighbor = register(decision_context, EDITORIAL)
    posted = event(message=101, position=12, text="Synthetic deleted publication")
    assert apply(decision_context, neighbor, EDITORIAL, (event(EDITORIAL, message=101),)).accepted == 1
    assert apply(decision_context, source, FEED, (posted,)).accepted == 1
    with Session(engine) as db:
        saved = db.scalars(select(Capture).where(Capture.source_id == source[1])).one()
        surviving = db.scalars(select(Capture).where(Capture.source_id == neighbor[1])).one()
        evidence = f"/evidence/{source[1]}/{saved.revision_id}"
        capture_url = f"/inbox/captures/{saved.id}"
        preview = f"/sources/{source[1]}/preview"

    project_id = new_project(decision_context)
    proposal = client.post("/testing/proposals", headers=headers, json=proposal_body(str(saved.id), project_id))
    assert proposal.status_code == 201
    decided = client.post("/decisions", headers=headers, json=refusal(proposal.json()))
    assert decided.status_code == 201
    decision_id = decided.json()["id"]
    as_of = datetime.now(UTC).isoformat()
    assert client.get(evidence, params={"as_of": as_of}).json()["body"] == posted.text

    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        first = claim(db, now=datetime.now(UTC))
        leased = claim(db, now=datetime.now(UTC))
        assert first and first.source_id == neighbor[1] and leased and leased.source_id == source[1]
    with monkeypatch.context() as patch:
        def disconnect(*args):
            raise RuntimeError("Synthetic PostgreSQL failure after journal commit")

        patch.setattr(reader, "apply_publication_deletion", disconnect)
        with pytest.raises(RuntimeError, match="after journal commit"):
            apply(decision_context, source, FEED, (event(message=101, position=14, kind=EventKind.DELETE),))

    with Session(engine) as db:
        assert db.scalars(select(PublicationDeletionReceipt)).all() == []
        assert db.scalars(select(Revision.body).where(Revision.source_id == source[1])).one() == posted.text
    assert client.get(evidence, params={"as_of": as_of}).status_code == 404
    assert client.get(capture_url).status_code == 404
    assert client.get(preview).json()["items"] == []
    assert client.get(f"/ideas/{proposal.json()['idea_id']}", params={"as_of": as_of}).status_code == 404
    assert client.get("/decisions", params={"q": "исходная"}).json() == []
    receipt = client.get(f"/decisions/{decision_id}").json()
    assert receipt["evidence_status"] == "unavailable" and receipt["reason"] is None
    assert [row["id"] for row in client.get("/inbox", params={"limit": 1}).json()["items"]] == [str(surviving.id)]
    worker.prepare(factory, leased, client.app.state.settings.revocations)
    with Session(engine) as db:
        assert db.scalars(select(Job.state).where(Job.source_id == source[1])).one() == "failed"
    assert client.get("/captures/jobs/failed").json() == []

    assert apply(decision_context, source, FEED, (posted,), VerifiedRange(10, 15)).accepted == 0
    with Session(engine) as db:
        assert db.scalars(select(Revision).where(Revision.source_id == source[1])).all() == []
        assert db.scalars(select(PublicationDeletionReceipt)).one().epoch == 1
    assert client.get(f"/decisions/{decision_id}").json() == receipt


def test_album_deletion_removes_its_editions_and_cannot_relink_a_forward(capture_context):
    source = register(capture_context, FEED)
    collection = register(capture_context, COLLECTION, Role.COLLECTION)
    first = event(message=101, position=12, grouped_id=71)
    middle = event(message=102, position=13, grouped_id=71, text=None)
    last = event(message=103, position=14, grouped_id=71)
    chosen = event(COLLECTION, message=201, forwarded=True, original=MessageKey(FEED.id, 102))
    comment = event(COLLECTION, message=202, position=13, kind=EventKind.REPLY, reply_to=201)
    assert apply(capture_context, source, FEED, (first, middle), VerifiedRange(10, 14)).accepted == 0
    assert apply(capture_context, source, FEED, (first, middle), VerifiedRange(10, 14), closed_albums={71}).accepted == 1
    assert apply(capture_context, source, FEED, (last,), VerifiedRange(13, 14), closed_albums={71}).accepted == 1
    assert apply(capture_context, collection, COLLECTION, (chosen, comment)).accepted == 2
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramObservation).where(TelegramObservation.message_id == 201)).one().original_capture_id
    deleted = event(message=102, position=16, kind=EventKind.DELETE)
    assert apply(capture_context, source, FEED, (deleted,), VerifiedRange(14, 16)).accepted == 0
    assert apply(capture_context, source, FEED, (first, last), VerifiedRange(10, 16), closed_albums={71}).accepted == 0
    assert apply(capture_context, collection, COLLECTION, (chosen,)).repeats == 1
    with Session(capture_context[2]) as db:
        assert db.scalars(select(TelegramAlbumPart)).all() == []
        assert db.scalars(select(Document.external_key).order_by(Document.external_key)).all() == [
            "telegram:201", "telegram:202",
        ]
        assert db.scalars(select(TelegramObservation.intent)).all() == ["comment"]
        assert db.scalars(select(PublicationDeletionReceipt.grouped_ids)).one() == [71]
    new_selection = event(COLLECTION, message=203, position=16, forwarded=True, original=MessageKey(FEED.id, 102))
    assert apply(capture_context, collection, COLLECTION, (new_selection,)).accepted == 1
    with Session(capture_context[2]) as db:
        new_link = db.scalars(select(TelegramObservation).where(TelegramObservation.message_id == 203)).one()
        assert new_link.original_source_id is None and new_link.original_capture_id is None
        assert new_link.original_peer_id is None and new_link.original_message_id is None


@pytest.mark.parametrize("delete_first", [False, True])
def test_deletion_before_album_materialization_records_the_group(capture_context, delete_first):
    source = register(capture_context, FEED)
    first = event(message=101, position=12, grouped_id=71)
    deleted_member = event(message=102, position=14, grouped_id=71)
    deletion = event(message=102, position=15, kind=EventKind.DELETE)
    if delete_first:
        assert apply(capture_context, source, FEED, (deletion,)).accepted == 0
    outcome = apply(capture_context, source, FEED, (first, deleted_member, deletion),
                    VerifiedRange(10, 15), closed_albums={71})
    assert outcome.accepted == 0 and outcome.coverage and outcome.coverage.through == 15
    assert apply(capture_context, source, FEED, (first,), VerifiedRange(10, 15), closed_albums={71}).accepted == 0
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Document)).all() == []
        groups = list(db.scalars(select(PublicationDeletionReceipt.grouped_ids).order_by(PublicationDeletionReceipt.epoch)))
        assert groups == ([[], [71]] if delete_first else [[71]])


def test_ambiguous_album_membership_does_not_undo_a_confirmed_deletion(capture_context):
    source = register(capture_context, FEED)
    first = event(message=101, position=12, grouped_id=71)
    conflicting = event(message=101, position=12, grouped_id=72)
    deletion = event(message=101, position=15, kind=EventKind.DELETE)
    with pytest.raises(reader.CoverageChanged, match="conflicting album identities"):
        apply(capture_context, source, FEED, (first, conflicting, deletion), VerifiedRange(10, 15), closed_albums={71, 72})
    journal = journal_for(capture_context, source[0])
    assert journal.snapshot().deletions[0].grouped_ids == ()
    assert apply(capture_context, source, FEED, (first,), VerifiedRange(10, 15), closed_albums={71}).accepted == 0
    assert [entry.grouped_ids for entry in journal.snapshot().deletions] == [(), (71,)]


def test_deletion_cannot_attach_an_existing_standalone_post_to_another_album(capture_context):
    source = register(capture_context, FEED)
    original = event(message=101, position=12)
    neighbor = event(message=201, position=14, grouped_id=71)
    assert apply(capture_context, source, FEED, (original, neighbor), VerifiedRange(10, 15), closed_albums={71}).accepted == 2
    wrong_album = event(message=101, position=16, kind=EventKind.DELETE, grouped_id=71)
    assert apply(capture_context, source, FEED, (wrong_album,)).accepted == 0
    incorrect_replay = event(message=101, position=17, grouped_id=71)
    assert apply(capture_context, source, FEED, (incorrect_replay,), VerifiedRange(16, 17), closed_albums={71}).accepted == 0
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Document.external_key)).all() == ["telegram:album:71"]
        receipt = db.scalars(select(PublicationDeletionReceipt)).one()
        assert receipt.standalone and receipt.grouped_ids == []


def test_deletion_preserves_an_independent_reply_in_the_same_pending_group(capture_context):
    source = register(capture_context, COLLECTION)
    native = event(COLLECTION, message=101, position=12, grouped_id=71)
    reply = event(COLLECTION, message=105, position=14, grouped_id=71, kind=EventKind.REPLY, reply_to=100)
    assert apply(capture_context, source, COLLECTION, (native, reply), VerifiedRange(10, 14)).accepted == 0
    deletion = event(COLLECTION, message=101, position=15, kind=EventKind.DELETE)
    settled = apply(capture_context, source, COLLECTION, (deletion, reply),
                    VerifiedRange(10, 15), closed_albums={71})
    assert settled.accepted == 1 and settled.coverage and settled.coverage.through == 15
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Document.external_key)).all() == ["telegram:105"]
        assert db.scalars(select(TelegramAlbumPart.intent)).all() == ["comment"]


def test_parallel_deletions_across_source_scopes_create_one_receipt(capture_context):
    first = register(capture_context, COLLECTION)
    second = register(capture_context, COLLECTION, Role.COLLECTION, topic_id=41)
    item = event(COLLECTION, message=101, position=14, topic_id=41)
    for source in (first, second):
        assert apply(capture_context, source, COLLECTION, (item,)).accepted == 1
    deletion = event(COLLECTION, message=101, position=15, kind=EventKind.DELETE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda source: apply(capture_context, source, COLLECTION, (deletion,)), (first, second)))
    assert [outcome.accepted for outcome in outcomes] == [0, 0]
    assert len(journal_for(capture_context, first[0]).snapshot().deletions) == 1
    with Session(capture_context[2]) as db:
        assert len(db.scalars(select(PublicationDeletionReceipt)).all()) == 1
        assert db.scalars(select(Document)).all() == []


def test_mixed_postgres_receipts_verify_against_their_exact_journal_epochs(capture_context):
    source = register(capture_context, FEED)
    client, headers, engine, _ = capture_context
    assert apply(capture_context, source, FEED, (event(kind=EventKind.DELETE),)).accepted == 0
    revoked = client.post(f"/sources/{source[1]}/revoke", headers=headers)
    assert revoked.status_code == 200 and revoked.json()["epoch"] == 2
    with Session(engine) as db:
        _, snapshot = checked_journal(db, client.app.state.settings.revocations, source[0])
    assert snapshot.deletions[0].epoch == 1 and snapshot.entries[0].epoch == 2
    journal = journal_for(capture_context, source[0])
    assert journal.snapshot(minimum_epoch=2).epoch == 2
    altered = journal.path.with_name("altered-journal.sqlite3")
    copyfile(journal.path, altered)
    with closing(sqlite3.connect(altered)) as conn, conn:
        conn.execute("DROP TRIGGER publication_deletions_no_update")
        conn.execute("UPDATE publication_deletions SET message_id = 202")
    with Session(engine) as db, pytest.raises(JournalUnavailable, match="recorded publication deletions"):
        checked_journal(db, JournalConfig(altered, journal.journal_id), source[0])
