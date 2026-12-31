import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from telethon import functions, types
from test_sources import FixtureDirectory
from test_telegram_batches import directory_fixture, pilot_setup, private_batch
from test_telegram_catalog import DIRECT, FORUM, STAMP, CatalogRpc, topic

from second_brain.capture_models import Capture
from second_brain.revocation_journal import JournalSnapshot, PublicationDeletion
from second_brain.sources import insert_source
from second_brain.telegram import catalog as catalog_module
from second_brain.telegram.bridge import KEY_HEADER, Bridge, RemoteDirectory
from second_brain.telegram.catalog import (
    CatalogError,
    PrivateHistory,
    PrivateHistoryMessage,
    PrivateHistoryRequest,
    TelegramCatalog,
    private_history_messages,
)
from second_brain.telegram.directory import ResolvedSource
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Peer, PeerKind, Role
from second_brain.telegram.service import build_reader
from second_brain.telegram_catalog import visible_history

__all__ = ["directory_fixture", "pilot_setup", "private_batch"]


class HistoryRpc(CatalogRpc):
    def __init__(self):
        super().__init__()
        self.can_read_topic = True
        self.history_scopes = []

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest) and request.topics == [1]:
            self.calls.append(request)
            assert request.peer == types.InputPeerChannel(FORUM.id, FORUM.access_hash)
            return types.messages.ForumTopics(1, [topic(1, "General")] if self.can_read_topic else [], [], [], [], 0)
        if isinstance(request, functions.messages.SearchRequest):
            self.calls.append(request)
            assert request.peer == types.InputPeerChannel(FORUM.id, FORUM.access_hash)
            assert request.top_msg_id == 1
            assert request.limit == catalog_module.PRIVATE_HISTORY_SIZE
            self.history_scopes.append((request.peer.channel_id, request.top_msg_id))
            peer = types.PeerChannel(FORUM.id)
            messages = [
                types.Message(51, peer, STAMP, "Original fixture", from_id=types.PeerUser(901)),
                types.Message(52, peer, STAMP, "Forwarded fixture", from_id=types.PeerUser(902),
                              fwd_from=types.MessageFwdHeader(STAMP)),
                types.Message(53, peer, STAMP, "Reply fixture", from_id=types.PeerChannel(FORUM.id),
                              reply_to=types.MessageReplyHeader(reply_to_msg_id=52)),
                types.Message(54, peer, STAMP, "Different topic",
                              reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=21)),
                types.Message(55, types.PeerChannel(FORUM.id + 1), STAMP, "Different peer"),
                types.Message(56, peer, STAMP, "Protected fixture", noforwards=True),
                types.Message(57, peer, STAMP, " "),
            ]
            return types.messages.Messages(messages, [], [], [])
        return await super().__call__(request)


