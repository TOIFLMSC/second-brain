import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker
from telethon import types
from test_album_verification import AlbumRpc, channel_messages
from test_decisions import new_project
from test_inbox import fixture_admin
from test_pilot_intake import PRIVATE_INVITE, TOPIC, PrivatePointRpc, permitted, private_approval
from test_preflight import selection_for
from test_retention import approved, rules
from test_sources import grant, register, sources

from second_brain import pilot_import
from second_brain.capture_models import Cursor, Grant, Job, PilotSourceGrant, Revision
from second_brain.captures import Envelope, capture
from second_brain.db import ProjectSnapshot
from second_brain.pilot_approval import PilotApproval, source_scope
from second_brain.pilot_grant import PilotGrantUnavailable, issue_grant
from second_brain.policy import CaptureScope
from second_brain.preflight import bound_source_scope
from second_brain.projects import project_digest
from second_brain.revocation_journal import Journal, JournalUnavailable
from second_brain.source_access import PilotIntake, load_grant
from second_brain.sources import insert_source
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.models import TelegramBinding, TelegramObservation, TelegramPilotMessage
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Peer, PeerKind, Role
from second_brain.telegram.passive import admitted_targets
from second_brain.telegram.pilot_intake import (
    PilotIntakeUnavailable,
    read_approved_posts,
    store_approved_posts,
)
from second_brain.telegram.reader import ReadBatch, read_batch

directory_fixture = sources


@pytest.fixture
def pilot_setup(capture_context, directory_fixture):
    client, _, engine, _ = capture_context
    registered = register(directory_fixture)
    project_id = UUID(new_project(capture_context))
    policy = approved(capture_context, rules())
    config = client.app.state.settings.revocations
    now = datetime.now(UTC)
    end = now + timedelta(days=15)
    with Session(engine) as db:
        binding = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == UUID(registered["id"]))).one()
        selection = selection_for(
            binding.workspace_id, source_id=binding.source_id, policy_ref=binding.policy_ref,
            generation=binding.generation, peer_id=binding.peer_id,
        )
        project = db.get(ProjectSnapshot, (selection.workspace_id, project_id, 1))
        approval = PilotApproval.model_validate({
            "selection": selection, "journal_id": config.open(selection.workspace_id).journal_id,
            "source_scope": source_scope(binding, now, end), "reader_user_id": binding.owner_id,
            "message_ids": [101, 105], "consent_reference": "synthetic-consent", "project_id": project_id,
            "project_revision": 1, "project_digest": project_digest(project),
            "retention_version": policy.version, "retention_digest": policy.rules.digest,
            "sweep_interval_seconds": 600, "encrypted_storage_reference": "synthetic-encryption",
            "budget": {"provider": "openai", "model": "fixture-openai", "daily_token_limit": 30000,
                       "currency": "USD", "daily_minor_units": 100, "accounting_reference": "synthetic-billing"},
            "approved_at": now, "expires_at": end,
        })
    return selection, approval, config


def activate(context, pilot_setup):
    selection, approval, config = pilot_setup
    admin = fixture_admin(context)
    try:
        with Session(admin) as db, db.begin():
            return issue_grant(db, config, selection, approval)
    finally:
        admin.dispose()


def test_pilot_grant_is_maintenance_only_and_retries_the_same_approval(capture_context, pilot_setup):
    _, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    key = selection.workspace_id, selection.source_id
    with Session(engine) as db:
        with pytest.raises(ProgrammingError):
            issue_grant(db, config, selection, approval)
        db.rollback()
        assert db.get(Grant, (*key, selection.policy_ref)).mode == "deny"
        assert db.get(PilotSourceGrant, key) is None
    assert activate(capture_context, pilot_setup)
    assert not activate(capture_context, pilot_setup)
    with Session(engine) as db:
        issued = db.get(PilotSourceGrant, key)
        assert issued.approval_digest == approval.digest and issued.message_ids == [101, 105]
        ordinary = db.get(Grant, (*key, selection.policy_ref))
        assert ordinary.mode == "deny" and ordinary.expires_at == approval.expires_at
    with pytest.raises(IntegrityError):
        grant(capture_context, str(selection.source_id), "analyze")


