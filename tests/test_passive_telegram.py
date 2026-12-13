import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy.orm import Session, sessionmaker
from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession
from test_sources import ORIGIN, change, grant, register
from test_sources import sources as source_fixture

from second_brain.policy import AccessMode
from second_brain.revocation_journal import JournalUnavailable
from second_brain.telegram import passive, service
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.passive import PassiveReader, PushBatch, admitted_targets, read_target
from second_brain.telegram.reader import ReadBatch
from second_brain.telegram.scoped_client import ScopedTelegramClient

sources = source_fixture


def new_message(message_id, pts, *, topic=41, peer_id=ORIGIN.id):
    sent = datetime.now(UTC) + timedelta(seconds=1)
    return types.UpdateNewChannelMessage(types.Message(
        message_id, types.PeerChannel(peer_id), date=sent, message="Synthetic Telegram update",
        from_id=types.PeerUser(17), reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic),
    ), pts, 1)


def envelope(*updates):
    return types.Updates(list(updates), [], [], datetime.now(UTC), 1)


def test_scoped_client_uses_sender_envelopes_and_skips_global_difference(monkeypatch):
    seen = []
    requests = []

    async def request(self, request):
        requests.append(request)

    async def reconnect(self):
        seen.append("reconnect handshake")

    monkeypatch.setattr(TelegramClient, "__call__", request)
    monkeypatch.setattr(TelegramClient, "_handle_auto_reconnect", reconnect)

    async def run():
        client = ScopedTelegramClient(
            StringSession(), 1, "synthetic", on_envelope=seen.append, on_reconnect=lambda: seen.append("rescan"),
        )
        user = types.User(1, access_hash=2, bot=False)
        assert await client._on_login(user) is user
        assert isinstance(requests[0], functions.updates.GetStateRequest) and len(requests) == 1
        signal = envelope(types.UpdateChannelTooLong(ORIGIN.id, 80))
        client._sender._updates_queue.put_nowait(signal)
        worker = asyncio.create_task(client._update_loop())
        await asyncio.sleep(0)
        assert seen == [signal]
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        await client._handle_auto_reconnect()
        assert seen == [signal, "reconnect handshake", "rescan"]

    asyncio.run(run())


@pytest.mark.parametrize("transport_flood", [False, True])
def test_terminal_disconnect_reconnects_and_requests_a_scoped_scan(monkeypatch, transport_flood):
    async def run():
        class Client:
            def __init__(self):
                self.disconnected = asyncio.get_running_loop().create_future()

            async def disconnect(self):
                self.disconnected = asyncio.get_running_loop().create_future()

            async def connect(self):
                pass

            async def get_me(self):
                return types.User(1, access_hash=2, bot=False)

        updated = asyncio.Event()
        background = type("Background", (), {"recover": staticmethod(updated.set)})()
        client = Client()
        app = FastAPI()
        adapter = object()
        app.state.directory = adapter
        monitor = asyncio.create_task(service.keep_connected(app, client, adapter, 1, background))
        try:
            if transport_flood:
                client.disconnected.set_exception(errors.InvalidBufferError((-429).to_bytes(4, "little", signed=True)))
            else:
                client.disconnected.set_result(None)
            await asyncio.wait_for(updated.wait(), 5)
            assert app.state.directory is adapter
        finally:
            monitor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await monitor

    monkeypatch.setattr(service, "RECONNECT_SECONDS", 0)
    monkeypatch.setattr(service, "TRANSPORT_COOLDOWN_SECONDS", 0)
    asyncio.run(run())


def test_provisioning_retries_the_login_rpc_after_dc_migration(monkeypatch):
    async def run():
        client = ScopedTelegramClient(StringSession(), 1, "synthetic", provisioning=True)
        client._authorized = False
        history = []
        request = functions.auth.SendCodeRequest("000", 1, "synthetic", types.CodeSettings())
        response = object()

        class Sender:
            async def send(self, request, *, ordered):
                history.append("send")
                if len(history) == 1:
                    raise errors.PhoneMigrateError(request, capture=3)
                return response

        async def switch(dc):
            history.append(dc)

        monkeypatch.setattr(client, "_switch_dc", switch)
        assert await client._call(Sender(), request) is response
        assert history == ["send", 3, "send"]

    asyncio.run(run())