def test_private_history_rechecks_general_and_filters_wire_results(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    rpc = HistoryRpc()
    catalog = TelegramCatalog(MtprotoDirectory(rpc, DIRECT.id))
    scope = PrivateHistoryRequest(peer_id=str(FORUM.id), topic_id=1)

    async def exercise():
        history = await catalog.private_history(scope)
        assert [item.id for item in history.items] == [53, 52, 51]
        reply, forwarded, original = history.items
        assert reply.reply_to == 52 and reply.reply_origin == f"https://t.me/c/{FORUM.id}/1/52"
        assert forwarded.forwarded and forwarded.body == "Forwarded fixture"
        assert original.body == "Original fixture"
        rpc.can_read_topic = False
        with pytest.raises(CatalogError, match="telegram_topic_unavailable"):
            await catalog.private_history(scope)
        assert rpc.history_scopes == [(FORUM.id, 1)]

    asyncio.run(exercise())


def test_owner_can_read_only_the_registered_private_scope_and_revocation_blocks_it(capture_context, monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    owner, headers, engine, _ = capture_context
    rpc = HistoryRpc()
    bridge = Bridge(8760, "0" * 64)
    catalog = TelegramCatalog(MtprotoDirectory(rpc, DIRECT.id))
    revoke_during_read = None
    with TestClient(
        build_reader(owner.app.state.settings, bridge, directory=FixtureDirectory(), catalog=catalog),
        base_url=bridge.url,
    ) as reader:
        def send(request):
            result = reader.request(request.method, request.url.path, headers=request.headers, content=request.content)
            if request.url.path == "/catalog/private-history" and revoke_during_read is not None:
                revocation = owner.post(f"/sources/{revoke_during_read}/revoke", headers=headers)
                assert revocation.status_code == 200
            return result

        owner.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        assert owner.post("/sources/catalog", headers=headers, json={"query": "Project forum"}).status_code == 200
        registration = owner.post("/sources/catalog/registrations", headers=headers, json={
            "request_id": str(uuid4()),
            "sources": [{"peer_id": str(FORUM.id), "peer_kind": "supergroup", "username": None, "topic_id": "1"}],
        })
        assert registration.status_code == 201, registration.text
        source, = registration.json()["sources"]
        source_id = source["id"]
        assert source["private_history"] is True and source["allowed_author_ids"] == []

        route = f"/sources/catalog/private-history/{source_id}"
        command = {"generation": source["generation"]}
        assert reader.post("/catalog/private-history", json={"peer_id": str(FORUM.id), "topic_id": 1}).status_code == 401
        assert reader.post("/catalog/private-history", headers={KEY_HEADER: bridge.key},
                           json={"peer_id": str(FORUM.id), "topic_id": 1}).status_code == 422
        assert reader.post("/catalog/private-history", headers={KEY_HEADER: bridge.key}, json={
            "workspace_id": str(uuid4()), "source_id": source_id, "generation": 1, "session_digest": "0" * 64,
        }).status_code == 401
        assert owner.post(route, json=command).status_code == 403
        assert owner.post(route, headers=headers, json={**command, "topic_id": "21"}).status_code == 422
        assert owner.post(route, headers=headers, json={"generation": source["generation"] + 1}).status_code == 409
        assert owner.post(f"/sources/catalog/private-history/{uuid4()}", headers=headers, json=command).status_code == 404
        assert rpc.history_scopes == []

        history = owner.post(route, headers=headers, json=command)
        assert history.status_code == 200, history.text
        assert history.headers["Cache-Control"] == "no-store"
        assert [item["id"] for item in history.json()["items"]] == [53, 52, 51]
        assert rpc.history_scopes == [(FORUM.id, 1)]

        with engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(Capture)) == 0

        revoke_during_read = source_id
        denied = owner.post(route, headers=headers, json=command)
        assert denied.status_code == 409
        assert denied.headers["Cache-Control"] == "no-store"
        assert "Reply fixture" not in denied.text
        assert rpc.history_scopes == [(FORUM.id, 1), (FORUM.id, 1)]
        assert owner.post(route, headers=headers, json=command).status_code == 409
        assert rpc.history_scopes == [(FORUM.id, 1), (FORUM.id, 1)]


def test_exact_pilot_excludes_ordinary_history_for_every_topic_in_its_peer(private_batch):
    owner, headers, engine, _, approval, _ = private_batch
    selection = approval.selection
    peer = Peer(selection.peer_id, "", PeerKind.SUPERGROUP, public=False, forum=True)
    with Session(engine) as db, db.begin():
        other_topic = insert_source(db, selection.workspace_id, ResolvedSource(
            peer, "Synthetic forum", (Role.COLLECTION,),
        ), Role.COLLECTION, 1, [])

    class NoHistory:
        def private_history(self, scope):
            pytest.fail(f"An exact pilot peer must not be sent to ordinary history: {scope}")

    owner.app.state.source_directory = NoHistory()
    for source_id in (selection.source_id, other_topic):
        source = owner.get(f"/sources/{source_id}", headers=headers)
        assert source.status_code == 200 and source.json()["private_history"] is False
        denied = owner.post(
            f"/sources/catalog/private-history/{source_id}", headers=headers,
            json={"generation": source.json()["generation"]},
        )
        assert denied.status_code == 409
        assert denied.json()["detail"] == {"code": "telegram_topic_unavailable"}


def test_fresh_no_forwards_metadata_blocks_wire_text():
    peer = Peer(FORUM.id, "", PeerKind.SUPERGROUP, public=False, forum=True)
    message = types.Message(21, types.PeerChannel(FORUM.id), STAMP, "Fixture")
    protected = types.Channel(FORUM.id, "Protected fixture", types.ChatPhotoEmpty(), STAMP,
                              megagroup=True, forum=True, noforwards=True)
    with pytest.raises(CatalogError, match="telegram_topic_unavailable"):
        private_history_messages(types.messages.Messages([message], [], [protected], []), peer, 1)


def test_deleted_publications_and_reply_targets_are_omitted():
    selected = PrivateHistoryRequest(peer_id=str(FORUM.id), topic_id=1)
    items = [
        PrivateHistoryMessage(
            id=message_id, occurred_at=STAMP, origin=f"https://t.me/c/{FORUM.id}/1/{message_id}",
            body="Synthetic result", forwarded=False, reply_to=51 if message_id == 53 else None,
            reply_origin=f"https://t.me/c/{FORUM.id}/1/51" if message_id == 53 else None,
            grouped_id=12 if message_id == 52 else None,
        ) for message_id in (53, 52, 51)
    ]
    snapshot = JournalSnapshot(
        epoch=1, entries=(), deletions=(PublicationDeletion(
            "supergroup", FORUM.id, 51, (), uuid4(), 1, STAMP,
        ),), album_denials=frozenset({("supergroup", FORUM.id, 12)}),
    )
    [visible] = visible_history(PrivateHistory(items=items), selected, snapshot).items
    assert visible.id == 53 and visible.reply_to is None and visible.reply_origin is None


def test_preserve_bounded_telegram_formatting_in_utf16_without_active_content():
    msg = types.Message(56, types.PeerChannel(FORUM.id), STAMP, "📎 Map", entities=[
        types.MessageEntityTextUrl(3, 3, "https://example.org/map"),
        types.MessageEntityBold(3, 3), types.MessageEntityItalic(1, 1),
        types.MessageEntityTextUrl(3, 3, "javascript:alert(1)"), types.MessageEntityBold(0, 12000),
    ])
    marks = catalog_module.text_marks(msg)
    assert [(m.start, m.end, m.kind, m.href) for m in marks] == [
        (3, 6, "link", "https://example.org/map"), (3, 6, "strong", None)]
