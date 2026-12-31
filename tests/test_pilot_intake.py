import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from telethon import functions, types
from test_album_verification import channel_messages
from test_mtproto_adapter import NOW, PEER, message, resolved
from test_preflight import local_approval, recovery

from second_brain.pilot_approval import PrivatePilotSourceScope, read_approval
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Intent
from second_brain.telegram.pilot_intake import PilotIntakeUnavailable, read_approved_posts

offline_recovery = recovery
offline_approval = local_approval


@pytest.fixture
def point_approval(offline_approval):
    selection, path, *_ = offline_approval
    stored = read_approval(path)
    scope = stored.source_scope.model_copy(update={
        "username": PEER.username, "peer_kind": PEER.kind, "role": "editorial",
        "owner_id": None, "topic_id": None, "since": NOW - timedelta(seconds=1),
    })
    return stored.model_copy(update={
        "selection": selection.model_copy(update={"peer_id": PEER.id}), "source_scope": scope,
        "message_ids": (55, 59), "reader_user_id": 17,
    })


async def permitted():
    return True


class PointRpc:
    def __init__(self, response, *, owner=True):
        self.response = response
        self.owner = owner
        self.calls = []

    async def __call__(self, request):
        self.calls.append(request)
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            assert request.username == PEER.username
            return resolved(creator=self.owner)
        assert isinstance(request, functions.channels.GetMessagesRequest)
        assert request.channel.channel_id == PEER.id
        assert tuple(item.id for item in request.id) == (55, 59)
        return self.response


@pytest.mark.parametrize("variant", ["channel", "messages"])
def test_point_reader_matches_exact_ids_and_preserves_links_and_edit_time(point_approval, variant):
    edit = NOW + timedelta(days=7)
    posts = [message(59, edit_date=edit), message(55, media=types.MessageMediaWebPage(types.WebPageEmpty(129)))]
    posts[1].message = "Synthetic original https://example.invalid/fixture"
    make_response = channel_messages if variant == "channel" else lambda rows: types.messages.Messages(rows, [], [], [])
    wire = PointRpc(make_response(posts))
    points = asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, permitted))
    assert [item.place.message_id for item in points] == [55, 59]
    assert points[0].text == posts[1].message and points[0].photo is None and points[0].pdf is None
    assert (points[0].revision_order, points[1].revision_order) == (1, int(edit.timestamp()))
    assert points[1].occurred_at == NOW and points[1].edited_at == edit
    assert [type(request) for request in wire.calls] == [
        functions.contacts.ResolveUsernameRequest, functions.channels.GetMessagesRequest,
        functions.contacts.ResolveUsernameRequest,
    ]


@pytest.mark.parametrize("boundary, expected_calls", [(0, 0), (1, 1), (2, 2)])
def test_point_reader_stops_when_approval_changes_around_rpc(point_approval, boundary, expected_calls):
    wire = PointRpc(channel_messages([message(55), message(59)]))

    async def allowed():
        return len(wire.calls) < boundary

    with pytest.raises(PilotIntakeUnavailable, match="pilot_approval_changed"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, allowed))
    assert len(wire.calls) == expected_calls


def test_wrong_reader_or_peer_owner_stops_before_message_fetch(point_approval):
    wire = PointRpc(None, owner=False)
    with pytest.raises(PilotIntakeUnavailable, match="pilot_reader_mismatch"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 18), point_approval, permitted))
    assert wire.calls == []
    with pytest.raises(PilotIntakeUnavailable, match="pilot_peer_mismatch"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, permitted))
    assert len(wire.calls) == 1


def test_point_reader_drops_payload_when_owner_changes_after_fetch(point_approval):
    response = channel_messages([message(55), message(59)])

    class ChangedOwner(PointRpc):
        async def __call__(self, request):
            if isinstance(request, functions.contacts.ResolveUsernameRequest) and self.calls:
                self.owner = False
            return await super().__call__(request)

    wire = ChangedOwner(response)
    with pytest.raises(PilotIntakeUnavailable, match="pilot_peer_mismatch"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, permitted))
    assert len(wire.calls) == 3

    response.chats = resolved(creator=False, noforwards=True).chats
    wire = PointRpc(response)
    with pytest.raises(PilotIntakeUnavailable, match="pilot_peer_mismatch"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, permitted))
    assert len(wire.calls) == 2


@pytest.mark.parametrize("problem", [
    "duplicate", "extra", "inexact", "wrong_peer", "protected", "album", "forwarded", "document", "empty",
    "missing", "invalid_edit", "not_modified", "ephemeral", "foreign_reply", "story_reply",
])
def test_point_reader_rejects_unexpected_or_nontext_payloads(point_approval, problem):
    first, second = message(55), message(59)
    if problem == "duplicate":
        second = message(55)
    elif problem == "extra":
        second = message(60)
    elif problem == "wrong_peer":
        second = message(59, peer=replace(PEER, id=900))
    elif problem == "protected":
        second = message(59, noforwards=True)
    elif problem == "album":
        second = message(59, grouped_id=7)
    elif problem == "forwarded":
        second = message(59, fwd_from=types.MessageFwdHeader(NOW))
    elif problem == "document":
        second = message(59, media=types.MessageMediaDocument())
    elif problem == "empty":
        second = types.MessageEmpty(59, types.PeerChannel(PEER.id))
    elif problem == "invalid_edit":
        second = message(59, edit_date=NOW - timedelta(seconds=1))
    elif problem == "ephemeral":
        second = message(59, ttl_period=1)
    elif problem == "foreign_reply":
        second = message(59, reply_to=types.MessageReplyHeader(
            reply_to_peer_id=types.PeerChannel(200), reply_to_msg_id=43,
        ))
    elif problem == "story_reply":
        second = message(59, reply_to=types.MessageReplyStoryHeader(types.PeerUser(17), 31))
    response = channel_messages([first] if problem == "missing" else [first, second], inexact=problem == "inexact")
    wire = PointRpc(types.messages.MessagesNotModified(2) if problem == "not_modified" else response)
    with pytest.raises(PilotIntakeUnavailable, match="pilot_message_changed"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), point_approval, permitted))
    assert len(wire.calls) == 2