def test_passive_service_routes_only_registered_eligible_peers(capture_context, sources, monkeypatch):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    factory = sessionmaker(bind=capture_context[2])
    settings = client.app.state.settings
    with factory() as db:
        assert not admitted_targets(db, settings)
    grant(capture_context, source["id"], "reference")
    checked = []

    def quiet_difference(rule, peer, generation, after, *, mode):
        checked.append((peer.id, after, mode))
        return ReadBatch(peer, generation, (), track_transport=True, requested_after=after)

    monkeypatch.setattr(directory, "reconcile", quiet_difference)

    async def run():
        reader = PassiveReader(factory, settings)
        recovered = asyncio.Event()
        delivered = asyncio.Event()
        loop = asyncio.get_running_loop()
        seen = []
        process = reader.process

        def watch(adapter, target, updates):
            failed = process(adapter, target, updates)
            seen.append((target.peer.id, updates, failed))
            loop.call_soon_threadsafe((recovered if updates is None else delivered).set)
            return failed

        reader.process = watch
        worker = asyncio.create_task(reader.run(directory))
        try:
            await asyncio.wait_for(recovered.wait(), 10)
            reader.accept(envelope(new_message(101, 71, peer_id=ORIGIN.id + 99)))
            wanted = new_message(102, 71)
            reader.accept(envelope(wanted, new_message(103, 71, peer_id=ORIGIN.id + 99)))
            await asyncio.wait_for(delivered.wait(), 10)
            assert seen == [(ORIGIN.id, None, False), (ORIGIN.id, (wanted,), False)]
        finally:
            reader.stop()
            await asyncio.wait_for(worker, 10)

    asyncio.run(run())
    assert checked == [(ORIGIN.id, 70, AccessMode.REFERENCE)]
    view = client.get(f"/sources/{source['id']}").json()
    assert view["coverage"]["through"] == "71"
    preview = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert [(entry["origin"], entry["body"]) for entry in preview] == [("https://t.me/fixture_forum/102", None)]


def test_passive_gap_reconciles_from_transport_cursor_and_restart_does_not_repeat(
    capture_context, sources, monkeypatch,
):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    engine = capture_context[2]
    settings = client.app.state.settings
    calls = []

    def reconcile(rule, peer, generation, after, *, mode):
        calls.append((after, mode))
        return ReadBatch(peer, generation, (), verified=VerifiedRange(after, 74),
                         track_transport=True, requested_after=after)

    monkeypatch.setattr(directory, "reconcile", reconcile)
    with Session(engine) as db:
        target, = admitted_targets(db, settings)
        # A newer message in an unselected topic still has a valid transport position.
        read_target(db, settings, directory, target, PushBatch((new_message(102, 71), new_message(103, 74, topic=42))))
    assert calls == [(71, AccessMode.ANALYZE)]
    with Session(engine) as db:
        directory.options = replace(directory.options, start_after=74)
        target, = admitted_targets(db, settings)
        read_target(db, settings, directory, target, None)
    assert calls == [(71, AccessMode.ANALYZE)]
    view = client.get(f"/sources/{source['id']}").json()
    assert view["coverage"]["through"] == "74" and view["coverage"]["gap_after"] is None
    preview = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert [entry["body"] for entry in preview] == ["Synthetic Telegram update"]


