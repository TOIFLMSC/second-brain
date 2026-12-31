"""Read Telegram source and forum metadata without exposing dialog messages."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from secrets import token_urlsafe
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from telethon import functions, types, utils

from second_brain.pilot_approval import private_origin
from second_brain.policy import AccessMode
from second_brain.telegram.directory import MAX_TOPIC_ID, DirectoryError, ResolvedSource
from second_brain.telegram.mtproto_directory import (
    MtprotoDirectory,
    channel_forbidden,
    public_usernames,
)
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.normalize import Peer, Role, public_handle
from second_brain.telegram.normalize import PeerKind as SourcePeerKind

PAGE_SIZE = 40
CURSOR_TTL = 300
MAX_ENTRIES = 512
MAX_SELECTION = 12
PRIVATE_HISTORY_SIZE = 20
PEER_LOOKUP_PAGES = 6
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


class PrivateHistoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    peer_id: PeerId
    topic_id: Annotated[int, Field(ge=1, le=MAX_TOPIC_ID, strict=True)]


class PrivateHistoryAccess(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_id: UUID
    source_id: UUID
    generation: int = Field(ge=1, le=MAX_TOPIC_ID, strict=True)
    session_digest: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)


class TextMark(BaseModel):
    start: int
    end: int
    kind: Literal["strong", "em", "code", "s", "u", "link"]
    href: str | None = Field(default=None, repr=False)


def text_marks(raw: types.Message) -> list[TextMark]:
    # Telegram offsets are UTF-16 units, the same indexing as JS String.slice.
    encoded = raw.message[:8192].encode("utf-16-le")
    spans: list[TextMark] = []
    for entity in (raw.entities or [])[:100]:
        start, end = entity.offset, entity.offset + entity.length
        if not 0 <= start < end <= len(encoded) // 2:
            continue
        try:
            text = encoded[start * 2:end * 2].decode("utf-16-le")
        except UnicodeDecodeError:
            continue
        kind: Literal["strong", "em", "code", "s", "u", "link"]
        href = None
        if isinstance(entity, types.MessageEntityBold):
            kind = "strong"
        elif isinstance(entity, types.MessageEntityItalic):
            kind = "em"
        elif isinstance(entity, (types.MessageEntityCode, types.MessageEntityPre)):
            kind = "code"
        elif isinstance(entity, types.MessageEntityStrike):
            kind = "s"
        elif isinstance(entity, types.MessageEntityUnderline):
            kind = "u"
        elif isinstance(entity, (types.MessageEntityTextUrl, types.MessageEntityUrl)):
            kind = "link"
            href = entity.url if isinstance(entity, types.MessageEntityTextUrl) else text
            if len(href) > 2048 or not href.isprintable() or "\\" in href or " " in href:
                continue
            try:
                parts = urlsplit(href)
                if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None:
                    continue
            except ValueError:
                continue
        else:
            continue
        spans.append(TextMark(start=start, end=end, kind=kind, href=href))
    return spans


class PrivateHistoryMessage(BaseModel):
    document_id: int | None = Field(default=None, repr=False, exclude_if=lambda value: value is None)
    marks: list[TextMark] | None = Field(default=None, repr=False, max_length=100, exclude_if=lambda v: v is None)
    id: int
    occurred_at: datetime
    origin: str
    body: str = Field(max_length=8192, repr=False)
    forwarded: bool
    reply_to: int | None
    reply_origin: str | None
    grouped_id: int | None = None
    # None for pre-OCR archives, zero for messages without an eligible photo.
    photo_id: int | None = Field(default=None, repr=False, exclude_if=lambda value: value is None)


class PrivateHistory(BaseModel):
    items: list[PrivateHistoryMessage] = Field(max_length=PRIVATE_HISTORY_SIZE)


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
    overlap: frozenset[int] = field(default_factory=frozenset, compare=False)


@dataclass(frozen=True)
class TopicOffset:
    date: datetime
    message_id: int
    topic_id: int
    consumed: int


@dataclass(frozen=True)
class PrivateHistoryPage:
    history: PrivateHistory
    newest: int | None
    oldest: int | None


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
                # A conflicting Channel must not override a denial in the same response.
                by_peer.update({
                    utils.get_peer_id(chat): chat for chat in result.chats
                    if isinstance(chat, types.ChannelForbidden)
                })
                seen = set(position.overlap) if position else set()
                matched: list[tuple[CatalogItem, types.Channel]] = []
                for dialog in result.dialogs:
                    if not isinstance(dialog, types.Dialog) or not isinstance(dialog.peer, types.PeerChannel):
                        continue
                    if dialog.peer.channel_id in seen:
                        continue
                    channel = by_peer.get(utils.get_peer_id(dialog.peer))
                    if not isinstance(channel, types.Channel):
                        continue
                    item = item_for(channel)
                    if item and channel.access_hash is not None and (
                        not query or query in item.title.casefold()
                        or (handle_query and any(handle_query in alias.casefold() for alias in public_usernames(channel)))
                    ):
                        matched.append((item, channel))
                        seen.add(channel.id)
                next_position = dialog_offset(result, by_peer, seen, position)
                if next_position is not None and next_position == position:
                    raise CatalogError(503, "telegram_catalog_unavailable")
                for item, channel in matched:
                    items.append(item)
                    self.remember(item, channel)
                del result, by_peer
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
        if channel_forbidden(response, address.channel_id):
            raise CatalogError(404, "telegram_catalog_source_unavailable")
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

    async def private_history(self, request: PrivateHistoryRequest) -> PrivateHistory:
        return (await self.private_history_page(request)).history

    async def private_address(self, request: PrivateHistoryRequest) -> types.InputChannel:
        identity = CatalogPeer(peer_id=request.peer_id, peer_kind="supergroup")
        key = identity.peer_kind, identity.peer_id
        remembered = self.channels.get(key)
        if remembered is None or remembered[1] <= monotonic():
            cursor = None
            for _ in range(PEER_LOOKUP_PAGES):
                page = await self.page(CatalogRequest(cursor=cursor))
                cursor = page.next_cursor
                if cursor is None or (key in self.channels and self.channels[key][1] > monotonic()):
                    break
            if cursor is not None and (key not in self.channels or self.channels[key][1] <= monotonic()):
                raise CatalogError(404, "telegram_topic_lookup_incomplete")

        async with self.lock:
            item, address = await self.refresh_peer(identity)
            unavailable = CatalogError(404, "telegram_topic_unavailable")
            if item.public or not item.forum:
                raise unavailable
            try:
                topics = await self.directory.forum_topics(address, request.topic_id)
            except DirectoryError as error:
                raise self.catalog_error(error) from None
            if not any(topic.id == request.topic_id for topic in topics):
                raise unavailable
            return address

    async def private_history_page(
        self, request: PrivateHistoryRequest, *, after: int = 0, before: int = 0, include_media: bool = False,
    ) -> PrivateHistoryPage:
        address = await self.private_address(request)
        async with self.lock:
            peer = Peer(address.channel_id, "", SourcePeerKind.SUPERGROUP, public=False, forum=True)
            result = await self.call(functions.messages.SearchRequest(
                types.InputPeerChannel(address.channel_id, address.access_hash),
                q="", filter=types.InputMessagesFilterEmpty(), min_date=None, max_date=None,
                offset_id=before, add_offset=0, limit=PRIVATE_HISTORY_SIZE, max_id=0, min_id=after, hash=0,
                top_msg_id=request.topic_id,
            ))
            history = private_history_messages(result, peer, request.topic_id, include_media=include_media)
            assert isinstance(result, (types.messages.ChannelMessages, types.messages.Messages,
                                       types.messages.MessagesSlice))
            ids = [
                message.id for message in result.messages
                if isinstance(message, (types.Message, types.MessageService, types.MessageEmpty))
                and ((isinstance(message.peer_id, types.PeerChannel) and message.peer_id.channel_id == peer.id)
                     or (isinstance(message, types.MessageEmpty) and message.peer_id is None))
                and after < message.id <= MAX_TOPIC_ID and (not before or message.id < before)
            ]
            accepted = history.model_copy(update={
                "items": [message for message in history.items if message.id in ids],
            })
            if not ids and result.messages:
                # Treat a repeated or mis-scoped page as a retryable failure.
                raise CatalogError(503, "telegram_topic_page_unavailable")
            return PrivateHistoryPage(accepted, max(ids, default=None), min(ids, default=None))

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


def private_history_messages(
    response: object, peer: Peer, topic_id: int, *, include_media: bool = False,
) -> PrivateHistory:
    if not isinstance(response, (types.messages.ChannelMessages, types.messages.Messages,
                                 types.messages.MessagesSlice)) or len(response.messages) > PRIVATE_HISTORY_SIZE:
        raise CatalogError(503, "telegram_catalog_unavailable")
    for chat in response.chats:
        if not isinstance(chat, (types.Channel, types.ChannelForbidden)) or chat.id != peer.id:
            continue
        if isinstance(chat, types.ChannelForbidden):
            raise CatalogError(404, "telegram_topic_unavailable")
        known_restriction = chat.noforwards or chat.restricted or chat.left or public_usernames(chat)
        if known_restriction or (not chat.min and (not chat.megagroup or not chat.forum or chat.monoforum)):
            raise CatalogError(404, "telegram_topic_unavailable")
    items: dict[int, PrivateHistoryMessage] = {}
    for raw in response.messages:
        if not isinstance(raw, types.Message) or raw.ttl_period or getattr(raw.media, "ttl_seconds", None):
            continue
        decoded = decode_message(raw, peer, 0, AccessMode.REFERENCE, revision_order=0)
        if (
            decoded is None or decoded.topic_id != topic_id or decoded.copy_protected
            or not 1 <= raw.id <= MAX_TOPIC_ID or "\0" in raw.message
            or (not raw.message.strip() and not (include_media and raw.media))
        ):
            continue
        reply = decoded.reply_to
        items[raw.id] = PrivateHistoryMessage(
            id=raw.id, occurred_at=decoded.occurred_at, origin=private_origin(peer.id, topic_id, raw.id),
            marks=text_marks(raw) if include_media else None,
            body=raw.message[:8192], forwarded=decoded.forwarded, reply_to=reply,
            reply_origin=private_origin(peer.id, topic_id, reply) if reply is not None else None,
            grouped_id=decoded.grouped_id,
            document_id=(raw.media.document.id if isinstance(raw.media, types.MessageMediaDocument)
                         and not raw.media.spoiler and isinstance(raw.media.document, types.Document)
                         else 0) if include_media else None,
            photo_id=(raw.media.photo.id if isinstance(raw.media, types.MessageMediaPhoto)
                      and not raw.media.spoiler and isinstance(raw.media.photo, types.Photo)
                      else 0) if include_media else None,
        )
    return PrivateHistory(items=sorted(items.values(), key=lambda message: message.id, reverse=True))


def dialog_offset(
    result: types.messages.Dialogs | types.messages.DialogsSlice, entities: dict, seen: set[int],
    prior: DialogOffset | None,
) -> DialogOffset | None:
    forbidden = (types.ChannelForbidden, types.ChatForbidden, types.CommunityForbidden)
    # A pinned page can be skipped once by requesting unpinned dialogs from the start.
    if (
        any(isinstance(dialog, types.Dialog) and dialog.pinned for dialog in result.dialogs)
        and all(
            isinstance(dialog, types.Dialog)
            and (dialog.pinned or isinstance(entities.get(utils.get_peer_id(dialog.peer)), forbidden))
            for dialog in result.dialogs
        )
    ):
        if prior is not None:
            raise CatalogError(503, "telegram_catalog_unavailable")
        if isinstance(result, types.messages.DialogsSlice) and len(result.dialogs) >= PAGE_SIZE:
            return DialogOffset(None, 0, types.InputPeerEmpty(), frozenset(seen))
    if not isinstance(result, types.messages.DialogsSlice) or len(result.dialogs) < PAGE_SIZE:
        return None
    dates = {(utils.get_peer_id(message.peer_id), message.id): message.date for message in result.messages
             if isinstance(message, (types.Message, types.MessageService))}
    # An earlier anchor can replay the tail, including channels without a dated top message.
    overlap: set[int] = set()
    for dialog in reversed(result.dialogs):
        if not isinstance(dialog, types.Dialog) or dialog.pinned:
            continue
        if isinstance(dialog.peer, types.PeerChannel) and dialog.peer.channel_id in seen:
            overlap.add(dialog.peer.channel_id)
        peer_id = utils.get_peer_id(dialog.peer)
        date = dates.get((peer_id, dialog.top_message))
        entity = entities.get(peer_id)
        # Telethon can convert forbidden entities into input peers despite lost access.
        if isinstance(entity, forbidden):
            continue
        if date is None or entity is None:
            continue
        try:
            peer = utils.get_input_peer(entity)
        except (TypeError, ValueError):
            continue
        return DialogOffset(date, dialog.top_message, peer, frozenset(overlap))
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
