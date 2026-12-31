"""Re-read an authorized Telegram publication before using its media bytes."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from time import monotonic
from typing import Protocol

from telethon import errors, functions, types
from telethon.client.downloads import _CdnRedirect

from second_brain.analysis.ocr import MAX_IMAGE_BYTES, MAX_PIXELS, MAX_SIDE
from second_brain.policy import AccessMode
from second_brain.telegram.directory import DirectoryError, access_reason
from second_brain.telegram.mtproto_directory import (
    TRANSPORT_COOLDOWN_SECONDS,
    MtprotoDirectory,
    channel_forbidden,
)
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.normalize import (
    Observation,
    PdfReference,
    Peer,
    PhotoReference,
    Role,
    SourceRule,
    normalize,
)
from second_brain.telegram.scoped_client import media_request_guard

CHUNK_SIZE = 128 * 1024
DOWNLOAD_SECONDS = 35
REFERENCE_ERRORS = (
    errors.FileReferenceEmptyError, errors.FileReferenceExpiredError,
    errors.FileReferenceInvalidError, errors.FilerefUpgradeNeededError,
)


class MediaUnavailable(ValueError):
    """The selected media could not be tied to the stored publication."""


class MediaStream(Protocol):
    def __aiter__(self) -> AsyncIterator[bytes | memoryview]: ...

    async def close(self) -> None: ...


class MediaClient(Protocol):
    def iter_download(
        self, file: object, *, limit: int, request_size: int, file_size: int, dc_id: int, offset: int = 0,
    ) -> MediaStream: ...


async def require_media_access(allowed: Callable[[], Awaitable[bool]], kind: str) -> None:
    if not await allowed():
        raise MediaUnavailable(f"{kind}_grant_changed")


def photo_size(photo: types.Photo) -> tuple[str, int]:
    candidates = []
    for size in photo.sizes:
        if isinstance(size, types.PhotoSize):
            length = size.size
        elif isinstance(size, types.PhotoSizeProgressive):
            length = max(size.sizes, default=0)
        else:
            continue
        if (
            0 < length <= MAX_IMAGE_BYTES and 0 < size.w <= MAX_SIDE and 0 < size.h <= MAX_SIDE
            and size.w * size.h <= MAX_PIXELS and size.type
        ):
            candidates.append((size.w * size.h, length, size.type))
    if not candidates:
        raise MediaUnavailable("unsupported_photo_size")
    _, length, thumbnail = max(candidates)
    return thumbnail, length


class MtprotoMedia:
    def __init__(self, directory: MtprotoDirectory, client: MediaClient) -> None:
        self.directory = directory
        self.client = client

    async def current_publication(
        self, rule: SourceRule, peer: Peer, message_id: int, grouped_id: int | None, kind: str,
        allowed: Callable[[], Awaitable[bool]],
    ) -> tuple[types.Message, Observation]:
        async def before_rpc() -> None:
            await require_media_access(allowed, kind)

        await before_rpc()
        channel = await self.directory.album_channel(rule, peer)
        if rule.role is Role.COLLECTION and rule.owner_id != self.directory.account_id:
            raise DirectoryError("scope_unavailable")
        if rule.topic_id is not None or rule.allowed_authors:
            found = await self.directory.describe(channel, rule.username, topic_id=rule.topic_id, before_rpc=before_rpc)
            if access_reason(rule, peer.kind, found) is not None:
                raise DirectoryError("scope_unavailable")
        await before_rpc()
        response = await self.directory.call(functions.channels.GetMessagesRequest(
            self.directory.input_channel(channel), [types.InputMessageID(message_id)],
        ))
        if channel_forbidden(response, peer.id):
            raise DirectoryError("not_public")
        if (
            not isinstance(response, (types.messages.ChannelMessages, types.messages.Messages))
            or getattr(response, "inexact", False) or len(response.messages) != 1
        ):
            raise MediaUnavailable(f"{kind}_message_changed")
        message = response.messages[0]
        decoded = decode_message(message, peer, 1, AccessMode.ANALYZE, revision_order=1)
        if (
            decoded is not None and decoded.copy_protected
            and decoded.message.message_id == message_id and decoded.grouped_id == grouped_id
            and normalize(replace(decoded, copy_protected=False), rule, peer, AccessMode.REFERENCE) is not None
        ):
            raise DirectoryError("message_copy_restricted")
        observation = normalize(decoded, rule, peer, AccessMode.ANALYZE) if decoded is not None else None
        if observation is None or not isinstance(message, types.Message):
            raise MediaUnavailable(f"{kind}_message_changed")
        return message, observation

    async def current_photo(
        self, rule: SourceRule, peer: Peer, ref: PhotoReference, allowed: Callable[[], Awaitable[bool]],
    ) -> types.Photo:
        message, observation = await self.current_publication(rule, peer, ref.message_id, ref.grouped_id, "photo", allowed)
        if (
            observation.photo != ref or not isinstance(message.media, types.MessageMediaPhoto)
            or not isinstance(message.media.photo, types.Photo)
        ):
            raise MediaUnavailable("photo_message_changed")
        await require_media_access(allowed, "photo")
        await self.directory.album_channel(rule, peer)
        return message.media.photo

    async def current_pdf(
        self, rule: SourceRule, peer: Peer, ref: PdfReference, allowed: Callable[[], Awaitable[bool]],
    ) -> types.Document:
        message, observation = await self.current_publication(rule, peer, ref.message_id, ref.grouped_id, "pdf", allowed)
        if (
            observation.pdf != ref or not isinstance(message.media, types.MessageMediaDocument)
            or not isinstance(message.media.document, types.Document)
        ):
            raise MediaUnavailable("pdf_message_changed")
        await require_media_access(allowed, "pdf")
        await self.directory.album_channel(rule, peer)
        return message.media.document

    async def read(
        self, rule: SourceRule, peer: Peer, ref: PhotoReference, allowed: Callable[[], Awaitable[bool]],
    ) -> bytearray:
        async with asyncio.timeout(DOWNLOAD_SECONDS):
            for attempt in range(2):
                photo = await self.current_photo(rule, peer, ref, allowed)
                thumbnail, expected = photo_size(photo)
                await require_media_access(allowed, "photo")
                try:
                    return await self.download(photo, thumbnail, expected, allowed)
                except REFERENCE_ERRORS:
                    if attempt:
                        raise DirectoryError("unavailable") from None
        raise DirectoryError("unavailable")

    async def read_pdf(
        self, rule: SourceRule, peer: Peer, ref: PdfReference, allowed: Callable[[], Awaitable[bool]],
    ) -> bytearray:
        async with asyncio.timeout(DOWNLOAD_SECONDS):
            for attempt in range(2):
                document = await self.current_pdf(rule, peer, ref, allowed)
                await require_media_access(allowed, "pdf")
                location = types.InputDocumentFileLocation(
                    document.id, document.access_hash, document.file_reference, "",
                )
                try:
                    return await self.download_media(location, ref.size, document.dc_id, "pdf", allowed)
                except REFERENCE_ERRORS:
                    if attempt:
                        raise DirectoryError("unavailable") from None
        raise DirectoryError("unavailable")

    async def download(
        self, photo: types.Photo, thumbnail: str, expected: int, allowed: Callable[[], Awaitable[bool]],
    ) -> bytearray:
        location = types.InputPhotoFileLocation(
            photo.id, photo.access_hash, photo.file_reference, thumbnail,
        )
        return await self.download_media(location, expected, photo.dc_id, "photo", allowed)

    async def download_media(
        self, location: object, expected: int, dc_id: int, kind: str, allowed: Callable[[], Awaitable[bool]],
        *, offset: int = 0, file_size: int | None = None, bounded_avatar: bool = False,
    ) -> bytearray:
        if offset < 0 or offset % CHUNK_SIZE or expected <= 0 or (file_size and offset + expected > file_size):
            raise MediaUnavailable("invalid_media_window")
        limit = (expected + CHUNK_SIZE - 1) // CHUNK_SIZE
        data = bytearray()

        async def before_rpc() -> None:
            await require_media_access(allowed, kind)

        prior_guard = media_request_guard.set(before_rpc)
        try:
            stream = self.client.iter_download(
                location, limit=limit, request_size=CHUNK_SIZE, file_size=file_size or expected, dc_id=dc_id,
                **({"offset": offset} if offset else {}),
            )
            try:
                iterator = aiter(stream)
                while True:
                    await require_media_access(allowed, kind)
                    chunk = await anext(iterator, None)
                    if chunk is None:
                        break
                    if len(data) + len(chunk) > expected:
                        raise MediaUnavailable(f"{kind}_size_mismatch")
                    data.extend(chunk)
            finally:
                # Telethon 1.46 can close before its iterator has a sender if initialization fails.
                with suppress(AttributeError):
                    await stream.close()
        except REFERENCE_ERRORS:
            raise
        except _CdnRedirect:
            raise MediaUnavailable(f"{kind}_cdn_unavailable") from None
        except MediaUnavailable:
            raise
        except errors.FloodWaitError as exc:
            self.directory.retry_after = max(self.directory.retry_after, monotonic() + exc.seconds)
            raise DirectoryError("rate_limited") from None
        except errors.InvalidBufferError as exc:
            if exc.code == 429:
                self.directory.retry_after = max(
                    self.directory.retry_after, monotonic() + TRANSPORT_COOLDOWN_SECONDS,
                )
                raise DirectoryError("rate_limited") from None
            raise DirectoryError("unavailable") from None
        except (errors.RPCError, errors.AuthKeyNotFound, errors.TypeNotFoundError, OSError, KeyError, ValueError):
            raise DirectoryError("unavailable") from None
        finally:
            media_request_guard.reset(prior_guard)
        if bounded_avatar and 0 < len(data) < expected:
            return data
        if len(data) != expected or bounded_avatar:
            raise MediaUnavailable(f"{kind}_size_mismatch")
        return data
