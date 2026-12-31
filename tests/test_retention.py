import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_analysis import BODY, FixtureProvider, enqueue, process, seed_projects, stored_idea
from test_capture import send
from test_decisions import new_project, publish, refusal
from test_inbox import fixture_admin
from test_linked_pdf import fixture_pdf, pdf_fetcher, pdf_response
from test_personal_delivery import drain, prepared, queue
from test_reader import FEED, apply, event, register
from test_revocation import stored_reference

from second_brain.capture_models import Grant, Job, Revision
from second_brain.db import Owner
from second_brain.decision_models import ProposalContent, ProposalDocument
from second_brain.jobs import claim
from second_brain.retention import approve, load_rules
from second_brain.retention_policy import RetentionConflict, RetentionRules, deadline
from second_brain.revocation_journal import Journal, JournalUnavailable
from second_brain.telegram import delivery
from second_brain.telegram.bot_models import PersonalBotDelivery
from second_brain.telegram.coverage import VerifiedRange

linked_scenario = prepared


def rules(**changes):
    return RetentionRules.model_validate({
        "telegram_text_seconds": 3600, "manual_capture_seconds": 3600,
        "media_seconds": 120, "derived_seconds": 60, "operational_seconds": 7200, **changes,
    })


def approved(context, policy, *, version=0):
    client = context[0]
    admin = fixture_admin(context)
    try:
        with Session(admin) as db, db.begin():
            return approve(
                db, client.app.state.settings.revocations, db.scalars(select(Owner.workspace_id)).one(),
                policy, expected_version=version, now=datetime.now(UTC),
            )
    finally:
        admin.dispose()


def age_revisions(context, age):
    admin = fixture_admin(context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Revision).values(observed_at=datetime.now(UTC) - age))
    finally:
        admin.dispose()


def test_policy_is_immutable_and_extension_does_not_renew_old_evidence(tmp_path):
    now = datetime(2026, 12, 12, tzinfo=UTC)
    journal = Journal.initialize(tmp_path / "retention.sqlite", uuid4())
    first = journal.approve_retention(rules(), expected_version=0, now=now)
    revoked = journal.record(uuid4(), now=now)
    next_at = now + timedelta(minutes=5)
    next_rules = rules(derived_seconds=720)
    second = journal.approve_retention(next_rules, expected_version=first.version, now=next_at)
    assert second.epoch == revoked.epoch + 1
    assert journal.approve_retention(next_rules, expected_version=first.version, now=next_at) == second
    with pytest.raises(RetentionConflict):
        journal.approve_retention(rules(), expected_version=first.version, now=next_at)
    with pytest.raises(JournalUnavailable), journal.guard_epoch(first.epoch):
        pytest.fail("stale epoch accepted")
    approvals = journal.snapshot().retention
    assert approvals == (first, second)
    assert deadline(approvals, now, "manual", "derived") == now + timedelta(seconds=60)
    assert deadline(approvals, next_at, "manual", "derived") == next_at + timedelta(seconds=720)
    with sqlite3.connect(tmp_path / "retention.sqlite") as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("DELETE FROM retention_approvals")


