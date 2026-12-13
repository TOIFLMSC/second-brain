import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker
from telethon import types
from test_inbox import fixture_admin
from test_pilot_grant import activate, directory_fixture, pilot_setup
from test_pilot_intake import PRIVATE_INVITE, TOPIC, PrivatePointRpc, permitted, private_approval
from test_retention import approved, rules

from second_brain import telegram_batches
from second_brain.capture_models import Capture
from second_brain.pilot_approval import WebPilotSelection
from second_brain.pilot_grant import PilotGrantUnavailable, issue_grant
from second_brain.sources import insert_source
from second_brain.telegram.batch_models import BatchOperation, BatchVersion
from second_brain.telegram.batch_planning import BatchMessage, form_batches
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Intent, Peer, PeerKind, Role
from second_brain.telegram.pilot_intake import (
    PilotIntakeUnavailable,
    read_approved_posts,
    store_approved_posts,
)

__all__ = ["directory_fixture", "pilot_setup"]


@pytest.fixture
def private_batch(capture_context, pilot_setup, request):
    client, headers, engine, _ = capture_context
    previous, template, config = pilot_setup
    peer = Peer(97007, "", PeerKind.SUPERGROUP, public=False, forum=True)
    with Session(engine) as db, db.begin():
        source_id = insert_source(db, previous.workspace_id, ResolvedSource(peer, "Synthetic forum", (Role.COLLECTION,)),
                                  Role.COLLECTION, TOPIC, [])
        binding = db.get(TelegramBinding, (previous.workspace_id, source_id))
        selection = previous.model_copy(update={
            "source_id": source_id, "policy_ref": binding.policy_ref, "peer_id": binding.peer_id, "generation": binding.generation,
        })
        at = binding.since.replace(microsecond=0) - timedelta(days=1)
    default_ids = (101, 102, 103, 104, 105, 106, 108)
    variant = getattr(request, "param", default_ids)
    message_ids = default_ids if variant in ("paired", "web", "grouping") else variant
    if variant in ("web", "grouping"):
        selection = WebPilotSelection(**selection.model_dump(exclude={"bot_id", "owner_user_id", "chat_id", "link_id"}), mode="web")
    updates = {"selection": selection, "message_ids": message_ids}
    if variant in ("web", "grouping"):
        updates.update({"encrypted_storage_reference": None, "local_storage_reference": "synthetic private runtime directory"})
    if variant == "grouping":
        updates.update({"grouping_only": True, "budget": None})
    approval = private_approval(template).model_copy(update=updates)
    approval = type(approval).model_validate_json(approval.model_dump_json())
    assert activate(capture_context, (selection, approval, config))
    return client, headers, engine, config, approval, at


def telegram_posts(approval, at, *, edit_at=None, edited_message=101, album=False):
    def post(message_id, seconds, *, parent=None, forward=False, group=None, edited=None):
        date = at + timedelta(seconds=seconds)
        return types.Message(
            message_id, types.PeerChannel(approval.selection.peer_id), date,
            f"Synthetic note {message_id}" + (" with an edit" if edited is not None else ""),
            fwd_from=types.MessageFwdHeader(at - timedelta(days=2)) if forward else None,
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=parent or TOPIC,
                                              reply_to_top_id=TOPIC if parent else None),
            grouped_id=group, edit_date=edited,
        )
    rows = [
        post(101, 0, forward=True, group=7001 if album else None, edited=edit_at if edited_message == 101 else None),
        post(102, 0, forward=True, group=7001 if album else None, edited=edit_at if edited_message == 102 else None),
        post(103, 6, forward=True), post(104, 8, forward=True), post(105, 8),
        post(106, 840, parent=102), post(108, 900, parent=106),
    ]
    if 110 in approval.message_ids:
        rows.append(post(110, 1500, parent=101))
    return rows


def import_posts(engine, config, approval, rows):
    wire = PrivatePointRpc(approval, rows)
    points = asyncio.run(read_approved_posts(MtprotoDirectory(wire, approval.reader_user_id), approval, permitted, PRIVATE_INVITE))
    assert wire.read_ids == list(approval.message_ids)
    return store_approved_posts(sessionmaker(engine), config, approval, points)


def visible_batches(client, headers, source):
    listing = client.get("/telegram-batches", headers=headers)
    assert listing.status_code == 200 and listing.headers["Cache-Control"] == "no-store"
    found = {}
    for row in listing.json():
        result = client.get(f"{source}/{row['batch_id']}", headers=headers)
        assert result.status_code == 200, result.text
        data = result.json()
        found[ids(data)] = data
    return found


def ids(view):
    return tuple(message["message_id"] for message in view["messages"])


def address(view):
    return {"batch_id": view["batch_id"], "version": view["version"]}


