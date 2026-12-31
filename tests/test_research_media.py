import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from telethon import types
from test_topic_watch import PEER, READER, commit, cursor, notice, page, watch_context  # noqa: F401

from second_brain.telegram import research_media as rm
from second_brain.telegram.topic_watch import watch_target
from second_brain.telegram.topic_watch_models import ManualFinding


@pytest.mark.parametrize("forbidden_id", [PEER, PEER + 1, PEER + 2])
def test_forwarded_avatar_requires_access_to_its_own_channel(forbidden_id):
    saved = notice(12, forwarded=True)
    initial = rm.Scope(SimpleNamespace(scope=SimpleNamespace(topic_id=1)), READER, 0, (saved,))
    origin = types.Channel(PEER + 1, "Fixture", types.ChatPhoto(3, 2), saved.occurred_at,
                           username="fixture_origin", broadcast=True, access_hash=30)
    msg = types.Message(saved.id, types.PeerChannel(PEER), saved.occurred_at, saved.body,
                        fwd_from=types.MessageFwdHeader(saved.occurred_at, from_id=types.PeerChannel(origin.id)))

    async def address(scope):
        return types.InputChannel(PEER, 77)

    async def call(request):
        denied = types.ChannelForbidden(forbidden_id, 31, "Unavailable", broadcast=True)
        return types.messages.Messages([msg], [], [denied, origin], [])

    async def allowed():
        return True

    catalog = SimpleNamespace(private_address=address, call=call)
    if forbidden_id == PEER:
        with pytest.raises(rm.CatalogError, match="telegram_topic_unavailable"):
            asyncio.run(rm.resolve(catalog, initial, allowed))
    else:
        assets = asyncio.run(rm.resolve(catalog, initial, allowed))
        assert [item.kind for item in assets] == ([] if forbidden_id == origin.id else ["avatar"])


def test_bounds_and_identity():
    assert rm.window("bytes=-11", 100) == (89, 100)
    assert rm.window("bytes=23-29", 100) == (23, 30)
    assert rm.window("bytes=0-", rm.WINDOW + 50) == (0, rm.WINDOW)
    for invalid in ("bytes=100-", "bytes=-0", "bytes=2-1", "bytes=0-2,6-8", "bytes=-", "blah"):
        with pytest.raises(ValueError):
            rm.window(invalid, 100)
    legacy = notice(1)
    new = legacy.model_copy(update={"document_id": 10})
    assert rm.matches_snapshot(legacy, new, False, check_document=True)
    assert not rm.matches_snapshot(legacy, new, True, check_document=True)
    assert not rm.matches_snapshot(new, new.model_copy(update={"document_id": 11}), False, check_document=True)
    photo = notice(2).model_copy(update={"photo_id": 7})
    assert all(rm.matches_snapshot(a, b, edited) for a, b, edited in [
        (legacy, new, True), (photo, photo.model_copy(update={"document_id": 0}), False),
    ])
    assert not rm.valid_type(b"<script>xxx", "image/jpeg")


