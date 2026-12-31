import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from telethon import errors, functions, types

from second_brain.backup import create_key
from second_brain.policy import AccessMode
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import Choice, DirectoryError
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.mtproto_events import decode_difference, decode_raw
from second_brain.telegram.normalize import EventKind, MessageKey, Peer, PeerKind, Role, SourceRule
from second_brain.telegram.session_file import SessionFile

NOW = datetime(2026, 12, 12, tzinfo=UTC)
PEER = Peer(410, "fixture_feed", PeerKind.CHANNEL, public=True)


def message(message_id=55, *, peer=PEER, **fields):
    return types.Message(
        message_id, types.PeerChannel(peer.id), date=NOW, message="Synthetic Telegram example", **fields,
    )


def page(pts, *, messages=(), updates=(), final=True):
    return types.updates.ChannelDifference(pts, list(messages), list(updates), [], [], final=final)


def resolved(channel_id=PEER.id, **flags):
    channel = types.Channel(channel_id, "Synthetic feed", types.ChatPhotoEmpty(), NOW,
                            broadcast=True, username=PEER.username, access_hash=31, **flags)
    return types.contacts.ResolvedPeer(types.PeerChannel(channel_id), [channel], [])


def test_wire_revisions_and_delete_vector_have_distinct_coverage():
    post = message()
    new = types.UpdateNewChannelMessage(post, 42, 1)
    initial = decode_raw(new, PEER, AccessMode.ANALYZE)
    assert initial is not None and initial.coverage == VerifiedRange(41, 42)
    assert initial.updates[0].revision_order == 1
    assert decode_raw(types.UpdateNewChannelMessage(post, 0, 0), PEER, AccessMode.ANALYZE) is None
    assert decode_raw(new, replace(PEER, id=990), AccessMode.ANALYZE) is None
    edit = types.UpdateEditChannelMessage(message(edit_date=NOW), 43, 1)
    deleted = types.UpdateDeleteChannelMessages(PEER.id, [55, 56], 45, 2)
    result = decode_difference(page(45, messages=[post], updates=[edit, deleted]), PEER, 41, AccessMode.ANALYZE)
    assert result.verified == result.observed == 45
    assert [(item.position, item.revision_order) for item in result.updates] == [(45, 1), (43, 44), (45, None), (45, None)]
    assert result.updates[0].first_possible_position == 42
    assert {item.message.message_id for item in result.updates if item.kind is EventKind.DELETE} == {55, 56}


def test_missing_revision_and_truncated_difference_leave_explicit_gaps():
    edited = message(edit_date=NOW + timedelta(seconds=5))
    result = decode_difference(page(52, messages=[edited]), PEER, 41, AccessMode.ANALYZE)
    assert (result.verified, result.observed, result.updates, result.final) == (41, 52, (), True)
    dialog = types.Dialog(types.PeerChannel(PEER.id), 55, 52, 52, 0, 0, 0, 0,
                          types.PeerNotifySettings(), pts=52)
    too_long = types.updates.ChannelDifferenceTooLong(dialog, [edited], [], [], final=True)
    assert decode_difference(too_long, PEER, 41, AccessMode.ANALYZE) == result
    invalid_empty = types.updates.ChannelDifferenceEmpty(52, final=True)
    assert decode_difference(invalid_empty, PEER, 41, AccessMode.ANALYZE) == result
    assert decode_difference(page(52), PEER, 41, AccessMode.ANALYZE) == result
    dialog.peer = types.PeerChannel(PEER.id + 1)
    assert not decode_difference(too_long, PEER, 41, AccessMode.ANALYZE).usable
    edit = types.UpdateEditChannelMessage(edited, 52, 1)
    matched = decode_difference(page(52, messages=[edited], updates=[edit]), PEER, 41, AccessMode.ANALYZE)
    assert matched.verified == 52 and len(matched.updates) == 1 and matched.updates[0].revision_order == 53


def test_empty_delete_and_conflicting_updates_cannot_certify_a_page():
    empty_delete = types.UpdateDeleteChannelMessages(PEER.id, [], 52, 1)
    first = types.UpdateDeleteChannelMessages(PEER.id, [55], 52, 1)
    conflict = types.UpdateDeleteChannelMessages(PEER.id, [56], 52, 1)
    for rejected in (page(52, updates=[empty_delete]), page(52, updates=[first, conflict])):
        result = decode_difference(rejected, PEER, 41, AccessMode.REFERENCE)
        assert result.verified == 41 and result.observed == 52 and not result.updates
    exact_repeats = decode_difference(page(52, updates=[first, first]), PEER, 41, AccessMode.REFERENCE)
    assert exact_repeats.verified == 52 and len(exact_repeats.updates) == 1


def test_forum_reply_forward_and_restriction_do_not_promote_text():
    forum = replace(PEER, kind=PeerKind.SUPERGROUP, forum=True)
    direct = message(peer=forum, reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=40))
    reply = message(56, peer=forum, reply_to=types.MessageReplyHeader(
        forum_topic=True, reply_to_msg_id=55, reply_to_top_id=40,
    ), fwd_from=types.MessageFwdHeader(NOW, from_id=types.PeerChannel(991), channel_post=88))
    protected = message(57, peer=forum, noforwards=True)
    decoded = decode_difference(page(46, messages=[direct, reply, protected]), forum, 41, AccessMode.ANALYZE)
    parent, forwarded, locked = decoded.updates
    assert parent.topic_id == 40 and parent.reply_to is None
    assert forwarded.topic_id == 40 and forwarded.reply_to == 55
    assert forwarded.original == MessageKey(991, 88) and forwarded.text is None
    assert locked.copy_protected and locked.text is None
    reference = decode_difference(page(46, messages=[direct]), forum, 41, AccessMode.REFERENCE)
    assert reference.updates[0].text is None