def preview_command(client, headers, source, draft):
    result = client.post(f"{source}/preview", headers=headers, json=draft)
    assert result.status_code == 200, result.text
    return result.json(), {"id": str(uuid4()), "draft": draft, "fingerprint": result.json()["fingerprint"]}


def test_batch_split_keeps_late_reply_chain_and_history_after_new_reply_and_edit(capture_context, private_batch):
    client, headers, engine, config, initial, at = private_batch
    source = f"/telegram-batches/{initial.selection.source_id}"
    with TestClient(client.app, base_url=str(client.base_url)) as anonymous:
        assert anonymous.get("/telegram-batches").status_code == 401
    assert visible_batches(client, headers, source) == {}
    import_posts(engine, config, initial, telegram_posts(initial, at))
    batches = visible_batches(client, headers, source)
    assert set(batches) == {(101, 102, 106, 108), (103, 104), (105,)}
    first = batches[(101, 102, 106, 108)]
    assert first["split_before"] == [102]
    assert len({message["series_id"] for message in first["messages"]}) == 1
    assert [message["reply_to_message_id"] for message in first["messages"]] == [None, None, 102, 106]
    draft = {"action": "split", "batch": address(first), "before_message_id": 102}
    assert client.post(f"{source}/preview", json=draft).status_code == 403
    preview, command = preview_command(client, headers, source, draft)
    assert ids(preview["first"]) == (101,) and ids(preview["second"]) == (102, 106, 108)
    response = client.post(f"{source}/operations", headers=headers, json=command)
    assert response.status_code == 201, response.text
    receipt = response.json()
    replay = client.post(f"{source}/operations", headers=headers, json=command)
    assert replay.status_code == 200 and replay.json() == receipt
    assert client.get(f"{source}/operations/{command['id']}", headers=headers).json() == receipt
    collided = {**command, "fingerprint": "0" * 64}
    assert client.post(f"{source}/operations", headers=headers, json=collided).status_code == 409
    assert client.get(f"/inbox?project_id={initial.project_id}", headers=headers).json()["items"] == []

    # A new owner approval may add an exact ID within the existing private scope.
    extended = initial.model_copy(update={"message_ids": (*initial.message_ids, 110), "approved_at": datetime.now(UTC)})
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            with pytest.raises(PilotGrantUnavailable):
                issue_grant(db, config, initial.selection, extended)
            wrong = extended.model_copy(update={"reader_user_id": initial.reader_user_id + 1})
            with pytest.raises(PilotGrantUnavailable):
                issue_grant(db, config, initial.selection, wrong, previous_approval=initial)
            assert issue_grant(db, config, initial.selection, extended, previous_approval=initial)
        with Session(admin) as db, db.begin():
            assert not issue_grant(db, config, initial.selection, extended, previous_approval=initial)
    finally:
        admin.dispose()
    with pytest.raises(PilotIntakeUnavailable):
        import_posts(engine, config, initial, telegram_posts(initial, at))

    older, older_uri = receipt["first"], f"{source}/{receipt['first']['batch_id']}"
    gap = visible_batches(client, headers, source)
    _, stale_merge = preview_command(client, headers, source, {
        "action": "merge", "batch": address(gap[(101,)]), "other": address(gap[(103, 104)]),
    })
    edited = telegram_posts(extended, at, edit_at=at + timedelta(hours=5))
    import_posts(engine, config, extended, edited)
    batches = visible_batches(client, headers, source)
    assert set(batches) == {(101, 110), (102, 106, 108), (103, 104), (105,)}
    changed = batches[(101, 110)]
    assert address(changed) == {"batch_id": older["batch_id"], "version": older["version"] + 1}
    assert changed["messages"][0]["text"].endswith("with an edit") and changed["messages"][1]["reply_to_message_id"] == 101
    assert client.post(f"{source}/operations", headers=headers, json=stale_merge).status_code == 409
    prior = client.get(older_uri, headers=headers, params={"version": older["version"]}).json()
    assert not prior["current"] and ids(prior) == (101,) and prior["messages"][0]["text"] == "Synthetic note 101"
    original = client.get(f"{source}/{first['batch_id']}", headers=headers, params={"version": 1}).json()
    assert ids(original) == (101, 102, 106, 108)
    import_posts(engine, config, extended, edited)
    assert address(visible_batches(client, headers, source)[(101, 110)]) == address(changed)
    journal = config.open(initial.selection.workspace_id)
    journal.record_publication("supergroup", initial.selection.peer_id, 110, (), now=datetime.now(UTC))
    retained = client.get(f"{older_uri}/history", headers=headers, params={"limit": 1}).json()
    assert [address(row) for row in retained] == [older]
    assert client.post(f"/sources/{initial.selection.source_id}/revoke", headers=headers).status_code == 200
    assert client.get(older_uri, headers=headers, params={"version": 1}).status_code == 404
    assert client.get(f"{source}/operations/{command['id']}", headers=headers).status_code == 404
    assert visible_batches(client, headers, source) == {}


