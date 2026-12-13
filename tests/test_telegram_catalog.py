import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from telethon import errors, functions, types
from test_access import bind, client_for
from test_sources import FixtureDirectory, grant, input_for

from second_brain import telegram_catalog
from second_brain.capture_models import Source
from second_brain.telegram import catalog as catalog_module
from second_brain.telegram import mtproto_directory
from second_brain.telegram.bridge import KEY_HEADER, Bridge, RemoteDirectory
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogRequest,
    CatalogScope,
    TelegramCatalog,
    TopicsRequest,
)
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Role
from second_brain.telegram.service import build_reader

STAMP = datetime(2026, 1, 1, tzinfo=UTC)
PUBLIC = types.Channel(11, "Release notes", types.ChatPhotoEmpty(), STAMP,
                       usernames=[types.Username("fixture_releases", active=True)], broadcast=True, access_hash=111)
FORUM = types.Channel(12, "Project forum", types.ChatPhotoEmpty(), STAMP,
                      megagroup=True, forum=True, access_hash=112)
DIRECT = types.User(13, first_name="Personal fixture", access_hash=113)


def dialog(peer, message_id):
    return types.Dialog(peer, message_id, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings())


def topic(topic_id, title, *, hidden=False):
    return types.ForumTopic(
        topic_id, STAMP, types.PeerChannel(FORUM.id), title, 0, topic_id + 10,
        0, 0, 0, 0, 0, 0, types.PeerUser(DIRECT.id), types.PeerNotifySettings(), hidden=hidden,
    )


class CatalogRpc:
    def __init__(self):
        self.calls = []
        self.member = True

    async def __call__(self, request):
        self.calls.append(request)
        if isinstance(request, functions.messages.GetDialogsRequest):
            public = types.PeerChannel(PUBLIC.id)
            forum = types.PeerChannel(FORUM.id)
            direct = types.PeerUser(DIRECT.id)
            if request.offset_id == 0:
                return types.messages.DialogsSlice(
                    3, [dialog(direct, 30), dialog(public, 20)],
                    [types.Message(30, direct, STAMP, "Personal preview fixture"),
                     types.Message(20, public, STAMP, "Public preview fixture")],
                    [PUBLIC], [DIRECT],
                )
            assert request.offset_id == 20 and request.exclude_pinned
            assert request.offset_peer == types.InputPeerChannel(PUBLIC.id, PUBLIC.access_hash)
            return types.messages.Dialogs(
                [dialog(forum, 10)], [types.Message(10, forum, STAMP, "Forum preview fixture")], [FORUM], [],
            )
        if isinstance(request, functions.channels.GetChannelsRequest):
            if request.id == [types.InputChannel(PUBLIC.id, PUBLIC.access_hash)]:
                return types.messages.Chats([PUBLIC])
            assert request.id == [types.InputChannel(FORUM.id, FORUM.access_hash)]
            return types.messages.Chats([FORUM] if self.member else [])
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            assert request.username == "fixture_releases"
            return types.contacts.ResolvedPeer(types.PeerChannel(PUBLIC.id), [PUBLIC], [])
        if isinstance(request, functions.channels.GetFullChannelRequest):
            assert request.channel == types.InputChannel(PUBLIC.id, PUBLIC.access_hash)
            full = types.ChannelFull(PUBLIC.id, "Fixture", 0, 0, 0, types.PhotoEmpty(1), types.PeerNotifySettings(), [], 90)
            return types.messages.ChatFull(full, [PUBLIC], [])
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
            assert request.peer == types.InputPeerChannel(FORUM.id, FORUM.access_hash)
            topic_id, = request.topics
            topics = [topic(topic_id, "AI releases")] if topic_id in (21, 22) else []
            return types.messages.ForumTopics(len(topics), topics, [], [], [], 0)
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            assert request.peer == types.InputPeerChannel(FORUM.id, FORUM.access_hash)
            if request.offset_topic == 0:
                return types.messages.ForumTopics(
                    3, [topic(21, "AI releases"), topic(1, "Hidden fixture", hidden=True)], [], [], [], 0,
                    order_by_create_date=True,
                )
            assert request.offset_topic == 1 and request.offset_id == 11 and request.offset_date == STAMP
            return types.messages.ForumTopics(3, [topic(22, "Experiments")], [], [], [], 0)
        pytest.fail(f"Unexpected Telegram request {type(request).__name__}")


