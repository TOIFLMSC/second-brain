import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from telethon import functions, types
from test_sources import ORIGIN, FixtureDirectory, change, grant, register

from second_brain.capture_models import Cursor
from second_brain.policy import AccessMode
from second_brain.telegram.album import AlbumProbe, PendingPart
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.models import TelegramAlbumPart
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.normalize import Role, SourceRule
from second_brain.telegram.passive import admitted_targets, read_target
from second_brain.telegram.reader import ReadBatch, read_batch

GROUP = 701
IDS = tuple(range(101, 111))
NOW = datetime(2026, 12, 12, tzinfo=UTC)


def wire_message(message_id, *, grouped_id=GROUP, peer=ORIGIN, edit_date=None, date=NOW):
    return types.Message(
        message_id, types.PeerChannel(peer.id), date=date, message=f"Synthetic caption {message_id}",
        grouped_id=grouped_id, edit_date=edit_date, from_id=types.PeerUser(17),
        reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=41),
        media=types.MessageMediaPhoto(photo=types.PhotoEmpty(800)),
    )


class AlbumRpc:
    def __init__(self, response, ids=IDS):
        self.response = response
        self.ids = ids
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return types.contacts.ResolvedPeer(types.PeerChannel(ORIGIN.id), [
                types.Channel(ORIGIN.id, "Synthetic forum", types.ChatPhotoEmpty(), NOW,
                              megagroup=True, forum=True, creator=True, username=ORIGIN.username, access_hash=90),
            ], [])
        assert isinstance(request, functions.channels.GetMessagesRequest)
        assert request.channel.channel_id == ORIGIN.id
        assert tuple(item.id for item in request.id) == self.ids
        return self.response


def channel_messages(messages, *, through=80, inexact=False):
    return types.messages.ChannelMessages(through, len(messages), list(messages), [], [], [], inexact=inexact)


def test_saturated_roster_uses_distinct_message_ids_and_keeps_known_edit_order():
    edit = NOW + timedelta(seconds=2)
    probe = AlbumProbe(GROUP, 80, IDS, (PendingPart(101, 71, 74, "publication", 75, edit.isoformat()),))
    wire = [wire_message(101, edit_date=edit), *(wire_message(id_) for id_ in IDS[1:])]
    rpc = AlbumRpc(channel_messages(wire))
    directory = MtprotoDirectory(rpc, 17)
    rule = SourceRule(ORIGIN.id, ORIGIN.username, Role.FEED, NOW)
    result = asyncio.run(directory.confirm_album(rule, ORIGIN, probe, mode=AccessMode.REFERENCE))
    assert result is not None
    update, = result
    assert (update.message.message_id, update.position, update.revision_order) == (101, 74, 75)
    assert update.text is None and update.edited_at == edit
    assert len(rpc.requests) == 3


@pytest.mark.parametrize("defect", [
    "short", "duplicate", "mismatched_peer", "different_group", "pts", "count", "inexact", "edit",
    "unrelated_author", "different_topic",
])
def test_snapshot_cannot_certify_partial_stale_or_conflicting_album(defect):
    probe = AlbumProbe(GROUP, 80, IDS, (PendingPart(101, 71, 71, "publication", 1, None),))
    wire = [wire_message(id_) for id_ in IDS]
    if defect == "short":
        wire.pop()
    if defect == "duplicate":
        wire[-1] = wire[0]
    if defect == "mismatched_peer":
        wire[-1] = wire_message(IDS[-1], peer=replace(ORIGIN, id=ORIGIN.id + 1))
    if defect == "different_group":
        wire[-1] = wire_message(IDS[-1], grouped_id=GROUP+1)
    if defect == "edit":
        wire[0] = wire_message(IDS[0], edit_date=NOW+timedelta(seconds=1))
    if defect == "unrelated_author":
        wire[-1].from_id = types.PeerUser(404)
    if defect == "different_topic":
        wire[-1].reply_to.reply_to_msg_id = 42
    response = channel_messages(wire, through=81 if defect == "pts" else 80, inexact=defect == "inexact")
    if defect == "count":
        response.count = 9
    rpc = AlbumRpc(response)
    directory = MtprotoDirectory(rpc, 17)
    rule = SourceRule(ORIGIN.id, ORIGIN.username, Role.COLLECTION, NOW, topic_id=41, owner_id=17)
    assert asyncio.run(directory.confirm_album(rule, ORIGIN, probe, mode=AccessMode.ANALYZE)) is None


