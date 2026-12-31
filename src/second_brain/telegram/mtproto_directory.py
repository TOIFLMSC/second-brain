"""Bounded Telegram metadata and reconciliation calls for the dedicated reader."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic

from telethon import errors, functions, types

from second_brain.policy import AccessMode
from second_brain.telegram.album import MAX_ALBUM_MEMBERS, AlbumProbe
from second_brain.telegram.coverage import VerifiedRange, VerifiedSnapshot
from second_brain.telegram.directory import MAX_TOPIC_ID, Choice, DirectoryError, ResolvedSource
from second_brain.telegram.mtproto_events import channel_id, decode_difference, decode_message
from second_brain.telegram.normalize import (
    EventKind,
    Peer,
    PeerKind,
    Role,
    SourceRule,
    Update,
    normalize,
    public_handle,
)
from second_brain.telegram.reader import ReadBatch

Rpc = Callable[[object], Awaitable[object]]
PAGE_SIZE = 50
MAX_PAGES = 4
TRANSPORT_COOLDOWN_SECONDS = 60


def public_usernames(channel: types.Channel) -> tuple[str, ...]:
    primary = (channel.username,) if channel.username else ()
    return (*primary, *(alias.username for alias in channel.usernames or () if alias.active))


def channel_forbidden(response: object, peer_id: int) -> bool:
    return any(
        isinstance(chat, types.ChannelForbidden) and chat.id == peer_id
        for chat in getattr(response, "chats", None) or ()
    )


class MtprotoDirectory:
    def __init__(self, rpc: Rpc, account_id: int) -> None:
        self.rpc = rpc
        self.account_id = account_id
        self.retry_after = 0.0

    async def call(self, request: object) -> object:
        if monotonic() < self.retry_after:
            raise DirectoryError("rate_limited")
        try:
            response = await self.rpc(request)
        except errors.FloodWaitError as exc:
            self.retry_after = max(self.retry_after, monotonic() + exc.seconds)
            raise DirectoryError("rate_limited") from None
        except errors.InvalidBufferError as exc:
            if exc.code == 429:
                self.retry_after = max(self.retry_after, monotonic() + TRANSPORT_COOLDOWN_SECONDS)
                raise DirectoryError("rate_limited") from None
            raise DirectoryError("unavailable") from None
        except (
            errors.AuthKeyNotFound, errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
            errors.AuthKeyDuplicatedError,
        ):
            raise DirectoryError("session_expired") from None
        except (errors.UsernameInvalidError, errors.UsernameNotOccupiedError, errors.ChannelPrivateError,
                errors.ChannelInvalidError, errors.ChannelPublicGroupNaError):
            raise DirectoryError("not_public") from None
        except errors.TopicDeletedError:
            raise DirectoryError(
                "topic_unavailable" if isinstance(request, functions.messages.GetForumTopicsByIDRequest) else "unavailable"
            ) from None
        except (errors.RPCError, errors.TypeNotFoundError, ConnectionError, OSError):
            raise DirectoryError("unavailable") from None
        if (
            isinstance(request, (functions.messages.GetForumTopicsRequest, functions.messages.GetForumTopicsByIDRequest))
            and isinstance(request.peer, types.InputPeerChannel)
            and channel_forbidden(response, request.peer.channel_id)
        ):
            raise DirectoryError("not_public")
        return response

    async def channel(self, username: str) -> types.Channel:
        try:
            canonical = public_handle(username)
        except ValueError:
            raise DirectoryError("not_public") from None
        resolved = await self.call(functions.contacts.ResolveUsernameRequest(canonical))
        if not isinstance(resolved, types.contacts.ResolvedPeer) or not isinstance(resolved.peer, types.PeerChannel):
            raise DirectoryError("not_public")
        if channel_forbidden(resolved, resolved.peer.channel_id):
            raise DirectoryError("not_public")
        for channel in resolved.chats:
            if not isinstance(channel, types.Channel) or channel.id != resolved.peer.channel_id or channel.min:
                continue
            names = {name.casefold() for name in public_usernames(channel)}
            if canonical in names and bool(channel.broadcast) != bool(channel.megagroup) and not channel.monoforum:
                return channel
        raise DirectoryError("not_public")

    @staticmethod
    def peer(username: str, channel: types.Channel) -> Peer:
        return Peer(
            channel.id, public_handle(username), PeerKind.CHANNEL if channel.broadcast else PeerKind.SUPERGROUP,
            public=True, forum=bool(channel.forum), copy_protected=bool(channel.noforwards or channel.restricted),
        )

    @staticmethod
    def input_channel(channel: types.Channel) -> types.InputChannel:
        if channel.left or channel.access_hash is None:
            raise DirectoryError("unavailable")
        return types.InputChannel(channel.id, channel.access_hash)

    @staticmethod
    def roles(channel: types.Channel) -> tuple[Role, ...]:
        if channel.left or channel.access_hash is None or channel.noforwards or channel.restricted:
            return ()
        if channel.creator or channel.admin_rights is not None:
            if channel.broadcast and (channel.creator or channel.admin_rights and channel.admin_rights.post_messages):
                return (Role.FEED, Role.COLLECTION, Role.EDITORIAL)
            return (Role.FEED, Role.COLLECTION)
        return (Role.FEED,)

    async def resolve(self, username: str, *, topic_id: int | None = None) -> ResolvedSource:
        channel = await self.channel(username)
        return await self.describe(channel, username, topic_id=topic_id)

    async def describe(
        self, channel: types.Channel, username: str, *, topic_id: int | None = None,
        before_rpc: Callable[[], Awaitable[None]] | None = None,
    ) -> ResolvedSource:
        peer = self.peer(username, channel)
        roles = self.roles(channel)
        topics: tuple[Choice, ...] = ()
        start = None
        if roles:
            address = self.input_channel(channel)
            if before_rpc is not None:
                await before_rpc()
            current = await self.call(functions.channels.GetFullChannelRequest(address))
            if channel_forbidden(current, peer.id):
                raise DirectoryError("not_public")
            if isinstance(current, types.messages.ChatFull) and isinstance(current.full_chat, types.ChannelFull):
                if current.full_chat.id != peer.id:
                    raise DirectoryError("unavailable")
                if isinstance(current.full_chat.pts, int) and 0 < current.full_chat.pts <= 2**31 - 1:
                    start = current.full_chat.pts
            if start is None:
                raise DirectoryError("unavailable")
            if channel.forum and (Role.COLLECTION in roles or topic_id is not None):
                if before_rpc is not None:
                    await before_rpc()
                topics = await self.forum_topics(address, topic_id)
        return ResolvedSource(peer, channel.title, roles, self.account_id if Role.COLLECTION in roles else None,
                              topics=topics, start_after=start)

    async def forum_topics(self, address: types.InputChannel, topic_id: int | None) -> tuple[Choice, ...]:
        peer = types.InputPeerChannel(address.channel_id, address.access_hash)
        if topic_id is None:
            result = await self.call(functions.messages.GetForumTopicsRequest(peer, None, 0, 0, 100))
        else:
            if not 0 < topic_id <= MAX_TOPIC_ID:
                return ()
            try:
                result = await self.call(functions.messages.GetForumTopicsByIDRequest(peer, [topic_id]))
            except DirectoryError as error:
                if error.reason == "topic_unavailable":
                    return ()
                raise
            if not isinstance(result, types.messages.ForumTopics):
                raise DirectoryError("unavailable")
        if not isinstance(result, types.messages.ForumTopics):
            return ()
        return tuple(Choice(topic.id, topic.title) for topic in result.topics if (
            isinstance(topic, types.ForumTopic) and 0 < topic.id <= MAX_TOPIC_ID and not topic.hidden
            and (topic_id is None or topic.id == topic_id)
        ))

    async def confirm_album(
        self, rule: SourceRule, peer: Peer, probe: AlbumProbe, *, mode: AccessMode,
    ) -> tuple[Update, ...] | None:
        members = set(probe.member_ids)
        if (
            len(probe.member_ids) != MAX_ALBUM_MEMBERS or len(members) != MAX_ALBUM_MEMBERS
            or any(not 0 < message <= 2**31 - 1 for message in members)
            or {item.message_id for item in probe.pending} - members
        ):
            return None
        channel = await self.album_channel(rule, peer)
        response = await self.call(functions.channels.GetMessagesRequest(
            self.input_channel(channel), [types.InputMessageID(message) for message in probe.member_ids],
        ))
        if channel_forbidden(response, peer.id):
            raise DirectoryError("not_public")
        await self.album_channel(rule, peer)
        if (
            not isinstance(response, types.messages.ChannelMessages) or response.inexact
            or response.pts != probe.through or response.count != MAX_ALBUM_MEMBERS
        ):
            return None
        found = {}
        for message in response.messages:
            if (
                isinstance(message, (types.MessageEmpty, types.MessageService))
                or not isinstance(message, types.Message) or channel_id(message) != peer.id
                or message.id not in members or message.id in found or message.grouped_id != probe.grouped_id
                or not isinstance(message.media, (types.MessageMediaPhoto, types.MessageMediaDocument))
            ):
                return None
            metadata = decode_message(message, peer, probe.through, AccessMode.REFERENCE, revision_order=1)
            if metadata is None or normalize(
                replace(metadata, copy_protected=False), rule, peer, AccessMode.REFERENCE,
            ) is None:
                return None
            if metadata.copy_protected:
                raise DirectoryError("message_copy_restricted")
            found[message.id] = message
        if found.keys() != members:
            return None
        updates = []
        for item in probe.pending:
            message = found[item.message_id]
            edit = message.edit_date
            if edit is not None and (item.revision_order is None or edit.utcoffset() is None):
                return None
            if (edit.astimezone(UTC).isoformat() if edit is not None else None) != item.edited_at:
                return None
            decoded = decode_message(
                message, peer, item.latest, mode, revision_order=item.revision_order or 1,
                first_possible_position=item.first,
            )
            if decoded is None:
                return None
            updates.append(decoded)
        return tuple(updates)

    async def album_channel(self, rule: SourceRule, peer: Peer) -> types.Channel:
        channel = await self.channel(rule.username)
        actual = self.peer(rule.username, channel)
        if actual.id != peer.id:
            raise DirectoryError("address_reassigned")
        if actual.copy_protected:
            raise DirectoryError("copy_restricted")
        if actual != peer or rule.role not in self.roles(channel):
            raise DirectoryError("scope_unavailable")
        return channel

    async def reconcile(
        self, rule: SourceRule, peer: Peer, generation: int, after: int | None, *,
        mode: AccessMode = AccessMode.REFERENCE,
    ) -> ReadBatch:
        channel = await self.channel(rule.username)
        actual = self.peer(rule.username, channel)
        if actual != peer:
            return ReadBatch(actual, generation, ())
        if rule.role not in self.roles(channel):
            raise DirectoryError("scope_unavailable")
        if after is None or after < 1:
            # A ready source has a baseline obtained at registration, before receiving content.
            raise DirectoryError("unavailable")
        address = self.input_channel(channel)
        verified = observed = after
        updates: list[Update] = []
        has_more = False
        snapshot = None
        try:
            for _ in range(MAX_PAGES):
                requested_at = datetime.now(UTC)
                response = await self.call(functions.updates.GetChannelDifferenceRequest(
                    address, types.ChannelMessagesFilterEmpty(), pts=verified, limit=PAGE_SIZE, force=False,
                ))
                received_at = datetime.now(UTC)
                denied = channel_forbidden(response, peer.id)
                page = decode_difference(response, peer, verified, AccessMode.REFERENCE if denied else mode)
                if denied:
                    # Preserve explicit removals only. The page cannot certify a new position.
                    updates.extend(item for item in page.updates if item.kind is EventKind.DELETE)
                    raise DirectoryError("not_public")
                if not page.usable:
                    raise DirectoryError("unavailable")
                updates.extend(page.updates)
                observed = max(observed, page.observed)
                verified = page.verified
                if page.final:
                    if verified == observed and requested_at <= received_at:
                        snapshot = VerifiedSnapshot(requested_at, received_at, verified)
                    break
            else:
                has_more = True
            latest = await self.channel(rule.username)
            actual = self.peer(rule.username, latest)
            if actual.id != peer.id:
                raise DirectoryError("address_reassigned")
            if actual != peer or rule.role not in self.roles(latest):
                raise DirectoryError("scope_unavailable")
        except DirectoryError as exc:
            deletions = tuple(item for item in updates if item.kind is EventKind.DELETE)
            if deletions:
                raise DirectoryError(exc.reason, deletions=deletions) from exc
            raise
        proof = VerifiedRange(after, verified) if verified > after else None
        return ReadBatch(actual, generation, tuple(updates), verified=proof, observed_through=observed,
                         track_transport=True, requested_after=after, has_more=has_more, snapshot=snapshot)
