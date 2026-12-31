import asyncio
from dataclasses import replace

import pytest
from telethon import errors, functions, types
from test_album_verification import GROUP, IDS, ORIGIN, AlbumRpc, channel_messages, wire_message
from test_mtproto_adapter import NOW, PEER, message, page, resolved

from second_brain.policy import AccessMode
from second_brain.telegram import mtproto_directory
from second_brain.telegram.album import AlbumProbe, PendingPart
from second_brain.telegram.catalog import CatalogError, private_history_messages
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.mtproto_media import MtprotoMedia
from second_brain.telegram.normalize import EventKind, Peer, PeerKind, Role, SourceRule


def forbidden(peer_id):
    return types.ChannelForbidden(peer_id, 31, "Synthetic channel", broadcast=True)


def test_forbidden_identity_wins_over_stale_metadata():
    async def rpc(request):
        response = resolved()
        response.chats.append(forbidden(PEER.id))
        return response

    with pytest.raises(DirectoryError, match="not_public"):
        asyncio.run(MtprotoDirectory(rpc, 10).channel(PEER.username))


def test_forbidden_metadata_cannot_certify_a_baseline():
    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved()
        assert isinstance(request, functions.channels.GetFullChannelRequest)
        full = types.ChannelFull(PEER.id, "", 0, 0, 0, types.PhotoEmpty(1), types.PeerNotifySettings(), [], 42)
        return types.messages.ChatFull(full, [forbidden(PEER.id)], [])

    directory = MtprotoDirectory(rpc, 10)
    with pytest.raises(DirectoryError, match="not_public"):
        asyncio.run(directory.resolve(PEER.username))


@pytest.mark.parametrize("topic_id", [None, 41])
def test_forbidden_forum_is_not_an_empty_topic_list(topic_id):
    async def rpc(request):
        return types.messages.ForumTopics(0, [], [], [forbidden(PEER.id)], [], 42)

    directory = MtprotoDirectory(rpc, 10)
    with pytest.raises(DirectoryError, match="not_public"):
        asyncio.run(directory.forum_topics(types.InputChannel(PEER.id, 31), topic_id))


@pytest.mark.parametrize("failure", ["forbidden", "private"])
def test_access_loss_keeps_deletions_without_certifying_a_page_or_blocking_another_channel(
    failure, monkeypatch,
):
    other = replace(PEER, id=PEER.id + 1, username="fixture_other")
    positions = []
    decode = mtproto_directory.decode_difference
    modes = []

    def check_mode(response, peer, after, mode):
        if response.chats and response.chats[0].id == peer.id:
            modes.append(mode)
        return decode(response, peer, after, mode)

    monkeypatch.setattr(mtproto_directory, "decode_difference", check_mode)

    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            peer = PEER if request.username == PEER.username else other
            result = resolved(peer.id)
            result.chats[0].username = peer.username
            return result
        positions.append((request.channel.channel_id, request.pts))
        if request.channel.channel_id == other.id:
            result = page(42, messages=[message(peer=other)])
            result.chats = [forbidden(PEER.id)]
            return result
        if request.pts == 41:
            deletion = types.UpdateDeleteChannelMessages(PEER.id, [55], 42, 1)
            return page(42, updates=[deletion], final=False)
        if failure == "private":
            raise errors.ChannelPrivateError(request)
        deletion = types.UpdateDeleteChannelMessages(PEER.id, [57], 43, 1)
        result = page(43, messages=[message(56)], updates=[deletion])
        result.chats = [forbidden(PEER.id)]
        return result

    directory = MtprotoDirectory(rpc, 10)
    rule = SourceRule(PEER.id, PEER.username, Role.FEED, NOW)
    with pytest.raises(DirectoryError, match="not_public") as caught:
        asyncio.run(directory.reconcile(rule, PEER, 7, 41, mode=AccessMode.ANALYZE))
    assert modes == ([AccessMode.REFERENCE] if failure == "forbidden" else [])
    assert all(item.kind is EventKind.DELETE and item.text is None for item in caught.value.deletions)
    assert [item.message.message_id for item in caught.value.deletions] == ([55, 57] if failure == "forbidden" else [55])
    other_rule = SourceRule(other.id, other.username, Role.FEED, NOW)
    batch = asyncio.run(directory.reconcile(other_rule, other, 7, 41))
    assert batch.verified.through == 42 and len(batch.updates) == 1
    assert positions == [(PEER.id, 41), (PEER.id, 42), (other.id, 41)]


def test_private_history_rejects_only_its_own_forbidden_peer():
    peer = Peer(PEER.id, "", PeerKind.SUPERGROUP, public=False, forum=True)
    response = types.messages.Messages([message(peer=peer)], [], [forbidden(PEER.id + 1)], [])
    assert [item.id for item in private_history_messages(response, peer, 1).items] == [55]
    response.chats.append(forbidden(PEER.id))
    with pytest.raises(CatalogError, match="telegram_topic_unavailable"):
        private_history_messages(response, peer, 1)


def test_forbidden_album_cannot_be_confirmed_from_stale_messages():
    response = channel_messages([wire_message(item) for item in IDS])
    response.chats = [forbidden(ORIGIN.id)]
    rpc = AlbumRpc(response)
    directory = MtprotoDirectory(rpc, 17)
    rule = SourceRule(ORIGIN.id, ORIGIN.username, Role.FEED, NOW)
    probe = AlbumProbe(GROUP, 80, IDS, (PendingPart(101, 71, 71, "publication", 1, None),))
    with pytest.raises(DirectoryError, match="not_public"):
        asyncio.run(directory.confirm_album(rule, ORIGIN, probe, mode=AccessMode.REFERENCE))
    assert len(rpc.requests) == 2


def test_forbidden_publication_cannot_authorize_download():
    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved()
        return types.messages.Messages([message()], [], [forbidden(PEER.id)], [])

    async def allowed():
        return True

    media = MtprotoMedia(MtprotoDirectory(rpc, 10), None)
    rule = SourceRule(PEER.id, PEER.username, Role.FEED, NOW)
    with pytest.raises(DirectoryError, match="not_public"):
        asyncio.run(media.current_publication(rule, PEER, 55, None, "photo", allowed))


@pytest.mark.parametrize("error,reason", [(errors.SessionRevokedError, "session_expired"),
                                          (errors.FloodWaitError, "rate_limited")])
def test_account_errors_keep_their_meaning(error, reason):
    async def rpc(request):
        if error is errors.FloodWaitError:
            raise error(request, capture=30)
        raise error(request)

    directory = MtprotoDirectory(rpc, 10)
    with pytest.raises(DirectoryError, match=reason):
        asyncio.run(directory.forum_topics(types.InputChannel(PEER.id, 31), None))
    assert (directory.retry_after > 0) == (reason == "rate_limited")


def test_cancellation_is_not_a_channel_failure():
    async def rpc(request):
        raise asyncio.CancelledError

    directory = MtprotoDirectory(rpc, 10)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(directory.forum_topics(types.InputChannel(PEER.id, 31), 41))