def test_policy_file_rejects_duplicate_values(tmp_path):
    path = tmp_path / "policy.json"
    body = rules().model_dump_json()
    path.write_text(body[:1] + '"telegram_text_seconds":10,' + body[1:], encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        load_rules(path)


def test_expired_proposal_reveals_its_retained_capture_before_paging(decision_context):
    client, headers, _, _ = decision_context
    proposal = publish(decision_context, new_project(decision_context))
    saved = client.post("/decisions", json=refusal(proposal), headers=headers)
    assert saved.status_code == 201
    ref = stored_reference(decision_context)
    evidence_url = f"/evidence/{ref.scope.source_id}/{ref.revision_id}"
    age_revisions(decision_context, timedelta(minutes=5))
    first = approved(decision_context, rules())
    assert client.get(f"/ideas/{proposal['idea_id']}", params={"version": 1}).status_code == 404
    receipt = client.get(f"/decisions/{saved.json()['id']}").json()
    assert receipt["evidence_status"] == "unavailable" and receipt["reason"] is None
    items = client.get("/inbox", params={"limit": 1}).json()["items"]
    assert [(item["kind"], item["revision_id"]) for item in items] == [("capture", str(ref.revision_id))]
    as_of = datetime.now(UTC).isoformat()
    assert client.get(evidence_url, params={"as_of": as_of}).status_code == 200
    approved(decision_context, rules(manual_capture_seconds=15), version=first.version)
    assert client.get(evidence_url, params={"as_of": as_of}).status_code == 404
    assert client.get(f"/inbox/captures/{items[0]['id']}").status_code == 404
    assert client.get("/inbox").json()["items"] == []


def test_first_observation_controls_expiry_across_grants_and_jobs(capture_context):
    client, _, engine, _ = capture_context
    assert send(capture_context).status_code == 201
    ref = stored_reference(capture_context)
    age_revisions(capture_context, timedelta(minutes=10))
    grant_id = uuid4()
    now = datetime.now(UTC)
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            db.add(Grant(
                workspace_id=ref.scope.workspace_id, source_id=ref.scope.source_id, id=grant_id,
                mode="analyze", starts_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=1),
            ))
    finally:
        admin.dispose()
    changed = {"policy_ref": str(grant_id), "delivery_key": "existing-position-new-grant"}
    assert send(capture_context, **changed).status_code == 201
    assert send(capture_context, external_key="fresh", delivery_key="fresh").status_code == 201
    approved(capture_context, rules(manual_capture_seconds=60))
    assert send(capture_context, **changed).status_code == 403
    assert send(capture_context, **(changed | {"delivery_key": "same-position"})).status_code == 403
    assert send(capture_context).status_code == 403
    journal = client.app.state.settings.revocations.open(ref.scope.workspace_id)
    with Session(engine) as db, db.begin():
        lease = claim(db, snapshot=journal.snapshot(), now=datetime.now(UTC))
        assert lease is not None
        fresh = db.scalar(select(Revision.id).where(Revision.document_id != (
            select(Revision.document_id).where(Revision.id == ref.revision_id).scalar_subquery()
        )))
        assert lease.revision_id == fresh
        assert claim(db, snapshot=journal.snapshot(), now=datetime.now(UTC)) is None
        assert len(db.scalars(select(Job).where(Job.state == "ready")).all()) == 2
    assert len(client.get("/inbox").json()["items"]) == 1


def test_bot_expiry_after_render_prevents_transport(linked_scenario, monkeypatch):
    prepared = linked_scenario
    queue(prepared)
    client, _, engine, workspace, *_ = prepared
    now = datetime.now(UTC)
    expired_at = now + timedelta(minutes=2)
    approval = approved(prepared, rules())
    original = delivery.render_card

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return expired_at.astimezone(tz)

    def render(*args):
        monkeypatch.setattr(delivery, "datetime", FrozenClock)
        return original(*args)

    monkeypatch.setattr(delivery, "render_card", render)
    drain(prepared, lambda *_: pytest.fail("expired evidence reached the transport"))
    with Session(engine) as db:
        row = db.scalars(select(PersonalBotDelivery)).one()
        assert row.state == "unavailable" and row.attempted_at is None
    assert client.app.state.settings.revocations.open(workspace).snapshot().epoch == approval.epoch


def test_telegram_replay_of_expired_post_preserves_fresh_post_and_coverage(capture_context):
    client, _, engine, _ = capture_context
    binding = register(capture_context, FEED)
    old = event()
    assert apply(capture_context, binding, FEED, (old,), VerifiedRange(10, 12)).accepted == 1
    age_revisions(capture_context, timedelta(minutes=5))
    approved(capture_context, rules(telegram_text_seconds=60))
    fresh = event(message=103, position=14, text="New synthetic post")
    result = apply(capture_context, binding, FEED, (old, fresh), VerifiedRange(10, 14))
    assert result.coverage.through == 14 and result.repeats == 1 and result.accepted == 1
    assert len(client.get("/inbox").json()["items"]) == 1
    assert [item["body"] for item in client.get(f"/sources/{binding[1]}/preview").json()["items"]] == [fresh.text]
    with Session(engine) as db:
        assert len(db.scalars(select(Revision.id)).all()) == 2


def test_uncited_pdf_limits_proposal_but_not_source_text(capture_context):
    client, _, engine, _ = capture_context
    seed_projects(capture_context)
    capture_id = enqueue(capture_context, body=f"{BODY} https://docs.example.test/report")
    provider = FixtureProvider()
    fetcher = pdf_fetcher(lambda _: pdf_response(fixture_pdf(BODY)))
    assert process(capture_context, provider, fetcher=fetcher)
    assert len(provider.calls[0].documents) == 1
    idea = stored_idea(capture_context)
    with Session(engine) as db:
        assert db.scalars(select(ProposalContent.media_input)).one() is True
        assert db.scalar(select(ProposalDocument.ordinal)) is None
    assert client.get(f"/ideas/{idea}").status_code == 200
    age_revisions(capture_context, timedelta(minutes=5))
    approved(capture_context, rules(derived_seconds=1800))
    assert client.get(f"/ideas/{idea}").status_code == 404
    assert client.get(f"/inbox/captures/{capture_id}").status_code == 200
