import asyncio
from dataclasses import replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from telethon import types
from test_passive_telegram import envelope, new_message
from test_sources import OPTIONS, ORIGIN, grant, register
from test_sources import sources as source_fixture

from second_brain.capture_models import Cursor
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.passive import PassiveReader
from second_brain.telegram.reader import ReadBatch

sources = source_fixture


def test_passive_queue_isolates_lost_access_during_reconciliation(
    capture_context, sources, monkeypatch,
):
    client, _, directory = sources
    healthy = replace(ORIGIN, id=ORIGIN.id + 1, username="fixture_healthy")
    peers = {peer.username: peer for peer in (ORIGIN, healthy)}

    def resolve(username, *, topic_id=None):
        return replace(OPTIONS, peer=peers[username], start_after=70)

    monkeypatch.setattr(directory, "resolve", resolve)
    lost = register(sources)
    other = register(sources, address="@fixture_healthy", expected_peer_id=str(healthy.id))
    for source in (lost, other):
        grant(capture_context, source["id"], "reference")

    calls = []

    def reconcile(rule, peer, generation, after, *, mode):
        calls.append((peer.id, after))
        if peer == ORIGIN and directory.reconcile_error:
            raise DirectoryError("not_public")
        return ReadBatch(peer, generation, (), track_transport=True, requested_after=after)

    monkeypatch.setattr(directory, "reconcile", reconcile)
    factory = sessionmaker(bind=capture_context[2])

    async def run():
        reader = PassiveReader(factory, client.app.state.settings)
        completed = asyncio.Queue()
        loop = asyncio.get_running_loop()
        process = reader.process

        def observe(adapter, target, updates):
            retry = process(adapter, target, updates)
            loop.call_soon_threadsafe(completed.put_nowait, target.peer.id)
            return retry

        monkeypatch.setattr(reader, "process", observe)
        worker = asyncio.create_task(reader.run(directory))
        try:
            assert {await completed.get(), await completed.get()} == {ORIGIN.id, healthy.id}
            directory.reconcile_error = "not_public"
            message = new_message(102, 71, peer_id=healthy.id)
            reader.accept(envelope(types.UpdateChannelTooLong(ORIGIN.id, 75), message))
            reader.accept(envelope(message))
            assert [await completed.get() for _ in range(3)] == [ORIGIN.id, healthy.id, healthy.id]
            reader.recover()
            assert await completed.get() == healthy.id
            assert set(reader.routes) == {healthy.id}
            assert reader.incoming.empty()
        finally:
            reader.stop()
            await worker

    asyncio.run(asyncio.wait_for(run(), 10))
    assert sorted(calls[:2]) == [(ORIGIN.id, 70), (healthy.id, 70)]
    assert calls[2:] == [(ORIGIN.id, 70), (healthy.id, 71)]
    lost_path = f"/sources/{lost['id']}"
    blocked = client.get(lost_path).json()
    assert blocked["blocked_reason"] == "not_public"
    assert blocked["mode"] == "deny"
    assert blocked["coverage"]["through"] == "70"
    assert blocked["coverage"]["gap_through"] == "75"
    assert client.get(lost_path + "/preview").status_code == 404
    with factory() as db:
        cursor = db.scalars(select(Cursor).where(Cursor.source_id == UUID(lost["id"]))).one()
        assert cursor.transport_through == 70

    other_path = f"/sources/{other['id']}"
    active = client.get(other_path).json()
    assert active["blocked_reason"] is None
    assert active["coverage"]["through"] == "71"
    assert active["coverage"]["gap_after"] is None
    items = client.get(other_path + "/preview").json()["items"]
    assert [item["origin"] for item in items] == ["https://t.me/fixture_healthy/102"]