PRIVATE_INVITE = "https://t.me/+synthetic_invite"
TOPIC = 21


def private_approval(approval, *, topic=TOPIC):
    scope = PrivatePilotSourceScope(
        username=None, peer_kind="supergroup", role="collection", topic_id=topic,
        grant_starts_at=approval.source_scope.grant_starts_at,
        grant_expires_at=approval.source_scope.grant_expires_at,
    )
    return approval.model_copy(update={"source_scope": scope})


class PrivatePointRpc:
    def __init__(self, approval, posts, *, member=True):
        self.posts = {post.id: post for post in posts}
        self.peer = types.Channel(approval.selection.peer_id, "Fixture forum", types.ChatPhotoEmpty(), NOW,
                                  megagroup=True, forum=True, access_hash=111)
        self.member = member
        self.read_ids = []

    async def __call__(self, request):
        if isinstance(request, functions.messages.CheckChatInviteRequest):
            assert request.hash == "synthetic_invite"
            invite = types.ChatInviteAlready if self.member else lambda chat: types.ChatInvitePeek(chat, NOW)
            return invite(self.peer)
        if isinstance(request, functions.channels.GetChannelsRequest):
            assert request.id == [types.InputChannel(self.peer.id, self.peer.access_hash)]
            return types.messages.Chats([self.peer])
        assert isinstance(request, functions.channels.GetMessagesRequest)
        assert request.channel == types.InputChannel(self.peer.id, self.peer.access_hash)
        (message_id,) = [item.id for item in request.id]
        self.read_ids.append(message_id)
        return channel_messages([self.posts[message_id]])


@pytest.mark.parametrize("topic_id", [1, TOPIC])
def test_private_point_reader_preserves_various_posts_replies_and_forward_bodies(point_approval, topic_id):
    approval = private_approval(point_approval, topic=topic_id).model_copy(update={"message_ids": (55, 59, 61)})
    general = topic_id == 1
    direct = None if general else types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=topic_id)
    posts = [
        message(55, from_id=types.PeerUser(901), reply_to=direct),
        message(59, fwd_from=types.MessageFwdHeader(NOW - timedelta(days=1)), from_id=types.PeerUser(902), reply_to=direct),
        message(61, reply_to=types.MessageReplyHeader(forum_topic=not general, reply_to_msg_id=59,
                                                      reply_to_top_id=None if general else topic_id)),
    ]
    wire = PrivatePointRpc(approval, posts)
    points = asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), approval, permitted, PRIVATE_INVITE))
    assert wire.read_ids == [55, 59, 61]
    assert [point.intent for point in points] == [Intent.PUBLICATION, Intent.SELECTION, Intent.COMMENT]
    assert [point.text for point in points] == [post.message for post in posts]
    assert points[1].occurred_at == NOW
    assert points[2].reply_to == points[1].place
    assert points[2].address == f"https://t.me/c/{approval.selection.peer_id}/{topic_id}/61"


@pytest.mark.parametrize("photo_kind", ["caption", "blank", "spoiler", "expiring"])
def test_private_point_reader_only_uses_the_caption_of_a_regular_photo(point_approval, photo_kind):
    approval = private_approval(point_approval)
    post = message(55, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC))
    post.media = types.MessageMediaPhoto(spoiler=photo_kind == "spoiler", ttl_seconds=1 if photo_kind == "expiring" else None)
    if photo_kind == "blank":
        post.message = ""
    second = message(59, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC))
    wire = PrivatePointRpc(approval, [post, second])
    directory = MtprotoDirectory(wire, 17)
    if photo_kind == "caption":
        first, _ = asyncio.run(read_approved_posts(directory, approval, permitted, PRIVATE_INVITE))
        assert first.text == post.message and first.photo is None and first.pdf is None
        assert wire.read_ids == [55, 59]
    else:
        with pytest.raises(PilotIntakeUnavailable, match="pilot_message_changed"):
            asyncio.run(read_approved_posts(directory, approval, permitted, PRIVATE_INVITE))
        assert wire.read_ids == [55]


@pytest.mark.parametrize("problem", ["not_member", "public", "protected", "wrong_topic", "cross_chat_reply"])
def test_private_point_reader_never_falls_back_to_chat_history(point_approval, problem):
    approval = private_approval(point_approval)
    post = message(55, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=TOPIC))
    wire = PrivatePointRpc(approval, [post], member=problem != "not_member")
    if problem == "wrong_topic":
        post.reply_to.reply_to_msg_id = TOPIC + 1
    elif problem == "cross_chat_reply":
        post.reply_to.reply_to_peer_id = types.PeerChannel(200)
    elif problem == "public":
        wire.peer.username = "fixture_now_public"
    elif problem == "protected":
        wire.peer.noforwards = True
    with pytest.raises(PilotIntakeUnavailable, match="pilot_(peer_mismatch|message_changed)"):
        asyncio.run(read_approved_posts(MtprotoDirectory(wire, 17), approval, permitted, PRIVATE_INVITE))
    expected = [55] if problem in ("wrong_topic", "cross_chat_reply") else []
    assert wire.read_ids == expected