def test_merge_has_one_winner_and_keeps_archived_edition(private_batch):
    client, headers, engine, config, approval, at = private_batch
    source = f"/telegram-batches/{approval.selection.source_id}"
    import_posts(engine, config, approval, telegram_posts(approval, at, album=True))
    batches = visible_batches(client, headers, source)
    first, other = batches[(101, 102, 106, 108)], batches[(103, 104)]
    assert first["split_before"] == []
    assert [row["grouped_id"] for row in first["messages"][:2]] == ["7001", "7001"]
    draft = {"action": "split", "batch": address(first), "before_message_id": 102}
    assert client.post(f"{source}/preview", headers=headers, json=draft).status_code == 422
    preview, command = preview_command(client, headers, source, {"action": "merge", "batch": address(first), "other": address(other)})
    assert ids(preview["first"]) == (101, 102, 103, 104, 106, 108)
    assert preview["second"]["merged_into"] == first["batch_id"]
    commands = [command, {**command, "id": str(uuid4())}]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda value: client.post(f"{source}/operations", headers=headers, json=value), commands))
    assert sorted(result.status_code for result in responses) == [201, 409]
    archive = client.get(f"{source}/{other['batch_id']}", headers=headers).json()
    assert archive["merged_into"] == first["batch_id"]
    earlier = client.get(f"{source}/{other['batch_id']}", headers=headers, params={"version": 1}).json()
    assert not earlier["current"] and ids(earlier) == (103, 104)
    history = client.get(f"{source}/{first['batch_id']}/history", headers=headers).json()
    assert {(row["batch_id"], row["version"]) for row in history} == {
        (first["batch_id"], 1), (first["batch_id"], 2), (other["batch_id"], 1),
    }
    import_posts(engine, config, approval, telegram_posts(approval, at, album=True))
    assert set(visible_batches(client, headers, source)) == {(101, 102, 103, 104, 106, 108), (105,)}
    with Session(engine) as db:
        assert len(db.scalars(select(BatchOperation)).all()) == 1
        assert len(db.scalars(select(BatchVersion)).all()) == 5


def test_a_tombstone_never_returns_a_partial_historical_batch(private_batch):
    client, headers, engine, config, approval, at = private_batch
    source = f"/telegram-batches/{approval.selection.source_id}"
    import_posts(engine, config, approval, telegram_posts(approval, at))
    first = visible_batches(client, headers, source)[(101, 102, 106, 108)]
    _, cmd = preview_command(client, headers, source, {"action": "split", "batch": address(first), "before_message_id": 102})
    assert client.post(f"{source}/operations", headers=headers, json=cmd).status_code == 201
    journal = config.open(approval.selection.workspace_id)
    journal.record_publication("supergroup", approval.selection.peer_id, 102, (), now=datetime.now(UTC))
    assert client.get(f"{source}/{first['batch_id']}", headers=headers, params={"version": 1}).status_code == 404
    visible = visible_batches(client, headers, source)
    assert (102, 106, 108) not in visible and (101,) in visible


@pytest.mark.parametrize("private_batch", [(106,)], indirect=True)
def test_approving_a_parent_later_moves_the_previous_orphan_and_preserves_its_link(capture_context, private_batch):
    client, headers, engine, config, initial, at = private_batch
    source = f"/telegram-batches/{initial.selection.source_id}"
    import_posts(engine, config, initial, telegram_posts(initial, at))
    orphan = visible_batches(client, headers, source)[(106,)]
    assert orphan["messages"][0]["reply_to_message_id"] is None
    extended = initial.model_copy(update={"message_ids": (102, 106)})
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            assert issue_grant(db, config, initial.selection, extended, previous_approval=initial)
    finally:
        admin.dispose()
    import_posts(engine, config, extended, telegram_posts(extended, at))
    batches = visible_batches(client, headers, source)
    assert list(batches) == [(102, 106)]
    linked = batches[(102, 106)]
    assert linked["messages"][1]["reply_to_message_id"] == 102
    redirect = client.get(f"{source}/{orphan['batch_id']}", headers=headers).json()
    assert redirect["merged_into"] == linked["batch_id"]
    original = client.get(f"{source}/{orphan['batch_id']}", headers=headers, params={"version": 1}).json()
    assert ids(original) == (106,) and not original["current"]


