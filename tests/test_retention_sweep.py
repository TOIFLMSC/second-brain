from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker
from test_analysis import BODY, FixtureProvider, enqueue, process, seed_projects, stored_idea
from test_capture import send
from test_decisions import new_project, publish, refusal
from test_inbox import fixture_admin
from test_linked_pdf import fixture_pdf, pdf_fetcher, pdf_response
from test_ocr_analysis import CAPTION, OCRFixture, OCRProvider, ocr_runtime, step, upload_ocr
from test_personal_delivery import prepared, queue
from test_reader import COLLECTION, FEED, apply, event, register
from test_retention import approved, rules
from test_revocation import stored_reference

from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.capture_models import Capture, Job, RetiredDelivery, RetiredPosition, Revision
from second_brain.db import Owner
from second_brain.decision_models import DecisionDetail, ProposalContent
from second_brain.jobs import claim
from second_brain.retention_sweep import sweep_local
from second_brain.source_access import lock_source
from second_brain.telegram.bot_models import PersonalBotDelivery
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.models import TelegramAlbumPart
from second_brain.telegram.normalize import EventKind, MessageKey, Role
from second_brain.worker import prepare

linked_scenario = prepared


def age(context, *, source_id=None, source_order=None):
    operation = update(Revision).values(observed_at=datetime.now(UTC) - timedelta(minutes=5))
    if source_id is not None:
        operation = operation.where(Revision.source_id == source_id)
    if source_order is not None:
        operation = operation.where(Revision.source_order == source_order)
    admin = fixture_admin(context)
    try:
        with admin.begin() as conn:
            conn.execute(operation)
    finally:
        admin.dispose()


def run_sweep(context):
    admin = fixture_admin(context)
    try:
        with Session(admin) as db:
            workspace_id = db.scalars(select(Owner.workspace_id)).one()
        return sweep_local(sessionmaker(admin), context[0].app.state.settings.revocations, workspace_id)
    finally:
        admin.dispose()


def test_sweep_removes_an_edition_and_its_receipt_but_preserves_a_fresh_successor(decision_context):
    client, headers, engine, _ = decision_context
    project = new_project(decision_context)
    first = publish(decision_context, project)
    old = stored_reference(decision_context)
    expired = client.post("/decisions", json=refusal(first), headers=headers)
    assert expired.status_code == 201
    second = publish(decision_context, project, idea_id=first["idea_id"], source_order=2)
    retained = client.post("/decisions", json=refusal(second), headers=headers)
    assert retained.status_code == 201
    age(decision_context, source_order=1)
    assert run_sweep(decision_context) == (0, 0)
    approved(decision_context, rules(manual_capture_seconds=60))
    assert run_sweep(decision_context) == (1, 0)
    assert run_sweep(decision_context) == (0, 0)

    with Session(engine) as db:
        fresh = db.scalars(select(Revision)).one()
        assert fresh.source_order == 2 and fresh.observed_predecessor_id is None
        assert db.scalars(select(Capture.revision_id)).one() == fresh.id
        assert db.scalars(select(Job.revision_id)).one() == fresh.id
        assert db.scalars(select(ProposalContent.revision_id)).one() == fresh.id
        assert db.scalars(select(DecisionDetail.version)).one() == 2
        assert db.scalars(select(RetiredPosition.source_order)).one() == 1
        assert len(db.scalars(select(RetiredDelivery.delivery_digest)).one()) == 64
        with pytest.raises(ProgrammingError, match="permission denied"):
            db.execute(delete(RetiredPosition))
    assert client.get(f"/evidence/{old.scope.source_id}/{old.revision_id}").status_code == 404
    assert client.get(f"/decisions/{expired.json()['id']}").json()["reason"] is None
    assert client.get(f"/decisions/{retained.json()['id']}").json()["evidence_status"] == "available"
    assert send(decision_context, delivery_key="new-delivery-for-old", source_order=1).status_code == 403
    assert send(decision_context, delivery_key="delivery-1", external_key="different-document").status_code == 403


