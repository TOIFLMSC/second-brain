"""Owner previews for visible research publications, separate from OCR and analysis leases."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import batched
from typing import Literal
from uuid import UUID

import httpx
from fastapi import HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from telethon import errors, functions, types

from second_brain.projects import active_confirmed_snapshots
from second_brain.research_library import archived_events, fingerprint, library, owner_view
from second_brain.settings import Settings
from second_brain.telegram.bridge import KEY_HEADER, Bridge
from second_brain.telegram.catalog import (
    PRIVATE_HISTORY_SIZE,
    CatalogError,
    PrivateHistoryAccess,
    PrivateHistoryMessage,
    PrivateHistoryRequest,
    TelegramCatalog,
    private_history_messages,
)
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.mtproto_directory import public_usernames
from second_brain.telegram.mtproto_media import (
    CHUNK_SIZE,
    MediaUnavailable,
    MtprotoMedia,
    photo_size,
)
from second_brain.telegram.normalize import Peer, PeerKind
from second_brain.telegram.topic_blocks import visible_items
from second_brain.telegram.topic_photos import matches_snapshot
from second_brain.telegram.topic_watch import WatchTarget, watch_state
from second_brain.telegram.topic_watch_models import TopicMessage
from second_brain.telegram_catalog import private_history_context

MAX_INLINE = 20 * 1024 * 1024
WINDOW = 2 * 1024 * 1024
HEADERS = {"Cache-Control": "private, no-store", "Cross-Origin-Resource-Policy": "same-origin",
           "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}
TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/webm"}


class AttachmentRequest(PrivateHistoryAccess):
    family: UUID
    asset: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    thumbnail: bool = False
    byte_range: str | None = Field(default=None, max_length=96)


@dataclass(frozen=True)
class Scope:
    target: WatchTarget
    account: int
    epoch: int
    entries: tuple[PrivateHistoryMessage, ...]


def scope(db: Session, settings: Settings, query: AttachmentRequest,
          previous: PrivateHistoryRequest | None = None) -> Scope:
    selected, journal, snapshot = private_history_context(db, settings, query, previous=previous)
    target = WatchTarget(query.workspace_id, query.source_id, query.generation, selected)
    with journal.guard_epoch(snapshot.epoch):
        state = watch_state(db, target)
        if not state or not state.reader_id:
            raise HTTPException(404, "Research unavailable")
        active = {(str(p.project_id), p.revision) for p in active_confirmed_snapshots(db, query.workspace_id)}
        groups = library(db, target, snapshot, active, detail_id=str(query.family),
                         archived=archived_events(settings.revocations, query.workspace_id))
        group = next((g for g in groups if g["id"] == str(query.family)), None)
        if not group or group.get("internal"):
            raise HTTPException(404, "Research unavailable")
        if (remote := db.info.get("remote_owner")) and not remote.allowed(group):
            raise HTTPException(403, "Access denied")
        group = owner_view([group])[0]
        latest = group["events"][-1]
        current = next(e for e in reversed(group["events"]) if not e["repeat"])
        ids = {m["message_id"] for e in (current, latest) for m in e["source_entries"]}
        rows = db.scalars(select(TopicMessage).where(
            TopicMessage.workspace_id == query.workspace_id, TopicMessage.source_id == query.source_id,
            TopicMessage.message_id.in_(ids)).order_by(TopicMessage.message_id))
        items = visible_items([PrivateHistoryMessage.model_validate(row.body) for row in rows], target, snapshot)
        if not ids or len(items) != len(ids):
            raise HTTPException(404, "Research unavailable")
        return Scope(target, state.reader_id, snapshot.epoch, tuple(items))


def proxy(db: Session, settings: Settings, query: AttachmentRequest) -> Response:
    """Drop API-side locks while waiting for the loopback reader to perform its own checks."""
    try:
        initial = scope(db, settings, query)
        db.rollback()
        bridge = Bridge.from_env()
        if not bridge:
            raise HTTPException(503, "Reader unavailable")
        result = httpx.post(bridge.url + "/catalog/research-media", json=query.model_dump(mode="json"),
                            headers={KEY_HEADER: bridge.key}, timeout=httpx.Timeout(50, connect=2),
                            trust_env=False, follow_redirects=False)
        if scope(db, settings, query, initial.target.scope) != initial:
            raise HTTPException(409, "Research changed")
        headers = {**HEADERS, **{name: result.headers[name] for name in ("content-range", "accept-ranges")
                                if name in result.headers}}
        if result.status_code == 416:
            return Response(status_code=416, headers=headers)
        if result.status_code not in (200, 206):
            raise HTTPException(result.status_code if result.status_code in (404, 409, 413, 429) else 503,
                                "Attachment unavailable")
        mime = result.headers.get("content-type", "")
        if mime not in (TYPES if query.asset else {"application/json"}) or len(result.content) > MAX_INLINE:
            raise HTTPException(502, "Invalid attachment")
        return Response(result.content, status_code=result.status_code, media_type=mime, headers=headers)
    except CatalogError:
        raise HTTPException(404, "Research unavailable") from None
    except (httpx.HTTPError, OSError, ValueError):
        raise HTTPException(503, "Reader unavailable") from None


@dataclass(frozen=True)
class File:
    location: object
    dc: int
    size: int
    mime: str


@dataclass(frozen=True)
class Asset:
    message: int
    key: str
    kind: Literal["photo", "video", "gif", "file", "avatar"]
    original: File | None
    thumb: File | None = None
    seconds: int | None = None
    name: str = ""

    def describe(self) -> dict:
        return {"message": self.message, "asset": self.key if self.original else None,
                "movie": bool(self.original and self.original.mime.startswith("video/")),
                "kind": self.kind, "thumbnail": bool(self.thumb), "duration": self.seconds, "name": self.name}


def thumbnail(media: types.Document | types.Photo) -> File | None:
    sizes = media.sizes if isinstance(media, types.Photo) else media.thumbs
    choices = [s for s in sizes or [] if isinstance(s, types.PhotoSize)
               and 0 < s.size <= 512_000 and 0 < max(s.w, s.h) <= 900 and s.type]
    if not choices:
        return None
    size = min(choices, key=lambda s: abs(max(s.w, s.h) - 480))
    cls = types.InputDocumentFileLocation if isinstance(media, types.Document) else types.InputPhotoFileLocation
    return File(cls(media.id, media.access_hash, media.file_reference, size.type), media.dc_id, size.size, "image/jpeg")


def attachment(msg: types.Message, *, analysis: bool = False) -> Asset | None:
    media = msg.media
    unsupported = Asset(msg.id, "", "file", None)
    if not media or isinstance(media, (types.MessageMediaEmpty, types.MessageMediaWebPage)):
        return None
    if getattr(media, "spoiler", False) or getattr(media, "ttl_seconds", None):
        return unsupported
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        photo = media.photo
        try:
            label, length = photo_size(photo)
        except MediaUnavailable:
            return unsupported
        file = File(types.InputPhotoFileLocation(photo.id, photo.access_hash, photo.file_reference, label),
                    photo.dc_id, length, "image/jpeg")
        return Asset(msg.id, fingerprint([msg.id, "photo", photo.id])[:32], "photo", file, thumbnail(photo))
    if not isinstance(media, types.MessageMediaDocument) or not isinstance(media.document, types.Document):
        return unsupported
    doc = media.document
    name = next((a.file_name[:120] for a in doc.attributes if isinstance(a, types.DocumentAttributeFilename)), "")
    if analysis and doc.mime_type in {
        "audio/ogg", "audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4", "audio/aac", "audio/flac",
        "audio/webm", "video/quicktime", "video/x-matroska", "application/pdf", "text/plain",
    } and doc.size > 0:
        original = File(types.InputDocumentFileLocation(doc.id, doc.access_hash, doc.file_reference, ""),
                        doc.dc_id, doc.size, doc.mime_type)
        return Asset(msg.id, fingerprint([msg.id, "doc", doc.id])[:32], "file", original)
    if doc.mime_type not in TYPES or not 0 < doc.size <= 2**33 or (
            doc.mime_type.startswith("image/") and doc.size > MAX_INLINE):
        return Asset(msg.id, "", "file", None, name=name)
    video = next((a for a in doc.attributes if isinstance(a, types.DocumentAttributeVideo)), None)
    animated = any(isinstance(a, types.DocumentAttributeAnimated) for a in doc.attributes)
    movie = doc.mime_type.startswith("video/")
    kind: Literal["photo", "gif", "video"] = (
        "gif" if doc.mime_type == "image/gif" or (movie and animated) else "video" if movie else "photo")
    original = File(types.InputDocumentFileLocation(doc.id, doc.access_hash, doc.file_reference, ""),
                    doc.dc_id, doc.size, doc.mime_type)
    return Asset(msg.id, fingerprint([msg.id, "doc", doc.id])[:32], kind, original, thumbnail(doc),
                 int(video.duration) if video else None)


def window(header: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", header)
    if not match or not any(match.groups()):
        raise ValueError("Invalid range")
    left, right = match.groups()
    start = int(left) if left else max(0, size - int(right))
    end = min(int(right) + 1, size) if left and right else size
    if not 0 <= start < end:
        raise ValueError("Unsatisfiable range")
    return start, min(end, start + WINDOW)


def valid_type(data: bytes, mime: str) -> bool:
    return {"image/jpeg": data.startswith(b"\xff\xd8\xff"), "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
            "image/webp": data[:4] == b"RIFF" and data[8:12] == b"WEBP",
            "image/gif": data.startswith((b"GIF87a", b"GIF89a")), "video/mp4": data[4:8] == b"ftyp",
            "video/webm": data.startswith(b"\x1aE\xdf\xa3")}.get(mime, False)


def avatar_asset(channel: types.Channel, address: types.InputChannel, forwarded_at: int = 0) -> Asset:
    peer = types.InputPeerChannel(address.channel_id, address.access_hash)
    name = channel.title[:128] if forwarded_at else ""
    if forwarded_at:
        peer = (types.InputPeerChannelFromMessage(peer, forwarded_at, channel.id)
                if channel.min or not channel.access_hash else types.InputPeerChannel(channel.id, channel.access_hash))
    if not isinstance(channel.photo, types.ChatPhoto):
        return Asset(forwarded_at, "", "avatar", None, name=name)
    photo = channel.photo
    location = types.InputPeerPhotoFileLocation(peer=peer, photo_id=photo.photo_id, big=False)
    return Asset(forwarded_at, fingerprint([channel.id, photo.photo_id])[:32], "avatar",
                 File(location, photo.dc_id, CHUNK_SIZE * 2, "image/jpeg"), name=name)


def forwarded_channel(msg: types.Message, channels: dict[int, types.Channel]) -> types.Channel | None:
    origin = msg.fwd_from.from_id if msg.fwd_from else None
    if not isinstance(origin, types.PeerChannel):
        return None
    channel = channels.get(origin.channel_id)
    if (channel and channel.broadcast and public_usernames(channel)
            and not channel.restricted and not channel.noforwards):
        return channel
    return None


async def resolve(catalog: TelegramCatalog, initial: Scope,
                  allowed: Callable[[], Awaitable[bool]], *, analysis: bool = False) -> list[Asset]:
    selected = initial.target.scope
    address = await catalog.private_address(selected)
    peer = Peer(address.channel_id, "", PeerKind.SUPERGROUP, public=False, forum=True)
    assets: list[Asset] = []
    for chunk in batched(initial.entries, PRIVATE_HISTORY_SIZE):
        if not await allowed():
            raise HTTPException(409, "Research changed")
        result = await catalog.call(functions.channels.GetMessagesRequest(
            address, [types.InputMessageID(item.id) for item in chunk],
        ))
        current = private_history_messages(result, peer, selected.topic_id, include_media=True)
        assert isinstance(result, (types.messages.ChannelMessages, types.messages.Messages,
                                   types.messages.MessagesSlice))
        live = {item.id: item for item in current.items}
        raw = {msg.id: msg for msg in result.messages if isinstance(msg, types.Message)}
        forbidden = {c.id for c in result.chats if isinstance(c, types.ChannelForbidden)}
        channels = {c.id: c for c in result.chats if isinstance(c, types.Channel) and c.id not in forbidden}
        for saved in chunk:
            msg = raw.get(saved.id)
            if not msg or saved.id not in live or not matches_snapshot(
                    saved, live[saved.id], bool(msg.edit_date), check_document=True):
                if analysis:
                    # A preview can fall back to a link. The worker must withhold the archived caption too.
                    raise CatalogError(409, "telegram_media_changed")
                assets.append(Asset(saved.id, "", "file", None))
                continue
            if item := attachment(msg, analysis=analysis):
                assets.append(item)
            if not analysis and saved.forwarded and (origin := forwarded_channel(msg, channels)):
                assets.append(avatar_asset(origin, address, saved.id))
        chat = channels.get(address.channel_id)
        if not analysis and chat and isinstance(chat.photo, types.ChatPhoto) and not any(a.message == 0 for a in assets):
            assets.append(avatar_asset(chat, address))
    return assets


async def serve(factory: sessionmaker[Session], settings: Settings, query: AttachmentRequest,
                catalog: TelegramCatalog, media: MtprotoMedia) -> Response:
    def verify(previous: PrivateHistoryRequest | None = None) -> Scope:
        with factory() as db:
            return scope(db, settings, query, previous)

    initial = await asyncio.to_thread(verify)
    if initial.account != media.directory.account_id:
        raise HTTPException(409, "Reader changed")

    def permitted() -> bool:
        with factory() as db:
            selected, _, snapshot = private_history_context(db, settings, query)
            state = watch_state(db, initial.target)
            return (selected == initial.target.scope and snapshot.epoch == initial.epoch
                    and state is not None and state.reader_id == initial.account == media.directory.account_id)

    async def allowed() -> bool:
        return await asyncio.to_thread(permitted)

    async def read() -> Response:
        assets = await resolve(catalog, initial, allowed)
        if not query.asset:
            return JSONResponse({"items": [a.describe() for a in assets]}, headers=HEADERS)
        asset = next((a for a in assets if a.key == query.asset), None)
        if asset is None or not (file := asset.thumb if query.thumbnail else asset.original):
            raise HTTPException(404, "Attachment unavailable")
        avatar = asset.kind == "avatar"
        start, end = 0, file.size
        headers = dict(HEADERS)
        partial = bool(query.byte_range and file.mime.startswith("video/"))
        if file.mime.startswith("video/"):
            headers["Accept-Ranges"] = "bytes"
        if partial:
            try:
                start, end = window(query.byte_range or "", file.size)
            except ValueError:
                return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{file.size}"})
            headers["Content-Range"] = f"bytes {start}-{end-1}/{file.size}"
        if end - start > MAX_INLINE:
            raise HTTPException(413, "Request a range")
        offset = start // CHUNK_SIZE * CHUNK_SIZE
        stop = min(file.size, (end + CHUNK_SIZE - 1) // CHUNK_SIZE * CHUNK_SIZE)
        data = await media.download_media(file.location, stop - offset, file.dc, "preview", allowed,
                                          offset=offset, file_size=file.size, bounded_avatar=avatar)
        if not offset and not valid_type(bytes(data[:16]), file.mime):
            raise HTTPException(409, "Unexpected media")
        return Response(bytes(data[start-offset:end-offset]), status_code=206 if partial else 200,
                        media_type=file.mime, headers=headers)

    try:
        async with asyncio.timeout(42):
            response = await read()
            if await asyncio.to_thread(verify, initial.target.scope) != initial:
                raise HTTPException(409, "Research changed")
            return response
    except (DirectoryError, errors.RPCError, MediaUnavailable, TimeoutError):
        raise HTTPException(503, "Media unavailable") from None