def test_directory_rechecks_public_identity_and_uses_bounded_contiguous_pages():
    calls = []

    async def rpc(request):
        calls.append(request)
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved()
        if request.pts == 41:
            return page(42, messages=[message()], final=False)
        assert request.pts == 42
        edited = types.UpdateEditChannelMessage(message(edit_date=NOW), 43, 1)
        return page(43, updates=[edited])

    rule = SourceRule(PEER.id, PEER.username, Role.FEED, NOW - timedelta(seconds=1))
    result = asyncio.run(MtprotoDirectory(rpc, 10).reconcile(rule, PEER, 7, 41))
    assert result.verified == VerifiedRange(41, 43) and result.generation == 7
    assert [item.revision_order for item in result.updates] == [1, 44]
    assert all(item.text is None for item in result.updates)
    assert isinstance(calls[0], functions.contacts.ResolveUsernameRequest)
    assert isinstance(calls[-1], functions.contacts.ResolveUsernameRequest)
    assert all(request.limit == 50 and request.force is False for request in calls[1:-1])
    assert isinstance(calls[1].filter, types.ChannelMessagesFilterEmpty)

    async def reused(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved(PEER.id + 1)
        pytest.fail("A reassigned username must not request incoming publications")

    other = asyncio.run(MtprotoDirectory(reused, 10).reconcile(rule, PEER, 7, 41))
    assert other.peer.id != PEER.id and not other.updates


def test_nonmember_metadata_does_not_read_posts_and_flood_wait_throttles_all_calls():
    calls = []

    async def rpc(request):
        calls.append(request)
        assert isinstance(request, functions.contacts.ResolveUsernameRequest)
        return resolved(left=True)

    directory = MtprotoDirectory(rpc, 10)
    found = asyncio.run(directory.resolve(PEER.username, topic_id=1))
    assert found.start_after is None and not found.roles
    rule = SourceRule(PEER.id, PEER.username, Role.FEED, NOW)
    with pytest.raises(DirectoryError, match="scope_unavailable"):
        asyncio.run(directory.reconcile(rule, PEER, 7, 41))
    assert len(calls) == 2

    async def slow(request):
        calls.append(request)
        raise errors.FloodWaitError(request, capture=30)

    directory = MtprotoDirectory(slow, 10)
    for _ in range(2):
        with pytest.raises(DirectoryError, match="rate_limited"):
            asyncio.run(directory.resolve(PEER.username))
    assert len(calls) == 3


def test_forum_topic_lookup_is_exact_without_changing_discovery():
    address = types.InputChannel(PEER.id, 31)

    def topic(topic_id, *, hidden=False):
        return types.ForumTopic(
            topic_id, NOW, types.PeerChannel(PEER.id), f"Synthetic topic {topic_id}", 0, topic_id + 1,
            0, 0, 0, 0, 0, 0, types.PeerUser(10), types.PeerNotifySettings(), hidden=hidden,
        )

    async def rpc(request):
        assert request.peer.channel_id == PEER.id
        if isinstance(request, functions.messages.GetForumTopicsRequest):
            assert (request.offset_id, request.offset_topic, request.limit) == (0, 0, 100)
            return types.messages.ForumTopics(200, [topic(41)], [], [], [], 42)
        assert isinstance(request, functions.messages.GetForumTopicsByIDRequest)
        match request.topics:
            case [141]:
                topics = [topic(141), topic(999)]
            case [142]:
                topics = [topic(142, hidden=True)]
            case [143]:
                topics = [types.ForumTopicDeleted(143)]
            case [144]:
                raise errors.TopicDeletedError(request)
            case _:
                pytest.fail("Exact lookup must request only the selected topic")
        return types.messages.ForumTopics(len(topics), topics, [], [], [], 42)

    directory = MtprotoDirectory(rpc, 10)
    assert asyncio.run(directory.forum_topics(address, None)) == (Choice(41, "Synthetic topic 41"),)
    assert asyncio.run(directory.forum_topics(address, 141)) == (Choice(141, "Synthetic topic 141"),)
    for unavailable in (142, 143, 144, 2**31):
        assert asyncio.run(directory.forum_topics(address, unavailable)) == ()


def test_observed_deletions_survive_a_later_rpc_failure():
    async def rpc(request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            return resolved()
        if request.pts == 41:
            deleted = types.UpdateDeleteChannelMessages(PEER.id, [55, 56], 43, 2)
            return page(43, updates=[deleted], final=False)
        raise errors.FloodWaitError(request, capture=30)

    rule = SourceRule(PEER.id, PEER.username, Role.FEED, NOW)
    with pytest.raises(DirectoryError, match="rate_limited") as caught:
        asyncio.run(MtprotoDirectory(rpc, 10).reconcile(rule, PEER, 7, 41))
    assert [item.message.message_id for item in caught.value.deletions] == [55, 56]


def test_session_file_encrypts_and_never_overwrites(tmp_path):
    session = "Synthetic fixture for encryption only"
    key_path = tmp_path / "session.key"
    create_key(key_path)
    target = SessionFile(tmp_path / "session.sealed", key_path)
    target.write(session)
    assert session.encode() not in target.path.read_bytes()
    assert target.read() == session
    with pytest.raises(FileExistsError):
        target.write("A different synthetic fixture")
    other_key = tmp_path / "other.key"
    create_key(other_key)
    with pytest.raises(ValueError):
        SessionFile(target.path, other_key).read()