def test_private_pilot_imports_one_topic_and_keeps_reply_links_local(capture_context, pilot_setup):
    client, headers, engine, _ = capture_context
    previous, template, config = pilot_setup
    workspace = previous.workspace_id
    peer = Peer(97007, "", PeerKind.SUPERGROUP, public=False, forum=True)
    with Session(engine) as db, db.begin():
        source_id = insert_source(db, workspace, ResolvedSource(peer, "Synthetic private forum", (Role.COLLECTION,)),
                                  Role.COLLECTION, TOPIC, [])
        binding = db.get(TelegramBinding, (workspace, source_id))
        selection = previous.model_copy(update={"source_id": source_id, "policy_ref": binding.policy_ref,
                                                "peer_id": binding.peer_id, "generation": binding.generation})
        registered_at = binding.since
    approval = private_approval(template).model_copy(update={"selection": selection, "message_ids": (101, 105, 107)})
    assert activate(capture_context, (selection, approval, config))
    assert not activate(capture_context, (selection, approval, config))
    at = registered_at.replace(microsecond=0) - timedelta(days=1)
    one = types.Message(101, types.PeerChannel(peer.id), at, "Synthetic forward", fwd_from=types.MessageFwdHeader(at), grouped_id=701,
                        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC))
    two = types.Message(105, types.PeerChannel(peer.id), at + timedelta(minutes=5), "Synthetic reply", from_id=types.PeerUser(917),
                        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=101, reply_to_top_id=TOPIC))
    three = types.Message(107, types.PeerChannel(peer.id), at + timedelta(minutes=6), "Synthetic regular post",
                          reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC))
    transport = PrivatePointRpc(approval, [one, two, three])
    points = asyncio.run(read_approved_posts(MtprotoDirectory(transport, approval.reader_user_id), approval,
                                             permitted, PRIVATE_INVITE))
    factory = sessionmaker(engine)

    def interrupt():
        raise RuntimeError("Synthetic failure before commit")

    with pytest.raises(RuntimeError, match="Synthetic failure before commit"):
        store_approved_posts(factory, config, approval, points, before_commit=interrupt)
    with factory() as db:
        assert db.scalars(select(TelegramPilotMessage)).all() == []

    first = store_approved_posts(factory, config, approval, points)
    admin = fixture_admin(capture_context)
    try:
        # A capture imported before migration 039 has no grouping row.
        with Session(admin) as db, db.begin():
            db.execute(delete(TelegramPilotMessage).where(
                TelegramPilotMessage.workspace_id == workspace, TelegramPilotMessage.source_id == source_id,
                TelegramPilotMessage.capture_id == first[0][0].capture_id,
            ))
    finally:
        admin.dispose()
    second = store_approved_posts(factory, config, approval, points)
    repeated = store_approved_posts(factory, config, approval, points)
    assert all(receipt.status == "accepted" and not duplicate for receipt, duplicate in first)
    assert second == tuple((receipt, True) for receipt, _ in first)
    assert repeated == second
    assert transport.read_ids == [101, 105, 107]
    with factory() as db:
        scope = CaptureScope(workspace, source_id, selection.policy_ref)
        assert load_grant(db, scope, source_kind="telegram") is None
        assert bound_source_scope(db, selection) == approval.source_scope
        assert admitted_targets(db, client.app.state.settings) == set()
        revisions = db.scalars(select(Revision).where(Revision.source_id == source_id)).all()
        assert len(revisions) == 3 and all(row.local_only and row.telegram_topic_id == TOPIC for row in revisions)
        assert db.scalars(select(Job.id).where(Job.source_id == source_id)).all() == []
        observations = db.scalars(select(TelegramObservation).where(
            TelegramObservation.source_id == source_id,
        ).order_by(TelegramObservation.message_id)).all()
        assert [(row.intent, row.reply_to_message_id) for row in observations] == [("selection", None), ("comment", 101)]
        members = db.scalars(select(TelegramPilotMessage).where(
            TelegramPilotMessage.source_id == source_id,
        ).order_by(TelegramPilotMessage.message_id)).all()
        assert [(row.message_id, row.topic_id, row.intent, row.reply_to_message_id, row.grouped_id) for row in members] == [
            (101, TOPIC, "selection", None, 701), (105, TOPIC, "comment", 101, None), (107, TOPIC, "publication", None, None),
        ]
        assert [row.capture_id for row in members] == [receipt.capture_id for receipt, _ in first]
    assert client.post(f"/sources/{source_id}/revoke", headers=headers).status_code == 200
    with factory() as db:
        assert db.scalars(select(TelegramPilotMessage).where(TelegramPilotMessage.source_id == source_id)).all() == []


