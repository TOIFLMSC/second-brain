"""Bounded Telegram metadata and reconciliation calls for the dedicated reader."""

from collections.abc import Awaitable, Callable
from time import monotonic

from telethon import errors, functions, types

from second_brain.policy import AccessMode
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import Choice, DirectoryError, ResolvedSource
from second_brain.telegram.mtproto_events import decode_difference
from second_brain.telegram.normalize import (
    EventKind,
    Peer,
    PeerKind,
    Role,
    SourceRule,
    Update,
    public_handle,
)
from second_brain.telegram.reader import ReadBatch

Rpc = Callable[[object], Awaitable[object]]
PAGE_SIZE = 50
MAX_PAGES = 4
TRANSPORT_COOLDOWN_SECONDS = 60


class MtprotoDirectory:
    def __init__(self, rpc: Rpc, account_id: int) -> None:
        self.rpc = rpc
        self.account_id = account_id
        self.retry_after = 0.0

    async def call(self, request: object) -> object:
        if monotonic() < self.retry_after:
            raise DirectoryError("rate_limited")
        try:
            return await self.rpc(request)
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
        except (errors.RPCError, ConnectionError, OSError):
            raise DirectoryError("unavailable") from None

    async def channel(self, username: str) -> types.Channel:
        try:
            canonical = public_handle(username)
        except ValueError:
            raise DirectoryError("not_public") from None
        resolved = await self.call(functions.contacts.ResolveUsernameRequest(canonical))
        if not isinstance(resolved, types.contacts.ResolvedPeer) or not isinstance(resolved.peer, types.PeerChannel):
            raise DirectoryError("not_public")
        for channel in resolved.chats:
            if not isinstance(channel, types.Channel) or channel.id != resolved.peer.channel_id or channel.min:
                continue
            names = {alias.username.casefold() for alias in channel.usernames or () if alias.active}
            if channel.username:
                names.add(channel.username.casefold())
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

    async def resolve(self, username: str) -> ResolvedSource:
        channel = await self.channel(username)
        peer = self.peer(username, channel)
        roles = self.roles(channel)
        topics: tuple[Choice, ...] = ()
        start = None
        if roles:
            address = self.input_channel(channel)
            current = await self.call(functions.channels.GetFullChannelRequest(address))
            if isinstance(current, types.messages.ChatFull) and isinstance(current.full_chat, types.ChannelFull):
                if current.full_chat.id != peer.id:
                    raise DirectoryError("unavailable")
                if isinstance(current.full_chat.pts, int) and 0 < current.full_chat.pts <= 2**31 - 1:
                    start = current.full_chat.pts
            if start is None:
                raise DirectoryError("unavailable")
            if channel.forum and Role.COLLECTION in roles:
                result = await self.call(functions.messages.GetForumTopicsRequest(
                    types.InputPeerChannel(address.channel_id, address.access_hash), None, 0, 0, 100,
                ))
                if isinstance(result, types.messages.ForumTopics):
                    topics = tuple(Choice(topic.id, topic.title) for topic in result.topics
                                   if isinstance(topic, types.ForumTopic) and topic.id > 0 and not topic.hidden)
        return ResolvedSource(peer, channel.title, roles, self.account_id if Role.COLLECTION in roles else None,
                              topics=topics, start_after=start)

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
        try:
            for _ in range(MAX_PAGES):
                response = await self.call(functions.updates.GetChannelDifferenceRequest(
                    address, types.ChannelMessagesFilterEmpty(), pts=verified, limit=PAGE_SIZE, force=False,
                ))
                page = decode_difference(response, peer, verified, mode)
                if not page.usable:
                    raise DirectoryError("unavailable")
                updates.extend(page.updates)
                observed = max(observed, page.observed)
                verified = page.verified
                if page.final:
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
                         track_transport=True, requested_after=after, has_more=has_more)