def test_owner_media_and_streaming(watch_context, monkeypatch):  # noqa: F811
    client, headers, factory, source, settings = watch_context
    pid = client.post("/projects", headers=headers, json={"name": "Search", "question": "Speed?"}).json()["id"]
    client.post(f"/projects/{pid}/confirm", headers=headers).raise_for_status()
    with factory() as db:
        target = watch_target(db, settings, source)
    entry = notice(12)
    commit(factory, settings, target, None, page(entry))
    commit(factory, settings, target, cursor(factory, target), page())
    result = {"project_id": pid, "project_revision": 1, "project": "Search", "title": "Measure lookup",
              "benefit": "Reduce cost", "check": "Check latency", "uncertainty": "", "citations": []}
    body = {"message_ids": [12], "conclusion": "Cold lookup", "results": [result]}
    with factory.begin() as db:
        db.add(ManualFinding(workspace_id=target.workspace_id, source_id=source, anchor_id=12, body=body))
    family = client.get("/research").json()["detail"]["id"]
    url = f"/research/{family}/media?source={source}"
    data = b"0000ftyp" + bytes(range(256))*1600
    doc = types.Document(20, 11, b"ref", entry.occurred_at, "video/mp4", len(data), 3, [])
    msg = types.Message(12, types.PeerChannel(PEER), entry.occurred_at, entry.body,
                        media=types.MessageMediaDocument(document=doc))
    channel = types.Channel(PEER, "Test", types.ChatPhoto(6, 3), entry.occurred_at, megagroup=True, forum=True)

    async def address(selected):
        assert selected == target.scope
        return types.InputChannel(PEER, 77)

    async def call(request):
        assert [item.id for item in request.id] == [12]
        return types.messages.Messages(messages=[msg], topics=[], chats=[channel], users=[])

    async def download(location, expected, dc, kind, allowed, *, offset, file_size, bounded_avatar):
        assert await allowed()
        if bounded_avatar:
            return b"\xff\xd8\xffimage"
        assert offset % rm.CHUNK_SIZE == 0
        return data[offset:offset+expected]

    catalog = SimpleNamespace(private_address=address, call=call)
    media = SimpleNamespace(directory=SimpleNamespace(account_id=READER), download_media=download)

    def post(url, *, json, **kwargs):
        try:
            r = asyncio.run(rm.serve(factory, settings, rm.AttachmentRequest.model_validate(json), catalog, media))
            return httpx.Response(r.status_code, headers=dict(r.headers), content=r.body)
        except HTTPException as exc:
            return httpx.Response(exc.status_code)

    monkeypatch.setattr(rm.Bridge, "from_env", lambda: rm.Bridge(8757, "test"))
    monkeypatch.setattr(rm.httpx, "post", post)
    assert client.get(url.replace(family, str(uuid4()))).status_code == 404
    manifest = client.get(url)
    manifest.raise_for_status()
    video, avatar = manifest.json()["items"]
    assert video["kind"] == "video" and avatar["kind"] == "avatar"
    assert client.get(url + "&asset=" + avatar["asset"]).content == b"\xff\xd8\xffimage"
    path = url + "&asset=" + video["asset"]
    item = client.get(path, headers={"Range": "bytes=131073-133337"})
    assert item.status_code == 206 and item.content == data[131073:133338]
    assert item.headers["Content-Range"] == f"bytes 131073-133337/{len(data)}"
    assert "no-store" in item.headers["cache-control"]
    assert client.get(path, headers={"Range": "bytes=999999-"}).status_code == 416
    assert client.get(url + "&asset=" + "f"*32).status_code == 404
    doc.attributes.append(types.DocumentAttributeAnimated())
    assert rm.attachment(msg).kind == "gif"
    doc.mime_type = "text/html"
    assert rm.attachment(msg).original is None
    msg.media = types.MessageMediaPhoto(photo=types.Photo(
        12, 12, b"ref", entry.occurred_at, [types.PhotoSize("m", 250, 250, 90)], 3))
    assert rm.attachment(msg).kind == "photo"
    channel.broadcast = True
    channel.min = True
    msg.fwd_from = types.MessageFwdHeader(date=entry.occurred_at, from_id=types.PeerChannel(PEER))
    assert rm.forwarded_channel(msg, {PEER: channel}) is None
    channel.username = "example"
    assert rm.forwarded_channel(msg, {PEER: channel}) == channel
    author = rm.avatar_asset(channel, types.InputChannel(99, 77), 12)
    assert author.message == 12 and author.name == "Test"
    assert isinstance(author.original.location.peer, types.InputPeerChannelFromMessage)
    channel.broadcast = channel.min = False
    channel.username = msg.fwd_from = None
    assert client.get(path).status_code == 404
    msg.edit_date = entry.occurred_at
    assert client.get(url).json()["items"][0]["asset"] is None
    async def revoked():
        return False

    with pytest.raises(HTTPException) as denied:
        asyncio.run(rm.resolve(SimpleNamespace(private_address=address),
                               rm.Scope(target, READER, 1, (entry,)), revoked))
    assert denied.value.status_code == 409
    media.directory.account_id += 1
    assert client.get(url).status_code == 409
    monkeypatch.setattr(rm.httpx, "post", lambda *a, **kwargs: httpx.Response(401))
    assert client.get(url).status_code == 503
    client.cookies.clear()
    assert client.get(url).status_code == 401