def test_source_restriction_detected_on_a_previously_captured_album_member():
    probe = AlbumProbe(GROUP, 80, IDS, (PendingPart(101, 71, 71, "publication", 1, None),))
    wire = [wire_message(id_) for id_ in IDS]
    wire[-1].noforwards = True
    directory = MtprotoDirectory(AlbumRpc(channel_messages(wire)), 17)
    rule = SourceRule(ORIGIN.id, ORIGIN.username, Role.COLLECTION, NOW, topic_id=41, owner_id=17)
    with pytest.raises(DirectoryError, match="message_copy_restricted"):
        asyncio.run(directory.confirm_album(rule, ORIGIN, probe, mode=AccessMode.ANALYZE))


class VerifyingDirectory(FixtureDirectory):
    def __init__(self, wire, *, allow_confirmation=False, highest_seen=95):
        self.options = replace(self.options, start_after=70)
        self.wire = wire
        self.allow_confirmation = allow_confirmation
        self.highest_seen = highest_seen
        self.confirmations = []

    def reconcile(self, rule, peer, generation, after, *, mode):
        if after == 80:
            return ReadBatch(peer, generation, (), track_transport=True, requested_after=after)
        selected = self.wire[:5] if after == 70 else self.wire[5:]
        updates = tuple(decode_message(
            item, peer, after + index, mode, revision_order=1,
        ) for index, item in enumerate(selected, 1))
        assert all(item is not None for item in updates)
        return ReadBatch(peer, generation, updates, VerifiedRange(after, after+5),
                         observed_through=self.highest_seen, track_transport=True, requested_after=after)

    def confirm_album(self, rule, peer, probe, *, mode):
        self.confirmations.append(probe)
        if not self.allow_confirmation:
            return None
        rpc = AlbumRpc(channel_messages(self.wire))
        return asyncio.run(MtprotoDirectory(rpc, 17).confirm_album(rule, peer, probe, mode=mode))


def test_album_closes_after_restart_without_filling_unrelated_transport_gap(capture_context):
    client, headers, engine, _ = capture_context
    sent = datetime.now(UTC) + timedelta(seconds=1)
    wire = [wire_message(id_, date=sent) for id_ in IDS]
    first = VerifyingDirectory(wire)
    client.app.state.source_directory = first
    fixture = client, headers, first
    source = register(fixture)
    grant(capture_context, source["id"], "analyze")
    for _ in range(2):
        response = change(fixture, source, "coverage")
        assert response.status_code == 200, response.text
        assert response.json()["coverage"]["through"] == "70"
    assert len(first.confirmations) == 1
    assert client.get(f"/sources/{source['id']}/preview").json()["items"] == []

    restarted = VerifyingDirectory(wire, allow_confirmation=True)
    client.app.state.source_directory = restarted
    response = change((client, headers, restarted), source, "coverage")
    assert response.status_code == 200, response.text
    view = response.json()["coverage"]
    assert (view["through"], view["gap_through"]) == ("80", "95")
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert preview["body"].split("\n\n") == [f"Synthetic caption {id_}" for id_ in IDS]
    with Session(engine) as db:
        cursor = db.scalars(select(Cursor).where(Cursor.source_id == UUID(source["id"]))).one()
        assert cursor.transport_through == 80 and cursor.unsettled_albums is None
        assert [x for x in db.scalars(select(TelegramAlbumPart.message_id).order_by(TelegramAlbumPart.message_id))] == list(IDS)