def test_unpositioned_push_wakes_scoped_recovery_and_never_ingests_its_body(
    capture_context, sources, monkeypatch,
):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    settings = client.app.state.settings
    calls = []

    def reconcile(rule, peer, generation, after, *, mode):
        calls.append(after)
        return ReadBatch(peer, generation, (), observed_through=74, track_transport=True, requested_after=after)

    monkeypatch.setattr(directory, "reconcile", reconcile)
    with Session(capture_context[2]) as db:
        target, = admitted_targets(db, settings)
        directory.options = replace(directory.options, start_after=74)
        read_target(db, settings, directory, target, PushBatch((types.UpdateChannelTooLong(ORIGIN.id, 74),
                                                                new_message(102, 0))))
    assert calls == [70]
    assert client.get(f"/sources/{source['id']}/preview").json()["items"] == []
    assert client.get(f"/sources/{source['id']}").json()["coverage"]["gap_through"] == "74"


def test_background_resumes_nonfinal_difference_on_next_pass(capture_context, sources, monkeypatch):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    directory.options = replace(directory.options, start_after=90)
    calls = []

    def reconcile(rule, peer, generation, after, *, mode):
        calls.append(after)
        through = after + 10
        return ReadBatch(peer, generation, (), verified=VerifiedRange(after, through), track_transport=True,
                         requested_after=after, has_more=through < 90)

    monkeypatch.setattr(directory, "reconcile", reconcile)
    settings = client.app.state.settings
    with Session(capture_context[2]) as db:
        target, = admitted_targets(db, settings)
        assert read_target(db, settings, directory, target, None)
    partial = client.get(f"/sources/{source['id']}").json()["coverage"]
    assert partial["through"] == "80" and partial["gap_through"] == "90"
    with Session(capture_context[2]) as db:
        assert not read_target(db, settings, directory, target, None)
        assert not read_target(db, settings, directory, target, None)
    final = client.get(f"/sources/{source['id']}").json()["coverage"]
    assert final["through"] == "90" and final["gap_through"] is None
    assert calls == [70, 80]


def test_manual_reconciliation_wins_against_a_stale_passive_cursor(capture_context, sources):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    engine = capture_context[2]
    settings = client.app.state.settings
    with Session(engine) as db:
        target, = admitted_targets(db, settings)
    entered, finish = Event(), Event()

    class PausedBatch(PushBatch):
        def receive(self, rule, found, after, mode, *, generation):
            batch = super().receive(rule, found, after, mode, generation=generation)
            entered.set()
            assert finish.wait(10)
            return batch

    def background():
        with Session(engine) as db, pytest.raises(HTTPException) as failed:
            read_target(db, settings, directory, target, PausedBatch((new_message(102, 71),)))
        return failed.value.status_code

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(background)
        try:
            assert entered.wait(10)
            winner = change(sources, source, "coverage")
            assert winner.status_code == 200 and winner.json()["coverage"]["through"] == "74"
        finally:
            finish.set()
        assert pending.result(timeout=10) == 409
    assert client.get(f"/sources/{source['id']}").json()["coverage"]["through"] == "74"
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert preview["origin"].endswith("/101")


@pytest.mark.parametrize("mutate", ["pause", "settings", "revoke"])
def test_passive_rechecks_gate_after_metadata_wait(capture_context, sources, monkeypatch, mutate):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    reader = PassiveReader(sessionmaker(bind=capture_context[2]), client.app.state.settings)
    target, = reader.targets()
    original = directory.resolve
    entered, finish = Event(), Event()

    def delayed(username, *, topic_id=None):
        if not entered.is_set():
            entered.set()
            assert finish.wait(10)
        return original(username, topic_id=topic_id)

    monkeypatch.setattr(directory, "resolve", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(reader.process, directory, target, (new_message(102, 71),))
        try:
            assert entered.wait(10)
            if mutate == "pause":
                assert change(sources, source, mutate, paused=True).status_code == 200
            elif mutate == "settings":
                assert change(sources, source, mutate, topic_id="42", allowed_author_ids=[]).status_code == 200
            else:
                assert client.post(f"/sources/{source['id']}/revoke", headers=sources[1]).status_code == 200
        finally:
            finish.set()
        pending.result(timeout=10)
    assert client.get(f"/sources/{source['id']}").json()["coverage"] is None
    assert not reader.targets()


def test_positioned_deletion_survives_failed_passive_metadata_check(capture_context, sources, monkeypatch):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    settings = client.app.state.settings
    with Session(capture_context[2]) as db:
        target, = admitted_targets(db, settings)
        read_target(db, settings, directory, target, PushBatch((new_message(102, 71),)))
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]
    evidence = f"/evidence/{source['id']}/{preview['revision_id']}"
    assert client.get(evidence).status_code == 200

    def unavailable(username, *, topic_id=None):
        assert topic_id == 41
        raise DirectoryError("unavailable")

    monkeypatch.setattr(directory, "resolve", unavailable)
    raw = types.UpdateDeleteChannelMessages(ORIGIN.id, [102], 73, 1)

    async def run():
        reader = PassiveReader(sessionmaker(bind=capture_context[2]), settings)
        reader.routes = {ORIGIN.id: (target,)}
        reader.accept(envelope(raw))
        await reader.flush_deletions()
        with Session(capture_context[2]) as db, pytest.raises(HTTPException) as failed:
            read_target(db, settings, directory, target, PushBatch((raw,)))
        assert failed.value.status_code == 503

    asyncio.run(run())
    assert client.get(evidence).status_code == 404
    assert client.get(f"/sources/{source['id']}").json()["coverage"]["through"] == "71"