def test_sweep_advances_telegram_past_a_lost_lease_and_prevents_old_preview(capture_context):
    client, _, engine, _ = capture_context
    binding = register(capture_context, FEED)
    old = event()
    assert apply(capture_context, binding, FEED, (old,), VerifiedRange(10, 12)).accepted == 1
    with Session(engine) as db, db.begin():
        lease = claim(db, now=datetime.now(UTC))
    assert lease is not None and lease.source_id == binding[1]
    age(capture_context, source_id=binding[1])
    approved(capture_context, rules(telegram_text_seconds=60))
    with Session(engine) as lock, lock.begin():
        lock_source(lock, binding[0], binding[1])
        assert run_sweep(capture_context) == (0, 1)
    assert run_sweep(capture_context) == (1, 0)
    prepare(sessionmaker(engine), lease, client.app.state.settings.revocations)
    fresh = event(message=103, position=14, text="New synthetic post")
    result = apply(capture_context, binding, FEED, (old, fresh), VerifiedRange(10, 14))
    assert result.coverage.through == 14 and result.repeats == 1 and result.accepted == 1
    preview = client.get(f"/sources/{binding[1]}/preview").json()["items"]
    assert [item["body"] for item in preview] == [fresh.text]


def test_sweep_removes_original_without_erasing_independent_collection_comment(capture_context):
    _, _, engine, _ = capture_context
    original = register(capture_context, FEED)
    collection = register(capture_context, COLLECTION, Role.COLLECTION, topic_id=4)
    assert apply(capture_context, original, FEED, (event(),)).accepted == 1
    forward = event(
        COLLECTION, message=201, topic_id=4, forwarded=True,
        original=MessageKey(FEED.id, 101), text="Synthetic forwarded text",
    )
    comment = event(
        COLLECTION, message=202, position=13, topic_id=4, kind=EventKind.REPLY,
        reply_to=201, text="Independent synthetic comment",
    )
    assert apply(capture_context, collection, COLLECTION, (forward, comment)).accepted == 2
    age(capture_context, source_id=original[1])
    approved(capture_context, rules(telegram_text_seconds=60))
    assert run_sweep(capture_context) == (1, 0)
    with Session(engine) as db:
        rows = db.execute(select(Revision.source_id, Revision.body)).all()
        assert {tuple(row) for row in rows} == {(collection[1], None), (collection[1], comment.text)}


def test_sweep_does_not_promote_a_late_older_observation(capture_context):
    client, _, engine, _ = capture_context
    assert send(capture_context, source_order=2, delivery_key="later-version").status_code == 201
    age(capture_context, source_order=2)
    assert send(capture_context, source_order=1, delivery_key="late-ingest").status_code == 201
    approved(capture_context, rules(manual_capture_seconds=60))
    assert client.get("/inbox").json()["items"] == []
    assert run_sweep(capture_context) == (1, 0)
    assert client.get("/inbox").json()["items"] == []
    with Session(engine) as db:
        assert db.scalars(select(Revision.source_order)).one() == 1


def test_retired_intervening_edition_preserves_a_b_a_transition(capture_context):
    _, _, engine, _ = capture_context
    assert send(capture_context, source_order=2, delivery_key="middle", note="B").status_code == 201
    age(capture_context, source_order=2)
    assert send(capture_context, source_order=1, delivery_key="late", note="A").status_code == 201
    approved(capture_context, rules(manual_capture_seconds=60))
    assert run_sweep(capture_context) == (1, 0)
    newest = send(capture_context, source_order=3, delivery_key="returned", note="A")
    assert newest.status_code == 201 and newest.json()["status"] == "accepted"
    with Session(engine) as db:
        orders = db.scalars(select(Revision.source_order).join(Job, Job.revision_id == Revision.id)).all()
        assert sorted(orders) == [1, 3]


def test_expired_photo_with_live_caption_does_not_abort_verified_replay(capture_context):
    binding = register(capture_context, FEED)
    old = event(photo_id=7001, text="Retained synthetic caption")
    assert apply(capture_context, binding, FEED, (old,), VerifiedRange(10, 12)).accepted == 1
    age(capture_context, source_id=binding[1])
    approved(capture_context, rules(derived_seconds=1800))
    assert run_sweep(capture_context) == (0, 0)
    fresh = event(message=103, position=14, text="New synthetic post")
    result = apply(capture_context, binding, FEED, (old, fresh), VerifiedRange(10, 14))
    assert result.coverage.through == 14 and result.repeats == 1 and result.accepted == 1


