"""Read Telegram source and forum metadata without exposing dialog messages."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from secrets import token_urlsafe
from time import monotonic
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import functions, types, utils

from second_brain.telegram.directory import MAX_TOPIC_ID, DirectoryError, ResolvedSource
from second_brain.telegram.mtproto_directory import MtprotoDirectory, public_usernames
from second_brain.telegram.normalize import Peer, Role, public_handle
from second_brain.telegram.normalize import PeerKind as SourcePeerKind

PAGE_SIZE = 40
CURSOR_TTL = 300
MAX_ENTRIES = 512
MAX_SELECTION = 12
PeerKind = Literal["channel", "supergroup"]
PeerId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
CursorValue = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32}$")]


class CatalogRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=160)
    cursor: CursorValue | None = None


class CatalogPeer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    peer_id: PeerId
    peer_kind: PeerKind


class TopicsRequest(CatalogPeer):
    cursor: CursorValue | None = None


class CatalogScope(CatalogPeer):
    username: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{3,31}$")] | None
    topic_id: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$")] | None

    @field_validator("topic_id")
    @classmethod
    def valid_topic(cls, value: str | None) -> str | None:
        if value is not None and int(value) > MAX_TOPIC_ID:
            raise ValueError("Invalid Telegram topic identifier")
        return value

    @field_validator("username")
    @classmethod
    def canonical_username(cls, value: str | None) -> str | None:
        return public_handle(value) if value is not None else None


class CatalogVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sources: list[CatalogScope] = Field(min_length=1, max_length=MAX_SELECTION)


class VerifiedCatalog(BaseModel):
    sources: list[ResolvedSource]


class CatalogItem(CatalogPeer):
    title: str
    username: str | None
    public: bool
    forum: bool


class CatalogPage(BaseModel):
    items: list[CatalogItem]
    next_cursor: CursorValue | None


class TopicItem(BaseModel):
    id: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$")]
    label: str


class TopicsPage(BaseModel):
    topics: list[TopicItem]
    next_cursor: CursorValue | None


class CatalogError(Exception):
    def __init__(
        self, status: int, code: str, *, retry_after: int | None = None, scope: CatalogScope | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.scope = scope

    def detail(self) -> dict[str, str | int]:
        detail: dict[str, str | int] = {"code": self.code}
        if self.retry_after is not None:
            detail["retry_after"] = self.retry_after
        if self.scope is not None:
            detail.update(peer_id=self.scope.peer_id, peer_kind=self.scope.peer_kind)
            if self.scope.topic_id is not None:
                detail["topic_id"] = self.scope.topic_id
        return detail


@dataclass(frozen=True)
class DialogOffset:
    date: datetime | None
    message_id: int
    peer: object


@dataclass(frozen=True)
class TopicOffset:
    date: datetime
    message_id: int
    topic_id: int
    consumed: int


@dataclass(frozen=True)
class CatalogCursor:
    binding: tuple[str, ...]
    offset: DialogOffset | TopicOffset
    expires: float


def item_for(channel: types.Channel) -> CatalogItem | None:
    if channel.left or channel.min or channel.noforwards or channel.restricted or channel.monoforum:
        return None
    if bool(channel.broadcast) == bool(channel.megagroup) or not 1 <= channel.id < 2**63:
        return None
    usernames = public_usernames(channel)
    username = usernames[0] if usernames else None
    forum = bool(channel.megagroup and channel.forum)
    if username is None and not forum:
        return None
    return CatalogItem(
        peer_id=str(channel.id), peer_kind="supergroup" if channel.megagroup else "channel",
        title=channel.title.replace("\0", "").strip()[:160], username=username,
        public=username is not None, forum=forum,
    )


class TelegramCatalog:
    """Keep offsets and selected peer identities within a single reader session."""

    def __init__(self, directory: MtprotoDirectory) -> None:
        self.directory = directory
        self.lock = asyncio.Lock()
        self.cursors: OrderedDict[str, CatalogCursor] = OrderedDict()
        self.channels: OrderedDict[tuple[str, str], tuple[types.InputChannel, float]] = OrderedDict()

    async def call(self, request: object) -> object:
        try:
            return await self.directory.call(request)
        except DirectoryError as error:
            raise self.catalog_error(error) from None

    def catalog_error(self, error: DirectoryError) -> CatalogError:
        if error.reason == "rate_limited":
            seconds = max(1, ceil(self.directory.retry_after - monotonic()))
            return CatalogError(429, "telegram_rate_limited", retry_after=seconds)
        if error.reason == "not_public":
            return CatalogError(404, "telegram_catalog_source_unavailable")
        if error.reason == "session_expired":
            return CatalogError(503, "telegram_session_unavailable")
        return CatalogError(503, "telegram_catalog_unavailable")

    def offset(self, token: str, binding: tuple[str, ...]) -> DialogOffset | TopicOffset:
        record = self.cursors.get(token)
        if record is None or record.binding != binding or record.expires <= monotonic():
            raise CatalogError(409, "stale_catalog_cursor")
        return record.offset

    def token(self, binding: tuple[str, ...], position: DialogOffset | TopicOffset) -> str:
        cursor_id = token_urlsafe(24)
        self.cursors[cursor_id] = CatalogCursor(binding, position, monotonic() + CURSOR_TTL)
        if len(self.cursors) > MAX_ENTRIES:
            self.cursors.popitem(last=False)
        return cursor_id

    def remember(self, item: CatalogItem, channel: types.Channel) -> None:
        if channel.access_hash is None:
            return
        key = item.peer_kind, item.peer_id
        self.channels[key] = (types.InputChannel(channel.id, channel.access_hash), monotonic() + CURSOR_TTL)
        self.channels.move_to_end(key)
        if len(self.channels) > MAX_ENTRIES:
            self.channels.popitem(last=False)

    async def page(self, request: CatalogRequest) -> CatalogPage:
        query = request.query.strip().casefold()
        handle_query = query.lstrip("@")
        binding = ("dialogs", query)
        async with self.lock:
            position = self.offset(request.cursor, binding) if request.cursor is not None else None
            if position is not None and not isinstance(position, DialogOffset):
                raise CatalogError(409, "stale_catalog_cursor")
            items: list[CatalogItem] = []
            # A matching source can lie after a page containing only personal dialogs.
            for _ in range(3):
                result = await self.call(functions.messages.GetDialogsRequest(
                    offset_date=position.date if position else None, offset_id=position.message_id if position else 0,
                    offset_peer=position.peer if position else types.InputPeerEmpty(), limit=PAGE_SIZE, hash=0,
                    exclude_pinned=position is not None,
                ))
                if not isinstance(result, (types.messages.Dialogs, types.messages.DialogsSlice)):
                    raise CatalogError(503, "telegram_catalog_unavailable")
                by_peer = {utils.get_peer_id(peer): peer for peer in (*result.chats, *result.users)
                           if not isinstance(peer, (types.ChatEmpty, types.UserEmpty))}
                for dialog in result.dialogs:
                    if not isinstance(dialog, types.Dialog) or not isinstance(dialog.peer, types.PeerChannel):
                        continue
                    channel = by_peer.get(utils.get_peer_id(dialog.peer))
                    if not isinstance(channel, types.Channel):
                        continue
                    item = item_for(channel)
                    if item and channel.access_hash is not None and (
                        not query or query in item.title.casefold()
                        or (handle_query and any(handle_query in alias.casefold() for alias in public_usernames(channel)))
                    ):
                        items.append(item)
                        self.remember(item, channel)
                next_position = dialog_offset(result, by_peer)
                del result, by_peer
                if next_position is not None and next_position == position:
                    raise CatalogError(503, "telegram_catalog_unavailable")
                position = next_position
                if items or position is None:
                    break
            return CatalogPage(items=items, next_cursor=self.token(binding, position) if position else None)

    async def refresh_peer(self, request: CatalogPeer) -> tuple[CatalogItem, types.InputChannel]:
        recorded = self.channels.get((request.peer_kind, request.peer_id))
        if recorded is None:
            raise CatalogError(404, "telegram_catalog_source_unavailable")
        if recorded[1] <= monotonic():
            raise CatalogError(409, "stale_catalog_cursor")
        address = recorded[0]
        response = await self.call(functions.channels.GetChannelsRequest([address]))
        if isinstance(response, (types.messages.Chats, types.messages.ChatsSlice)):
            for channel in response.chats:
                if isinstance(channel, types.Channel) and channel.id == address.channel_id:
                    item = item_for(channel)
                    if item and item.peer_kind == request.peer_kind and channel.access_hash is not None:
                        self.remember(item, channel)
                        return item, types.InputChannel(channel.id, channel.access_hash)
        raise CatalogError(404, "telegram_catalog_source_unavailable")

    async def topics(self, request: TopicsRequest) -> TopicsPage:
        binding = ("topics", request.peer_kind, request.peer_id)
        async with self.lock:
            position = self.offset(request.cursor, binding) if request.cursor is not None else None
            if position is not None and not isinstance(position, TopicOffset):
                raise CatalogError(409, "stale_catalog_cursor")
            item, address = await self.refresh_peer(request)
            if not item.forum:
                raise CatalogError(404, "telegram_catalog_source_unavailable")
            result = await self.call(functions.messages.GetForumTopicsRequest(
                types.InputPeerChannel(address.channel_id, address.access_hash),
                position.date if position else None, position.message_id if position else 0,
                position.topic_id if position else 0, PAGE_SIZE,
            ))
            if not isinstance(result, types.messages.ForumTopics):
                raise CatalogError(503, "telegram_catalog_unavailable")
            topics = [
                TopicItem(id=str(topic.id), label=topic.title.replace("\0", "").strip()[:160])
                for topic in result.topics
                if isinstance(topic, types.ForumTopic) and 0 < topic.id <= MAX_TOPIC_ID and not topic.hidden
            ]
            next_position = forum_offset(result, position)
            return TopicsPage(topics=topics, next_cursor=self.token(binding, next_position) if next_position else None)

    async def verify(self, request: CatalogVerification) -> VerifiedCatalog:
        sources = []
        async with self.lock:
            for selection in request.sources:
                try:
                    sources.append(await self.verify_selection(selection))
                except CatalogError as error:
                    if error.status in (404, 409):
                        raise CatalogError(409, "registration_scope_unavailable", scope=selection) from None
                    raise
        return VerifiedCatalog(sources=sources)

    async def verify_selection(self, selection: CatalogScope) -> ResolvedSource:
        unavailable = CatalogError(409, "registration_scope_unavailable", scope=selection)
        item, address = await self.refresh_peer(selection)
        topic_id = int(selection.topic_id) if selection.topic_id is not None else None
        if (item.username.casefold() if item.username is not None else None) != selection.username:
            raise unavailable
        if topic_id is not None and not item.forum:
            raise unavailable
        try:
            if selection.username is not None:
                found = await self.directory.resolve(selection.username, topic_id=topic_id)
                if found.peer.id != address.channel_id or found.peer.kind.value != item.peer_kind:
                    raise unavailable
                if topic_id is not None and not any(topic.id == topic_id for topic in found.topics):
                    raise unavailable
                return found
            if topic_id is None or not item.forum:
                raise unavailable
            topics = await self.directory.forum_topics(address, topic_id)
            if not any(topic.id == topic_id for topic in topics):
                raise unavailable
            # Membership permits metadata discovery. Processing authorization is separate.
            peer = Peer(address.channel_id, "", SourcePeerKind.SUPERGROUP, public=False, forum=True)
            return ResolvedSource(peer, item.title, (Role.COLLECTION,), topics=topics)
        except DirectoryError as error:
            raise self.catalog_error(error) from None


def dialog_offset(result: types.messages.Dialogs | types.messages.DialogsSlice, entities: dict) -> DialogOffset | None:
    if not isinstance(result, types.messages.DialogsSlice) or len(result.dialogs) < PAGE_SIZE:
        return None
    dates = {(utils.get_peer_id(message.peer_id), message.id): message.date for message in result.messages
             if isinstance(message, (types.Message, types.MessageService))}
    for dialog in reversed(result.dialogs):
        if not isinstance(dialog, types.Dialog) or dialog.pinned:
            continue
        peer_id = utils.get_peer_id(dialog.peer)
        date = dates.get((peer_id, dialog.top_message))
        entity = entities.get(peer_id)
        if date is None or entity is None:
            continue
        try:
            peer = utils.get_input_peer(entity)
        except (TypeError, ValueError):
            continue
        return DialogOffset(date, dialog.top_message, peer)
    if all(isinstance(dialog, types.Dialog) and dialog.pinned for dialog in result.dialogs):
        return DialogOffset(None, 0, types.InputPeerEmpty())
    raise CatalogError(503, "telegram_catalog_unavailable")


def forum_offset(result: types.messages.ForumTopics, prior: TopicOffset | None) -> TopicOffset | None:
    consumed = len(result.topics) + (prior.consumed if prior else 0)
    if result.count <= consumed:
        return None
    dates = {message.id: message.date for message in result.messages
             if isinstance(message, (types.Message, types.MessageService))}
    for topic in reversed(result.topics):
        if isinstance(topic, types.ForumTopic):
            date = dates.get(topic.top_message) or (topic.date if result.order_by_create_date else None)
            if date is not None and (prior is None or prior.topic_id != topic.id):
                return TopicOffset(date, topic.top_message, topic.id, consumed)
            break
    raise CatalogError(503, "telegram_catalog_unavailable")