@pytest.mark.parametrize("drift", [
    "expiry", "binding", "project", "policy", "deletion", "broad", "readable_sibling", "paused_sibling",
])
def test_changed_or_unapproved_scope_cannot_activate(capture_context, directory_fixture, pilot_setup, drift):
    client, headers, engine, _ = capture_context
    selection, approval, config = pilot_setup
    if drift == "expiry":
        approval = approval.model_copy(update={"expires_at": approval.approved_at})
    elif drift == "binding":
        paused = client.post(f"/sources/{selection.source_id}/pause", headers=headers, json={
            "generation": selection.generation, "paused": True,
        })
        assert paused.status_code == 200
    elif drift == "project":
        new_project(capture_context)
    elif drift == "policy":
        approved(capture_context, rules(operational_seconds=60), version=approval.retention_version)
    elif drift == "deletion":
        journal = config.open(selection.workspace_id)
        journal.record_publication(directory_fixture[2].options.peer.kind, selection.peer_id, 101, (), now=datetime.now(UTC))
    elif drift == "broad":
        grant(capture_context, str(selection.source_id), "analyze")
    else:
        sibling = register(directory_fixture, topic_id="42")
        grant(capture_context, sibling["id"], "reference")
        if drift == "paused_sibling":
            paused = client.post(f"/sources/{sibling['id']}/pause", headers=headers, json={
                "generation": sibling["generation"], "paused": True,
            })
            assert paused.status_code == 200
    with pytest.raises(PilotGrantUnavailable):
        activate(capture_context, (selection, approval, config))
    with Session(engine) as db:
        assert db.get(PilotSourceGrant, (selection.workspace_id, selection.source_id)) is None


def test_pilot_peer_and_other_topic_are_excluded_from_broad_intake(
    capture_context, directory_fixture, pilot_setup, monkeypatch,
):
    client, headers, engine, _ = capture_context
    selection, _, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    sibling = register(directory_fixture, topic_id="42")
    grant(capture_context, sibling["id"], "analyze")
    adapter = directory_fixture[2]
    monkeypatch.setattr(adapter, "resolve", lambda *_: pytest.fail("ordinary content reconciliation reached Telegram"))
    for source_id, generation in ((selection.source_id, selection.generation), (sibling["id"], sibling["generation"])):
        rejected = client.post(f"/sources/{source_id}/coverage", headers=headers, json={"generation": generation})
        assert rejected.status_code == 409
    with Session(engine) as db, db.begin():
        assert admitted_targets(db, client.app.state.settings) == set()
        for source_id, generation in ((selection.source_id, selection.generation), (UUID(sibling["id"]), sibling["generation"])):
            blocked = read_batch(db, selection.workspace_id, source_id, config, ReadBatch(adapter.options.peer, generation, ()))
            assert blocked.stopped == "grant_unavailable"