def test_sweep_removes_uncited_media_output_but_keeps_origin(capture_context):
    client, _, engine, _ = capture_context
    seed_projects(capture_context)
    capture_id = enqueue(capture_context, body=f"{BODY} https://docs.example.test/report")
    provider = FixtureProvider()
    assert process(capture_context, provider, fetcher=pdf_fetcher(lambda _: pdf_response(fixture_pdf(BODY))))
    assert len(provider.calls[0].documents) == 1
    idea = stored_idea(capture_context)
    age(capture_context)
    approved(capture_context, rules(derived_seconds=1800))
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db:
        assert db.scalar(select(ProposalContent.version)) is None
        assert db.scalars(select(Revision.body)).one().startswith(BODY)
    assert client.get(f"/ideas/{idea}").status_code == 404
    assert client.get(f"/inbox/captures/{capture_id}").status_code == 200


def test_sweep_makes_waiting_bot_delivery_unavailable(linked_scenario):
    client, _, engine, *_ = linked_scenario
    queued = queue(linked_scenario)
    age(linked_scenario)
    approved(linked_scenario, rules())
    assert run_sweep(linked_scenario) == (0, 0)
    with Session(engine) as db:
        row = db.get(PersonalBotDelivery, UUID(queued["id"]))
        assert row.state == "unavailable" and row.attempted_at is None
    assert client.get(f"/ideas/{linked_scenario[5]['idea_id']}").status_code == 404


def test_sweep_clears_ocr_and_its_proposal_before_removing_evidence(capture_context):
    client, _, engine, _ = capture_context
    seed_projects(capture_context)
    capture = enqueue(capture_context, body=CAPTION)
    client.app.state.ocr_engine = OCRFixture()
    path, _ = upload_ocr(capture_context, capture)
    assert step(capture_context)
    assert step(capture_context, ocr_runtime(capture_context, OCRProvider()))
    idea = stored_idea(capture_context)
    age(capture_context)
    approved(capture_context, rules(derived_seconds=1800))
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db:
        assert db.scalar(select(OCRSnapshot.version)) is None
        assert db.scalar(select(ProposalContent.version)) is None
        assert db.scalars(select(Revision.body)).one() == CAPTION
    assert client.get(path).status_code == 404
    assert client.get(f"/ideas/{idea}").status_code == 404


@pytest.mark.parametrize("sweep_first", [False, True])
def test_late_album_part_does_not_restore_retired_caption(capture_context, sweep_first):
    client, _, engine, _ = capture_context
    binding = register(capture_context, FEED)
    old = event(grouped_id=71, text="Old synthetic caption", photo_id=7001)
    assert apply(capture_context, binding, FEED, (old,), VerifiedRange(10, 12), closed_albums={71}).accepted == 1
    age(capture_context, source_id=binding[1])
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(TelegramAlbumPart).values(observed_at=datetime.now(UTC) - timedelta(minutes=5)))
    finally:
        admin.dispose()
    approved(capture_context, rules(telegram_text_seconds=60))
    assert client.get(f"/sources/{binding[1]}/preview").json()["items"] == []
    if sweep_first:
        assert run_sweep(capture_context) == (1, 0)
    fresh = event(message=103, position=14, grouped_id=71, text="Fresh synthetic caption")
    result = apply(capture_context, binding, FEED, (old, fresh), VerifiedRange(10, 14), closed_albums={71})
    assert result.coverage.through == 14 and result.accepted == 1
    assert run_sweep(capture_context) == (0 if sweep_first else 1, 0)
    with Session(engine) as db:
        latest = db.scalars(select(Revision)).one()
        assert latest.source_order == 2 and latest.body == fresh.text
        parts = db.scalars(select(TelegramAlbumPart).order_by(TelegramAlbumPart.message_id)).all()
        assert [(part.message_id, part.body, part.photo_id) for part in parts] == [
            (101, None, None), (103, fresh.text, None),
        ]
    assert [row["body"] for row in client.get(f"/sources/{binding[1]}/preview").json()["items"]] == [fresh.text]