def test_album_preflight_rechecks_pending_version_even_at_same_transport_position(capture_context, monkeypatch):
    client, headers, engine, _ = capture_context
    settings = client.app.state.settings
    sent = datetime.now(UTC) + timedelta(seconds=1)
    wire = [wire_message(id_, date=sent) for id_ in IDS]
    adapter = VerifyingDirectory(wire)
    client.app.state.source_directory = adapter
    fixture = client, headers, adapter
    source = register(fixture)
    grant(capture_context, source["id"], "analyze")
    for _ in range(2):
        assert change(fixture, source, "coverage").status_code == 200
    adapter.allow_confirmation = True
    confirm = adapter.confirm_album
    ready, finish = Event(), Event()

    def delayed(rule, peer, probe, *, mode):
        result = confirm(rule, peer, probe, mode=mode)
        ready.set()
        assert finish.wait(10)
        return result

    monkeypatch.setattr(adapter, "confirm_album", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(change, fixture, source, "coverage")
        try:
            assert ready.wait(10)
            msg = wire_message(IDS[0], date=sent, edit_date=sent + timedelta(seconds=1))
            edit = decode_message(msg, ORIGIN, 73, AccessMode.ANALYZE, revision_order=74)
            assert edit is not None
            with Session(engine) as db, db.begin():
                cursor = db.scalars(select(Cursor).where(Cursor.source_id == UUID(source["id"]))).one()
                read_batch(db, cursor.workspace_id, cursor.source_id, settings.revocations, ReadBatch(
                    ORIGIN, source["generation"], (edit,), track_transport=True, requested_after=80,
                ))
        finally:
            finish.set()
        result = pending.result(timeout=10)
    assert result.status_code == 200 and result.json()["coverage"]["through"] == "70"
    assert client.get(f"/sources/{source['id']}/preview").json()["items"] == []


def test_album_confirmation_applies_access_loss_to_owner_view(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    sent = datetime.now(UTC) + timedelta(seconds=1)
    adapter = VerifyingDirectory([wire_message(id_, date=sent) for id_ in IDS])
    client.app.state.source_directory = adapter
    fixture = client, headers, adapter
    source = register(fixture)
    grant(capture_context, source["id"], "reference")
    assert change(fixture, source, "coverage").status_code == 200

    def reassigned(*args, **kwargs):
        raise DirectoryError("address_reassigned")

    monkeypatch.setattr(adapter, "confirm_album", reassigned)
    result = change(fixture, source, "coverage")
    assert result.status_code == 200 and result.json()["blocked_reason"] == "address_reassigned"
    assert client.get(f"/sources/{source['id']}/preview").status_code == 404


@pytest.mark.parametrize("advance_pts", [False, True])
def test_passive_checks_later_albums_even_with_earlier_misses(capture_context, advance_pts):
    client, headers, engine, _ = capture_context
    settings = client.app.state.settings
    sent = datetime.now(UTC) + timedelta(seconds=1)
    wire = [wire_message(100 + index, grouped_id=GROUP + (index - 1) // 10, date=sent) for index in range(1, 31)]

    class ThreeAlbums(VerifyingDirectory):
        def reconcile(self, rule, peer, generation, after, *, mode):
            if advance_pts and after == 100:
                return ReadBatch(peer, generation, (), VerifiedRange(100, 101),
                                 track_transport=True, requested_after=100)
            assert after == 70
            updates = tuple(decode_message(
                item, peer, after + index, mode, revision_order=1,
            ) for index, item in enumerate(self.wire, 1))
            assert all(item is not None for item in updates)
            return ReadBatch(peer, generation, updates, VerifiedRange(70, 100),
                             track_transport=True, requested_after=70)

        def confirm_album(self, rule, peer, probe, *, mode):
            self.confirmations.append(probe.grouped_id)
            if probe.grouped_id != GROUP + 2:
                return None
            rpc = AlbumRpc(channel_messages(self.wire[-10:], through=probe.through), ids=probe.member_ids)
            return asyncio.run(MtprotoDirectory(rpc, 17).confirm_album(rule, peer, probe, mode=mode))

    first = ThreeAlbums(wire)
    client.app.state.source_directory = first
    source = register((client, headers, first))
    grant(capture_context, source["id"], "reference")
    first.options = replace(first.options, start_after=100)
    with Session(engine) as db:
        target, = admitted_targets(db, settings)
        assert read_target(db, settings, first, target, None)
    assert first.confirmations == [GROUP, GROUP + 1]
    restarted = ThreeAlbums(wire)
    restarted.options = replace(restarted.options, start_after=101 if advance_pts else 100)
    with Session(engine) as db:
        assert read_target(db, settings, restarted, target, None) is advance_pts
        assert not read_target(db, settings, restarted, target, None)
    assert restarted.confirmations == ([GROUP + 2, GROUP, GROUP + 1] if advance_pts else [GROUP + 2])
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert preview["origin"].endswith("/121")
