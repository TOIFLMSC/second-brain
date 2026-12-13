"""Download one Bot API photo through the bot's pinned file endpoint."""

import asyncio
import json
import re
from collections.abc import Callable
from typing import Annotated

import httpx
from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, ValidationError

from second_brain.analysis.ocr import MAX_IMAGE_BYTES, MAX_PIXELS, MAX_SIDE

PHOTO_DOWNLOAD_SECONDS = 12
MAX_METADATA_BYTES = 8192
MAX_RENDITIONS = 10
FileIdentifier = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512, pattern=r"^[^\x00]+$")]
FileSize = Annotated[int, Field(strict=True, gt=0, le=2**52 - 1)]
PixelCount = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
PATH_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
ByteLength = re.compile(r"[1-9][0-9]{0,8}")


class PhotoUnavailable(ValueError):
    """The photo could not be used by the local reader."""


class PhotoAccessChanged(RuntimeError):
    """The verified recipient or permission changed during the operation."""


class PhotoSize(BaseModel):
    file_id: FileIdentifier
    file_unique_id: FileIdentifier
    width: PixelCount
    height: PixelCount
    file_size: FileSize | None = None


class FileMetadata(BaseModel):
    file_unique_id: FileIdentifier
    file_path: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512)]
    file_size: FileSize | None = None


PHOTO_SIZES = TypeAdapter(Annotated[list[PhotoSize], Field(strict=True, min_length=1, max_length=MAX_RENDITIONS)])


def select_photo(value: object) -> PhotoSize:
    try:
        sizes = PHOTO_SIZES.validate_python(value)
    except ValidationError:
        raise PhotoUnavailable("Invalid photo renditions") from None
    usable = [
        item for item in sizes
        if max(item.width, item.height) <= MAX_SIDE and item.width * item.height <= MAX_PIXELS
        and (item.file_size is None or item.file_size <= MAX_IMAGE_BYTES)
    ]
    if not usable:
        raise PhotoUnavailable("No rendition meets the image limits")
    return max(usable, key=lambda item: (item.width * item.height, item.width, item.file_unique_id))


async def read_bounded(
    response: httpx.Response, limit: int, expected: int | None = None, *, allowed: Callable[[], bool],
) -> bytearray:
    if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
        raise PhotoUnavailable("Unexpected Telegram file response")
    advertised = response.headers.get("content-length")
    if advertised is not None and not ByteLength.fullmatch(advertised):
        raise PhotoUnavailable("Invalid Telegram file size")
    declared = int(advertised) if advertised is not None else expected
    if declared is not None and (declared > limit or (expected is not None and declared != expected)):
        raise PhotoUnavailable("Telegram file exceeds the download limits")
    body = bytearray()
    chunks = response.aiter_raw()
    while True:
        if not allowed():
            raise PhotoAccessChanged
        chunk = await anext(chunks, None)
        if chunk is None:
            break
        if len(body) + len(chunk) > limit:
            raise PhotoUnavailable("Telegram file exceeds the download limits")
        body.extend(chunk)
    if not body or (declared is not None and len(body) != declared):
        raise PhotoUnavailable("Telegram file was incomplete")
    return body


def read_metadata(body: bytearray, photo: PhotoSize) -> FileMetadata:
    data = json.loads(body)
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise PhotoUnavailable("Telegram did not provide the photo")
    result = FileMetadata.model_validate(data.get("result"))
    parts = result.file_path.split("/")
    if (
        result.file_unique_id != photo.file_unique_id or len(parts) < 2
        or any(not PATH_SEGMENT.fullmatch(part) for part in parts)
        or (result.file_size is not None and result.file_size > MAX_IMAGE_BYTES)
        or (photo.file_size is not None and result.file_size is not None and result.file_size != photo.file_size)
    ):
        raise PhotoUnavailable("Telegram photo metadata differs from the accepted rendition")
    return result


async def download_photo(
    api: httpx.AsyncClient, files: httpx.AsyncClient, photo: PhotoSize, allowed: Callable[[], bool],
) -> bytearray:
    """Keep redirects disabled and file IDs out of URLs and public errors."""
    headers = {"Accept-Encoding": "identity"}
    try:
        async with asyncio.timeout(PHOTO_DOWNLOAD_SECONDS):
            if not allowed():
                raise PhotoAccessChanged
            async with api.stream(
                "POST", "getFile", json={"file_id": photo.file_id}, headers=headers, follow_redirects=False,
            ) as response:
                body = await read_bounded(response, MAX_METADATA_BYTES, allowed=allowed)
            metadata = read_metadata(body, photo)
            if not allowed():
                raise PhotoAccessChanged
            async with files.stream(
                "GET", metadata.file_path, headers=headers, follow_redirects=False,
            ) as response:
                return await read_bounded(response, MAX_IMAGE_BYTES, metadata.file_size or photo.file_size, allowed=allowed)
    except PhotoUnavailable:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError, RecursionError):
        raise PhotoUnavailable("Telegram photo cannot be downloaded") from None


def image_media_type(data: bytearray) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise PhotoUnavailable("Telegram photo format is unsupported")