@pytest.mark.parametrize("changed", ["project", "retention"])
def test_exact_pilot_intake_denies_context_drift_and_preserves_receipt(capture_context, pilot_setup, changed):
    client, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    key = selection.workspace_id, selection.source_id
    approved_post = PilotIntake(101, approval.digest)
    envelope = Envelope.model_validate({
        "source_id": selection.source_id, "policy_ref": selection.policy_ref, "external_key": "telegram:101",
        "delivery_key": "telegram:101:1", "source_order": 1, "occurred_at": datetime.now(UTC),
        "origin": "https://t.me/fixture_forum/101", "operation": "analyze", "note": "Synthetic pilot text",
        "project_id": approval.project_id, "owner_selected": True,
    })
    with Session(engine) as db, db.begin():
        for data, pilot in (
            (envelope, None), (envelope, PilotIntake(101, "0" * 64)),
            (envelope.model_copy(update={"project_id": uuid4()}), approved_post),
            (envelope.model_copy(update={"external_key": "telegram:102"}), PilotIntake(102, approval.digest)),
            (envelope.model_copy(update={"external_key": "telegram:102"}), approved_post),
        ):
            receipt, repeated = capture(db, selection.workspace_id, data, config, source_kind="telegram", pilot=pilot)
            assert receipt.status == "denied" and not repeated
        assert db.scalar(select(Revision.id)) is None
        first, repeated = capture(db, selection.workspace_id, envelope, config, source_kind="telegram", pilot=approved_post)
        assert first.status == "accepted" and not repeated
        with Session(engine) as concurrent:
            assert concurrent.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {
                "key": f"second-brain:retention:{selection.workspace_id}",
            }) is False
        again, repeated = capture(db, selection.workspace_id, envelope, config, source_kind="telegram", pilot=approved_post)
        assert first == again and repeated
        assert db.scalars(select(Job.stage)).one() == "prepare_local"
        cursor = db.get(Cursor, key)
        assert cursor.confirmed_through is None and cursor.transport_through is None and cursor.highest_seen is None
    details = client.get(f"/inbox/captures/{first.capture_id}").json()
    assert details["note"] == "Synthetic pilot text" and details["origin"] == str(envelope.origin)
    journal = config.open(selection.workspace_id)
    journal.record_publication("supergroup", selection.peer_id, 101, (), now=datetime.now(UTC))
    with Session(engine) as db, db.begin():
        assert capture(db, selection.workspace_id, envelope, config, source_kind="telegram", pilot=approved_post)[0].status == "denied"
    if changed == "project":
        new_project(capture_context)
    else:
        approved(capture_context, rules(telegram_text_seconds=7200), version=approval.retention_version)
    with Session(engine) as db, db.begin():
        other = Envelope.model_validate(envelope.model_dump() | {
            "external_key": "telegram:105", "delivery_key": "telegram:105:1", "origin": "https://t.me/fixture_forum/105",
        })
        assert capture(db, selection.workspace_id, other, config, source_kind="telegram",
                       pilot=PilotIntake(105, approval.digest))[0].status == "denied"


def point_messages(approval, *, edit_at=None, second_body="Synthetic second post"):
    return [types.Message(
        message_id, types.PeerChannel(approval.selection.peer_id), date=approval.approved_at,
        message=second_body if message_id == 105 else "Synthetic first post", from_id=types.PeerUser(17),
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=41),
        edit_date=edit_at if message_id == 105 else None,
    ) for message_id in approval.message_ids]


def point_observations(approval, *, edit_at=None, second_body="Synthetic second post", through=80):
    posts = point_messages(approval, edit_at=edit_at, second_body=second_body)
    transport = AlbumRpc(channel_messages(posts, through=through), ids=approval.message_ids)

    async def allowed():
        return True

    return asyncio.run(read_approved_posts(MtprotoDirectory(transport, 17), approval, allowed))


def test_point_snapshots_keep_stable_receipts_and_separate_edits(capture_context, pilot_setup):
    _, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    factory = sessionmaker(engine)
    initial = store_approved_posts(factory, config, approval, point_observations(approval))
    replay = store_approved_posts(factory, config, approval, point_observations(approval, through=90))
    assert [entry[0] for entry in replay] == [entry[0] for entry in initial] and all(entry[1] for entry in replay)

    edit = approval.approved_at + timedelta(days=7)
    changed = point_observations(approval, edit_at=edit, second_body="Synthetic revised post", through=99)
    updated = store_approved_posts(factory, config, approval, changed)
    assert updated[0] == replay[0] and updated[1][0].capture_id != initial[1][0].capture_id and not updated[1][1]
    conflicting = point_observations(approval, edit_at=edit, second_body="Different text for the same edit")
    with pytest.raises(HTTPException) as conflict:
        store_approved_posts(factory, config, approval, conflicting)
    assert conflict.value.status_code == 409
    with factory() as db:
        edits = db.scalars(select(Revision).where(Revision.source_id == selection.source_id)).all()
        assert len(edits) == 3 and sorted(item.source_order for item in edits) == [1, 1, int(edit.timestamp())]
        cursor = db.get(Cursor, (selection.workspace_id, selection.source_id))
        assert cursor.confirmed_through is None and cursor.transport_through is None and cursor.checked_at is None


def test_point_write_rolls_back_if_journal_changes_before_commit(capture_context, pilot_setup, monkeypatch):
    _, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    guard = Journal.guard_epoch

    def after_write(self, epoch):
        self.record_publication("supergroup", selection.peer_id, 105, (), now=datetime.now(UTC))
        return guard(self, epoch)

    monkeypatch.setattr(Journal, "guard_epoch", after_write)
    factory = sessionmaker(engine)
    with pytest.raises(JournalUnavailable):
        store_approved_posts(factory, config, approval, point_observations(approval))
    with factory() as db:
        assert not db.scalars(select(Revision.id)).all() and not db.scalars(select(Job.id)).all()


