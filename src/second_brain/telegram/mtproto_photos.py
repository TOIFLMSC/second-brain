"""Re-read one authorized Telegram publication before using its photo bytes."""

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
from second_brain.telegram.mtproto_directory import TRANSPORT_COOLDOWN_SECONDS, MtprotoDirectory
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.normalize import Peer, PhotoReference, Role, SourceRule, normalize

CHUNK_SIZE = 128 * 1024
DOWNLOAD_SECONDS = 35
REFERENCE_ERRORS = (
    errors.FileReferenceEmptyError, errors.FileReferenceExpiredError,
    errors.FileReferenceInvalidError, errors.FilerefUpgradeNeededError,
)


class PhotoUnavailable(ValueError):
    """The selected media could not be tied to the stored publication."""


class PhotoStream(Protocol):
    def __aiter__(self) -> AsyncIterator[bytes | memoryview]: ...

    async def close(self) -> None: ...


class PhotoClient(Protocol):
    def iter_download(
        self, file: object, *, limit: int, request_size: int, file_size: int, dc_id: int,
    ) -> PhotoStream: ...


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
        raise PhotoUnavailable("unsupported_photo_size")
    _, length, thumbnail = max(candidates)
    return thumbnail, length


class MtprotoPhotos:
    def __init__(self, directory: MtprotoDirectory, client: PhotoClient) -> None:
        self.directory = directory
        self.client = client

    async def current_photo(self, rule: SourceRule, peer: Peer, ref: PhotoReference) -> types.Photo:
        channel = await self.directory.album_channel(rule, peer)
        if rule.role is Role.COLLECTION and rule.owner_id != self.directory.account_id:
            raise DirectoryError("scope_unavailable")
        if rule.topic_id is not None or rule.allowed_authors:
            found = await self.directory.describe(channel, rule.username)
            if access_reason(rule, peer.kind, found) is not None:
                raise DirectoryError("scope_unavailable")
        response = await self.directory.call(functions.channels.GetMessagesRequest(
            self.directory.input_channel(channel), [types.InputMessageID(ref.message_id)],
        ))
        if (
            not isinstance(response, (types.messages.ChannelMessages, types.messages.Messages))
            or getattr(response, "inexact", False) or len(response.messages) != 1
        ):
            raise PhotoUnavailable("photo_message_changed")
        message = response.messages[0]
        decoded = decode_message(message, peer, 1, AccessMode.ANALYZE, revision_order=1)
        if (
            decoded is not None and decoded.copy_protected
            and decoded.message.message_id == ref.message_id and decoded.grouped_id == ref.grouped_id
            and normalize(replace(decoded, copy_protected=False), rule, peer, AccessMode.REFERENCE) is not None
        ):
            raise DirectoryError("message_copy_restricted")
        observation = normalize(decoded, rule, peer, AccessMode.ANALYZE) if decoded is not None else None
        if (
            observation is None or observation.photo != ref
            or not isinstance(message, types.Message) or not isinstance(message.media, types.MessageMediaPhoto)
            or not isinstance(message.media.photo, types.Photo)
        ):
            raise PhotoUnavailable("photo_message_changed")
        await self.directory.album_channel(rule, peer)
        return message.media.photo

    async def read(
        self, rule: SourceRule, peer: Peer, ref: PhotoReference, allowed: Callable[[], Awaitable[bool]],
    ) -> bytearray:
        async with asyncio.timeout(DOWNLOAD_SECONDS):
            for attempt in range(2):
                if not await allowed():
                    raise PhotoUnavailable("photo_grant_changed")
                photo = await self.current_photo(rule, peer, ref)
                thumbnail, expected = photo_size(photo)
                if not await allowed():
                    raise PhotoUnavailable("photo_grant_changed")
                try:
                    return await self.download(photo, thumbnail, expected)
                except REFERENCE_ERRORS:
                    if attempt:
                        raise DirectoryError("unavailable") from None
        raise DirectoryError("unavailable")

    async def download(self, photo: types.Photo, thumbnail: str, expected: int) -> bytearray:
        location = types.InputPhotoFileLocation(
            photo.id, photo.access_hash, photo.file_reference, thumbnail,
        )
        limit = (expected + CHUNK_SIZE - 1) // CHUNK_SIZE
        data = bytearray()
        try:
            stream = self.client.iter_download(
                location, limit=limit, request_size=CHUNK_SIZE, file_size=expected, dc_id=photo.dc_id,
            )
            try:
                async for chunk in stream:
                    if len(data) + len(chunk) > expected:
                        raise PhotoUnavailable("photo_size_mismatch")
                    data.extend(chunk)
            finally:
                # Telethon 1.46 can close before its iterator has a sender if initialization fails.
                with suppress(AttributeError):
                    await stream.close()
        except REFERENCE_ERRORS:
            raise
        except _CdnRedirect:
            raise PhotoUnavailable("photo_cdn_unavailable") from None
        except PhotoUnavailable:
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
        if len(data) != expected:
            raise PhotoUnavailable("photo_size_mismatch")
        return data