def test_catalog_discovers_only_sources_and_checks_exact_forum(monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    clock = 100.0
    monkeypatch.setattr(catalog_module, "monotonic", lambda: clock)
    rpc = CatalogRpc()
    catalog = TelegramCatalog(MtprotoDirectory(rpc, DIRECT.id))

    async def exercise():
        nonlocal clock
        first = await catalog.page(CatalogRequest())
        assert [(item.peer_id, item.public) for item in first.items] == [("11", True)]
        assert first.items[0].username == "fixture_releases"
        assert first.next_cursor
        assert (await catalog.page(CatalogRequest(query="@fixture_releases"))).items == first.items
        with pytest.raises(CatalogError, match="stale_catalog_cursor"):
            await catalog.page(CatalogRequest(query="forum", cursor=first.next_cursor))

        second = await catalog.page(CatalogRequest(cursor=first.next_cursor))
        assert second.model_dump() == {"items": [{
            "peer_id": "12", "peer_kind": "supergroup", "title": "Project forum",
            "username": None, "public": False, "forum": True,
        }], "next_cursor": None}
        searched = await catalog.page(CatalogRequest(query="  FORUM  "))
        assert searched == second

        with pytest.raises(CatalogError, match="telegram_catalog_source_unavailable"):
            await catalog.topics(TopicsRequest(peer_id="12", peer_kind="channel"))
        topics = await catalog.topics(TopicsRequest(peer_id="12", peer_kind="supergroup"))
        assert [(item.id, item.label) for item in topics.topics] == [("21", "AI releases")]
        assert topics.next_cursor
        with pytest.raises(CatalogError, match="stale_catalog_cursor"):
            await catalog.topics(TopicsRequest(peer_id="11", peer_kind="channel", cursor=topics.next_cursor))
        remaining = await catalog.topics(TopicsRequest(peer_id="12", peer_kind="supergroup", cursor=topics.next_cursor))
        assert remaining.model_dump() == {"topics": [{"id": "22", "label": "Experiments"}], "next_cursor": None}
        rpc.member = False
        with pytest.raises(CatalogError, match="telegram_catalog_source_unavailable"):
            await catalog.topics(TopicsRequest(peer_id="12", peer_kind="supergroup"))
        assert isinstance(rpc.calls[-1], functions.channels.GetChannelsRequest)
        clock += catalog_module.CURSOR_TTL
        calls = len(rpc.calls)
        with pytest.raises(CatalogError, match="stale_catalog_cursor"):
            await catalog.topics(TopicsRequest(peer_id="12", peer_kind="supergroup"))
        assert len(rpc.calls) == calls

    asyncio.run(exercise())


def test_catalog_rate_limit_holds_for_following_requests(monkeypatch):
    clock = 100.0
    calls = 0
    monkeypatch.setattr(catalog_module, "monotonic", lambda: clock)
    monkeypatch.setattr(mtproto_directory, "monotonic", lambda: clock)

    async def rpc(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise errors.FloodWaitError(request, capture=18)
        return types.messages.Dialogs([], [], [], [])

    async def exercise():
        nonlocal clock
        directory = MtprotoDirectory(rpc, DIRECT.id)
        catalog = TelegramCatalog(directory)
        with pytest.raises(CatalogError, match="telegram_rate_limited") as first:
            await catalog.page(CatalogRequest())
        assert first.value.retry_after == 18
        clock += 5
        with pytest.raises(DirectoryError, match="rate_limited"):
            await directory.call(functions.contacts.ResolveUsernameRequest("fixture_releases"))
        with pytest.raises(CatalogError, match="telegram_rate_limited") as next_attempt:
            await catalog.page(CatalogRequest())
        assert next_attempt.value.retry_after == 13 and calls == 1
        clock += 14
        assert (await catalog.page(CatalogRequest())).items == [] and calls == 2

    asyncio.run(exercise())


def test_short_topic_pages_continue_and_repeated_offsets_fail():
    last_topic = topic(25, "One returned topic")
    message = types.Message(last_topic.top_message, types.PeerChannel(FORUM.id), STAMP, "Preview fixture")
    response = types.messages.ForumTopics(6, [last_topic], [message], [], [], 0)
    offset = catalog_module.forum_offset(response, None)
    assert offset is not None and offset.topic_id == 25
    with pytest.raises(CatalogError, match="telegram_catalog_unavailable"):
        catalog_module.forum_offset(response, offset)


def test_public_forum_feed_verifies_exact_topic_for_an_ordinary_member():
    forum = types.Channel(FORUM.id, "Fixture public forum", types.ChatPhotoEmpty(), STAMP,
                          username="fixture_public_forum", megagroup=True, forum=True, access_hash=112)

    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return types.contacts.ResolvedPeer(types.PeerChannel(forum.id), [forum], [])
        if isinstance(request, functions.channels.GetFullChannelRequest):
            full = types.ChannelFull(forum.id, "Fixture", 0, 0, 0, types.PhotoEmpty(1), types.PeerNotifySettings(), [], 90)
            return types.messages.ChatFull(full, [forum], [])
        if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
            assert request.peer == types.InputPeerChannel(forum.id, forum.access_hash)
            assert request.topics == [122]
            return types.messages.ForumTopics(1, [topic(122, "Outside first page")], [], [], [], 0)
        pytest.fail(f"Unexpected Telegram request {type(request).__name__}")

    source = asyncio.run(MtprotoDirectory(rpc, DIRECT.id).resolve("fixture_public_forum", topic_id=122))
    scope = CatalogScope(peer_id=str(forum.id), peer_kind="supergroup", username="fixture_public_forum", topic_id="122")
    assert source.owner_id is None and source.roles == (Role.FEED,)
    assert telegram_catalog.registration_role(scope, source) is Role.FEED
    with pytest.raises(CatalogError, match="registration_scope_unavailable"):
        telegram_catalog.registration_role(scope.model_copy(update={"topic_id": "123"}), source)


def test_owner_catalog_is_read_only_across_the_reader_bridge(database_url, monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    rpc = CatalogRpc()
    bridge = Bridge(8760, "0" * 64)
    with client_for(database_url) as owner, TestClient(
        build_reader(
            owner.app.state.settings, bridge, directory=FixtureDirectory(),
            catalog=TelegramCatalog(MtprotoDirectory(rpc, DIRECT.id)),
        ),
        base_url=bridge.url,
    ) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        assert reader.post("/catalog", json={}).status_code == 401
        assert owner.post("/sources/catalog", json={}).status_code == 401
        headers = bind(owner)
        assert owner.post("/sources/catalog", json={}).status_code == 403
        assert owner.post("/sources/catalog", headers=headers, json={}).json()["detail"] == {
            "code": "telegram_session_unavailable",
        }
        assert rpc.calls == []
        owner.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        listing = owner.post("/sources/catalog", headers=headers, json={"query": "forum"})
        assert listing.status_code == 200 and listing.headers["Cache-Control"] == "no-store"
        assert "preview fixture" not in listing.text and "Personal fixture" not in listing.text
        topics = owner.post("/sources/catalog/topics", headers=headers, json={"peer_id": "12", "peer_kind": "supergroup"})
        assert topics.status_code == 200 and topics.headers["Cache-Control"] == "no-store"
        assert topics.json()["topics"] == [{"id": "21", "label": "AI releases"}]
        stale = owner.post("/sources/catalog", headers=headers, json={"cursor": topics.json()["next_cursor"]})
        assert stale.status_code == 409 and stale.headers["Cache-Control"] == "no-store"
        assert stale.json()["detail"] == {"code": "stale_catalog_cursor"}
        invalid = reader.post("/catalog/topics", headers={KEY_HEADER: bridge.key}, json={"peer_id": "raw fixture"})
        assert invalid.status_code == 422 and "raw fixture" not in invalid.text
        engine = create_engine(database_url, hide_parameters=True)
        try:
            with engine.connect() as conn:
                assert conn.scalar(select(func.count()).select_from(Source)) == 0
        finally:
            engine.dispose()


def test_catalog_batch_replays_one_mixed_receipt_and_keeps_private_topics_denied(capture_context, monkeypatch):
    monkeypatch.setattr(catalog_module, "PAGE_SIZE", 2)
    owner, headers, _, _ = capture_context
    rpc = CatalogRpc()
    bridge = Bridge(8760, "0" * 64)
    route = "/sources/catalog/registrations"
    public = {"peer_id": "11", "peer_kind": "channel", "username": "fixture_releases", "topic_id": None}
    closed = {"peer_id": "12", "peer_kind": "supergroup", "username": None, "topic_id": "22"}
    request_id = str(uuid4())
    command = {"request_id": request_id, "sources": [public, closed, {**closed, "topic_id": "21"}]}
    with TestClient(build_reader(
        owner.app.state.settings, bridge, directory=FixtureDirectory(),
        catalog=TelegramCatalog(MtprotoDirectory(rpc, DIRECT.id)),
    ), base_url=bridge.url) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        owner.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        assert reader.post("/catalog/verify", json={"sources": [closed]}).status_code == 401
        assert owner.post(route, json=command).status_code == 403
        assert owner.get(f"{route}/{request_id}").status_code == 404
        listing = owner.post("/sources/catalog", headers=headers, json={}).json()
        assert owner.post("/sources/catalog", headers=headers, json={"cursor": listing["next_cursor"]}).status_code == 200

        changed = {"request_id": request_id, "sources": [public, {**closed, "topic_id": "999"}]}
        unavailable = owner.post(route, headers=headers, json=changed)
        assert unavailable.status_code == 409, unavailable.text
        assert unavailable.json()["detail"] == {
            "code": "registration_scope_unavailable", "peer_id": "12", "peer_kind": "supergroup", "topic_id": "999",
        }
        assert owner.get("/sources").json() == []
        assert owner.get(f"{route}/{request_id}").status_code == 404

        insert = telegram_catalog.insert_source

        def fail_private_insert(db, workspace, source, role, topic_id, authors):
            return insert(db, workspace, source, role, None if topic_id == 22 else topic_id, authors)

        with monkeypatch.context() as failure:
            failure.setattr(telegram_catalog, "insert_source", fail_private_insert)
            with pytest.raises(IntegrityError):
                owner.post(route, headers=headers, json=command)
        assert owner.get("/sources").json() == []
        assert owner.get(f"{route}/{request_id}").status_code == 404

        before = len(rpc.calls)
        with ThreadPoolExecutor(max_workers=2) as pool:
            saves = [pool.submit(owner.post, route, headers=headers, json=command) for _ in range(2)]
            saved, concurrent = [future.result(timeout=20) for future in saves]
        assert saved.status_code == concurrent.status_code == 201, saved.text
        result = saved.json()
        assert concurrent.json() == result
        assert saved.headers["Cache-Control"] == "no-store"
        assert [(source["public"], source["topic_id"], source["mode"]) for source in result["sources"]] == [
            (True, None, "deny"), (False, "22", "deny"), (False, "21", "deny"),
        ]
        assert [source["id"] for source in result["sources"]] == result["source_ids"]
        assert [call.topics for call in rpc.calls[before:]
                if isinstance(call, functions.messages.GetForumTopicsByIDRequest)] == [[22], [21]]

        before = len(rpc.calls)
        owner.app.state.source_directory = None
        recovered = owner.get(f"{route}/{request_id}")
        assert recovered.json() == result and recovered.headers["Cache-Control"] == "no-store"
        assert owner.post(route, headers=headers, json=command).json() == result
        assert owner.post(route, headers=headers, json=changed).json()["detail"] == {"code": "registration_request_reused"}
        assert len(rpc.calls) == before

        private_id = result["source_ids"][1]
        grant(capture_context, private_id, "analyze")
        assert owner.get(f"/sources/{private_id}").json()["mode"] == "deny"
        brief = owner.get("/brief", params={"day": datetime.now(UTC).date().isoformat()})
        assert brief.status_code == 200 and "Project forum" not in brief.text
        owner.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        assert owner.post(f"/sources/{private_id}/coverage", headers=headers, json={"generation": 1}).status_code == 409
        assert len(rpc.calls) == before
        assert owner.post(f"/sources/{private_id}/revoke", headers=headers).status_code == 200
        after_revoke = owner.get(f"{route}/{request_id}").json()
        assert after_revoke["source_ids"] == result["source_ids"]
        assert [source["id"] for source in after_revoke["sources"]] == [result["source_ids"][0], result["source_ids"][2]]


def test_catalog_rejects_duplicate_whole_scope_and_closed_forum_without_topic(capture_context):
    owner, headers, _, _ = capture_context
    whole = {"peer_id": "120", "peer_kind": "supergroup", "username": "fixture_forum", "topic_id": None}
    route = "/sources/catalog/registrations"
    for selection, status, code in (
        ([whole, {**whole, "topic_id": "22"}], 409, "registration_scope_overlaps"),
        ([whole, whole], 409, "registration_scope_overlaps"),
        ([{**whole, "username": None}], 422, "private_topic_required"),
    ):
        response = owner.post(route, headers=headers, json={"request_id": str(uuid4()), "sources": selection})
        assert response.status_code == status and response.json()["detail"]["code"] == code
    assert owner.get("/sources").json() == []


def test_whole_forum_conflicts_with_topics_and_its_revoke_survives_new_registration_attempt(capture_context):
    owner, headers, _, _ = capture_context
    owner.app.state.source_directory = FixtureDirectory()
    whole = owner.post("/sources", headers=headers, json=input_for(topic_id=None))
    assert whole.status_code == 201
    topic = owner.post("/sources", headers=headers, json=input_for())
    assert topic.status_code == 409 and topic.json()["detail"] == "This source scope is already registered"
    assert owner.post(f"/sources/{whole.json()['id']}/revoke", headers=headers).status_code == 200
    topic = owner.post("/sources", headers=headers, json=input_for())
    assert topic.status_code == 409 and topic.json()["detail"] == "This source scope was revoked"