@pytest.mark.parametrize("private_batch", [(101, 102, 103)], indirect=True)
def test_manual_split_survives_removal_of_the_previous_capture(capture_context, private_batch):
    client, headers, engine, config, approval, at = private_batch
    source = f"/telegram-batches/{approval.selection.source_id}"

    def posts(edit_at=None):
        rows = telegram_posts(approval, at, edit_at=edit_at, edited_message=102)
        rows[2].date = at + timedelta(seconds=1)
        return rows

    captures = import_posts(engine, config, approval, posts())
    joined = visible_batches(client, headers, source)[(101, 102, 103)]
    _, cmd = preview_command(client, headers, source, {"action": "split", "batch": address(joined), "before_message_id": 102})
    saved = client.post(f"{source}/operations", headers=headers, json=cmd).json()
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            db.execute(delete(Capture).where(Capture.source_id == approval.selection.source_id, Capture.id == captures[1][0].capture_id))
    finally:
        admin.dispose()
    right_link = f"{source}/{saved['second']['batch_id']}"
    assert client.get(right_link, headers=headers).status_code == 404
    assert client.post(f"{source}/sync", headers=headers).status_code == 200
    assert (103,) in visible_batches(client, headers, source)
    import_posts(engine, config, approval, posts(at + timedelta(minutes=45)))
    batches = visible_batches(client, headers, source)
    restored = batches[(102, 103)]
    assert (101,) in batches and restored["batch_id"] == saved["second"]["batch_id"]
    assert client.get(right_link, headers=headers, params={"version": 1}).status_code == 404


@pytest.mark.parametrize("private_batch", [(102, 103, 104, 106, 108)], indirect=True)
def test_approving_an_earlier_forward_completes_the_same_batch(capture_context, private_batch):
    client, headers, engine, config, initial, at = private_batch
    source = f"/telegram-batches/{initial.selection.source_id}"
    import_posts(engine, config, initial, telegram_posts(initial, at))
    before = visible_batches(client, headers, source)
    original, neighbor = before[102, 106, 108], before[103, 104]
    extended = initial.model_copy(update={"message_ids": (100, 101, *initial.message_ids)})
    admin = fixture_admin(capture_context)
    try:
        with Session(admin) as db, db.begin():
            assert issue_grant(db, config, initial.selection, extended, previous_approval=initial)
    finally:
        admin.dispose()

    rows = telegram_posts(extended, at)
    rows[0].date = at - timedelta(seconds=2)
    earliest = copy(rows[0])
    earliest.id, earliest.date, earliest.message = 100, at - timedelta(seconds=4), "Synthetic note 100"
    posts = [earliest, *rows]
    import_posts(engine, config, extended, posts)
    after = visible_batches(client, headers, source)
    assert set(after) == {(100, 101, 102, 106, 108), (103, 104)}
    grouped = after[100, 101, 102, 106, 108]
    assert grouped["batch_id"] == original["batch_id"] and grouped["version"] == original["version"] + 1
    assert [row["reply_to_message_id"] for row in grouped["messages"]] == [None, None, None, 102, 106]
    assert len({row["series_id"] for row in grouped["messages"]}) == 1
    assert address(after[103, 104]) == address(neighbor)
    previous = client.get(f"{source}/{original['batch_id']}", headers=headers, params={"version": original["version"]})
    assert ids(previous.json()) == (102, 106, 108)
    import_posts(engine, config, extended, posts)
    assert address(visible_batches(client, headers, source)[100, 101, 102, 106, 108]) == address(grouped)


def test_earlier_forward_does_not_join_across_a_manually_placed_album():
    now = datetime.now(UTC)

    def forward(message_id, seconds, *, album=None):
        return BatchMessage(message_id, uuid4(), uuid4(), uuid4(), now + timedelta(seconds=seconds),
                            Intent.SELECTION, None, album, "https://example.invalid", "Synthetic", None)

    manual, automatic = uuid4(), uuid4()
    messages = [forward(100, -10, album=9), forward(101, 0), forward(102, 1, album=9), forward(103, 2)]
    batches = form_batches(uuid4(), messages, {100: (manual, 100), 103: (automatic, 103)}, {manual})
    assert [member.message.id for member in batches[manual]] == [100, 102]
    assert [member.message.id for member in batches[automatic]] == [103]
    assert sorted(member.message.id for batch, members in batches.items() if batch not in {manual, automatic}
                  for member in members) == [101]


def test_no_batch_text_or_title_crosses_its_retention_deadline(capture_context, private_batch, monkeypatch):
    client, headers, engine, config, approval, at = private_batch
    source = f"/telegram-batches/{approval.selection.source_id}"
    import_posts(engine, config, approval, telegram_posts(approval, at))
    first = visible_batches(client, headers, source)[(101, 102, 106, 108)]
    approved(capture_context, rules(telegram_text_seconds=600), version=approval.retention_version)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=11)

    monkeypatch.setattr(telegram_batches, "datetime", Later)
    for path in ("/telegram-batches", f"{source}/{first['batch_id']}", f"{source}/{first['batch_id']}/history"):
        result = client.get(path, headers=headers)
        assert result.status_code == 404
        assert "Synthetic note" not in result.text