def test_deletions_survive_overflow_and_retry_before_shutdown(capture_context, sources, monkeypatch):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    settings = client.app.state.settings
    factory = sessionmaker(bind=capture_context[2])
    with factory() as db:
        target, = admitted_targets(db, settings)
        read_target(db, settings, directory, target, PushBatch((new_message(102, 71),)))
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]
    evidence = f"/evidence/{source['id']}/{preview['revision_id']}"
    real_read = passive.read_batch
    attempts = 0

    def unavailable_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise JournalUnavailable("Synthetic journal outage")
        return real_read(*args)

    monkeypatch.setattr(passive, "MAX_ENVELOPES", 1)
    monkeypatch.setattr(passive, "read_batch", unavailable_once)

    async def run():
        reader = PassiveReader(factory, settings)
        reader.routes = {ORIGIN.id: (target,)}
        first = types.UpdateDeleteChannelMessages(ORIGIN.id, [102], 73, 1)
        conflict = types.UpdateDeleteChannelMessages(ORIGIN.id, [103], 73, 1)
        reader.accept(envelope(first, conflict))
        assert reader.incoming.full() and not reader.pending_deletions
        reader.accept(envelope(first))
        assert reader.overflow and reader.pending_deletions
        await reader.flush_deletions()
        assert reader.pending_deletions and client.get(evidence).status_code == 200
        reader.stop()
        await reader.run(directory)
        assert not reader.pending_deletions

    asyncio.run(run())
    assert attempts == 2 and client.get(evidence).status_code == 404


def test_roster_outage_keeps_only_deletion_metadata_for_previously_eligible_peer(capture_context, sources):
    client, _, directory = sources
    directory.options = replace(directory.options, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    settings = client.app.state.settings
    factory = sessionmaker(bind=capture_context[2])
    with factory() as db:
        target, = admitted_targets(db, settings)
        read_target(db, settings, directory, target, PushBatch((new_message(102, 71),)))
    preview, = client.get(f"/sources/{source['id']}/preview").json()["items"]

    async def run():
        reader = PassiveReader(factory, settings)
        reader.routes = {ORIGIN.id: (target,)}
        reader.targets = lambda: None
        worker = asyncio.create_task(reader.run(directory))

        async def degraded():
            while reader.routes_available:
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(degraded(), 5)
            reader.accept(envelope(new_message(203, 72), types.UpdateDeleteChannelMessages(ORIGIN.id, [102], 73, 1)))
            assert reader.incoming.empty() and reader.pending_deletions
        finally:
            reader.stop()
            await asyncio.wait_for(worker, 5)

    asyncio.run(run())
    assert client.get(f"/evidence/{source['id']}/{preview['revision_id']}").status_code == 404
    assert client.get(f"/sources/{source['id']}/preview").json()["items"] == []