def test_point_write_rejects_mixed_topic_and_older_observations(capture_context, pilot_setup):
    _, _, engine, _ = capture_context
    _, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    factory = sessionmaker(engine)
    first, second = point_observations(approval)
    for altered in (
        replace(second, topic_id=42), replace(second, occurred_at=approval.source_scope.since - timedelta(seconds=1)),
    ):
        with pytest.raises(PilotIntakeUnavailable, match="pilot_message_changed"):
            store_approved_posts(factory, config, approval, (first, altered))
    with factory() as db:
        assert not db.scalars(select(Revision.id)).all() and not db.scalars(select(Job.id)).all()


@pytest.mark.parametrize("stop", ["before_network", "after_network", "before_commit", "none"])
def test_verified_import_stops_at_each_approval_boundary(capture_context, pilot_setup, monkeypatch, stop):
    client, _, engine, _ = capture_context
    _, approval, _ = pilot_setup
    assert activate(capture_context, pilot_setup)
    journal = client.app.state.settings.revocations.open(approval.selection.workspace_id)
    identity = SimpleNamespace(workspace_id=approval.selection.workspace_id, epoch=journal.snapshot().epoch)
    local = SimpleNamespace(approval=approval, settings=client.app.state.settings, identity=identity)
    opened = closed = False
    after_close_checks = 0
    responses = point_observations(approval)

    @asynccontextmanager
    async def open_reader(*_, permit_reads):
        nonlocal opened, closed
        opened = True
        yield permit_reads
        closed = True

    async def read_only(permit_reads, _, allowed):
        assert await allowed()
        with permit_reads():
            return responses

    def require():
        nonlocal after_close_checks
        if closed:
            after_close_checks += 1
            if after_close_checks == 2:
                with Session(engine) as concurrent:
                    assert concurrent.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {
                        "key": f"second-brain:personal-bot:{approval.selection.workspace_id}:{approval.selection.bot_id}",
                    }) is False
        if stop == "before_network" or (stop == "after_network" and closed) or (
            stop == "before_commit" and after_close_checks == 2
        ):
            raise pilot_import.ProbeUnavailable("Pilot approval changed")

    monkeypatch.setattr(pilot_import, "open_reader", open_reader)
    monkeypatch.setattr(pilot_import, "read_approved_posts", read_only)
    factory = sessionmaker(engine)
    if stop == "none":
        results = asyncio.run(pilot_import.import_approved_posts(local, None, factory, require))
        assert len(results) == 2 and all(receipt.status == "accepted" and not replay for receipt, replay in results)
    else:
        with pytest.raises(pilot_import.ProbeUnavailable):
            asyncio.run(pilot_import.import_approved_posts(local, None, factory, require))
    assert opened is (stop != "before_network")
    with factory() as db:
        assert len(db.scalars(select(Revision.id)).all()) == (2 if stop == "none" else 0)
        assert len(db.scalars(select(Job.id)).all()) == (2 if stop == "none" else 0)


def test_verified_import_checks_journal_at_request_boundary(capture_context, pilot_setup, monkeypatch):
    client, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    journal = config.open(selection.workspace_id)
    identity = SimpleNamespace(workspace_id=selection.workspace_id, epoch=journal.snapshot().epoch)
    local = SimpleNamespace(approval=approval, settings=client.app.state.settings, identity=identity)
    at_request = False

    @asynccontextmanager
    async def open_reader(*_, permit_reads):
        yield permit_reads

    async def read_only(permit_reads, _, allowed):
        nonlocal at_request
        assert await allowed()
        at_request = True
        with permit_reads():
            pytest.fail("Post request reached Telegram after the journal changed")

    def require():
        if at_request:
            journal.record_publication("supergroup", selection.peer_id, 105, (), now=datetime.now(UTC))

    monkeypatch.setattr(pilot_import, "open_reader", open_reader)
    monkeypatch.setattr(pilot_import, "read_approved_posts", read_only)
    with pytest.raises(JournalUnavailable):
        asyncio.run(pilot_import.import_approved_posts(local, None, sessionmaker(engine), require))
