"""Local, bounded screenshot recognition. Recognized text is evidence data."""

import asyncio
import math
import os
import re
import subprocess
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal, Protocol

from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from second_brain.analysis.local_process import bounded_stdout, local_environment
from second_brain.mlhub_link import Deferred, gate

IMAGE_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}
MAX_IMAGE_BYTES = 5 * 1024**2
MAX_PIXELS = 12_000_000
MAX_SIDE = 6_000
MAX_LINES = 256
MAX_LINE_CHARS = 1000
MAX_TEXT_CHARS = 16_000
MAX_TSV_BYTES = 512 * 1024
MIN_CONFIDENCE = 75
OCR_SECONDS = 12

LineText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_LINE_CHARS,
                           pattern=r"^[^\x00\r\n\t]+$"),
]


class OCRInputError(ValueError):
    """Image bytes or their extracted text are outside the accepted input bounds."""


class OCRUnavailable(RuntimeError):
    """The configured recognition engine did not finish normally."""


class ImageBox(BaseModel):
    model_config = ConfigDict(frozen=True)

    left: int = Field(ge=0)
    top: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class OCRLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: LineText
    box: ImageBox
    confidence: float | None = Field(ge=0, le=100)
    state: Literal["recognized", "needs_review", "verified"]


@dataclass(frozen=True)
class PreparedImage:
    width: int
    height: int
    png: bytes


@dataclass(frozen=True)
class Recognition:
    engine_version: str
    lines: tuple[OCRLine, ...]


class OCREngine(Protocol):
    def recognize(self, image: PreparedImage) -> Recognition: ...


def prepare_image(data: bytes | bytearray, media_type: str) -> PreparedImage:
    image_format = IMAGE_FORMATS.get(media_type)
    if not image_format or not data or len(data) > MAX_IMAGE_BYTES:
        raise OCRInputError("Unsupported image")
    try:
        with Image.open(BytesIO(data), formats=[image_format]) as source:
            width, height = source.size
            if max(width, height) > MAX_SIDE or width * height > MAX_PIXELS:
                raise OCRInputError("Image dimensions exceed the limit")
            if getattr(source, "is_animated", False):
                raise OCRInputError("Animated images are unsupported")
            oriented = ImageOps.exif_transpose(source)
            rgba = oriented.convert("RGBA")
            gray = Image.new("L", oriented.size, 255)
            gray.paste(rgba.convert("L"), mask=rgba.getchannel("A"))
            # Only decoded, re-encoded pixels reach the native process. The
            # new image has no EXIF, filenames, comments or embedded profiles.
            with BytesIO() as normalized:
                gray.save(normalized, format="PNG")
                return PreparedImage(gray.width, gray.height, normalized.getvalue())
    except OCRInputError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError, ValueError) as exc:
        raise OCRInputError("Invalid image") from exc


def validate_lines(lines: tuple[OCRLine, ...]) -> None:
    if not 1 <= len(lines) <= MAX_LINES or sum(len(line.text) + 1 for line in lines) > MAX_TEXT_CHARS:
        raise OCRInputError("Image has no usable text or exceeds the text limit")


def read_tsv(tsv: bytes, image: PreparedImage, *, allow_empty: bool = False) -> tuple[OCRLine, ...]:
    if len(tsv) > MAX_TSV_BYTES:
        raise OCRInputError("Recognition exceeded the output limit")
    groups: dict[tuple[int, int, int], list[OCRLine]] = {}
    seen_page = False
    try:
        rows = tsv.decode("utf-8").splitlines()
        if not rows or rows[0] != (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
        ):
            raise OCRUnavailable("Unexpected recognition output")
        for row in rows[1:]:
            columns = row.split("\t", 11)
            if len(columns) != 12:
                raise OCRUnavailable("Unexpected recognition row")
            if columns[0] == "1":
                if seen_page or tuple(map(int, columns[1:10])) != (
                    1, 0, 0, 0, 0, 0, 0, image.width, image.height,
                ):
                    raise OCRUnavailable("Recognition returned a different page")
                seen_page = True
            if columns[0] != "5" or not columns[11].strip():
                continue
            page, block, paragraph, line, word = map(int, columns[1:6])
            left, top, width, height = map(int, columns[6:10])
            confidence = float(columns[10])
            if (
                not seen_page or page != 1 or min(block, paragraph, line, word) < 1
                or not math.isfinite(confidence) or not 0 <= confidence <= 100
                or left < 0 or top < 0 or width <= 0 or height <= 0
                or left + width > image.width or top + height > image.height
            ):
                raise OCRUnavailable("Recognition returned invalid coordinates or confidence")
            groups.setdefault((block, paragraph, line), []).append(OCRLine(
                text=columns[11], box=ImageBox(left=left, top=top, width=width, height=height),
                confidence=confidence,
                state="recognized" if confidence >= MIN_CONFIDENCE else "needs_review",
            ))
        if len(groups) > MAX_LINES:
            raise OCRInputError("Recognition exceeded the line limit")
        result = []
        for words in groups.values():
            left = min(word.box.left for word in words)
            top = min(word.box.top for word in words)
            right = max(word.box.left + word.box.width for word in words)
            bottom = max(word.box.top + word.box.height for word in words)
            confidence = min(word.confidence for word in words if word.confidence is not None)
            text = " ".join(word.text for word in words)
            if len(text) > MAX_LINE_CHARS:
                raise OCRInputError("Recognized line exceeds the text limit")
            result.append(OCRLine(
                text=text, box=ImageBox(left=left, top=top, width=right-left, height=bottom-top),
                confidence=confidence,
                state="recognized" if confidence >= MIN_CONFIDENCE else "needs_review",
            ))
    except OCRInputError:
        raise
    except ValueError as exc:
        raise OCRUnavailable("Unexpected recognition output") from exc
    lines = tuple(result)
    if allow_empty and seen_page and not lines:
        return ()
    validate_lines(lines)
    return lines


class TesseractEngine:
    def __init__(self, executable: Path) -> None:
        if not executable.is_absolute() or (os.name == "nt" and executable.suffix.lower() != ".exe"):
            raise ValueError("Configure the absolute path to the native Tesseract executable")
        self.executable = executable
        self._version: str | None = None

    def _run(self, *args: str, data: bytes = b"") -> bytes:
        try:
            with gate("brain.ocr", "ocr", wait=False):
                return self._admitted(*args, data=data)
        except Deferred as exc:
            raise OCRUnavailable("Local ML paused") from exc

    def _admitted(self, *args: str, data: bytes = b"") -> bytes:
        try:
            result = subprocess.run(
                [str(self.executable), *args], input=data, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=tesseract_environment(), timeout=OCR_SECONDS, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise OCRUnavailable("Local OCR engine unavailable") from exc
        return result.stdout

    def recognize(self, image: PreparedImage) -> Recognition:
        if self._version is None:
            version = tesseract_version(self._run("--version"))
            languages = set(self._run("--list-langs").splitlines())
            if not {b"eng", b"rus"} <= languages:
                raise OCRUnavailable("Tesseract English and Russian models are required")
            self._version = version
        tsv = self._run("stdin", "stdout", "-l", "eng+rus", "--oem", "1", "--psm", "3", "tsv",
                        data=image.png)
        return Recognition(self._version, read_tsv(tsv, image))

    async def recognize_async(self, image: PreparedImage) -> Recognition:
        if self._version is None:
            version = tesseract_version(await self._run_async("--version"))
            languages = set((await self._run_async("--list-langs")).splitlines())
            if not {b"eng", b"rus"} <= languages:
                raise OCRUnavailable("Tesseract English and Russian models are required")
            self._version = version
        tsv = await self._run_async("stdin", "stdout", "-l", "eng+rus", "--oem", "1", "--psm", "3", "tsv",
                                    data=image.png)
        return Recognition(self._version, read_tsv(tsv, image, allow_empty=True))

    async def _run_async(self, *args: str, data: bytes = b"") -> bytes:
        permit = gate("brain.ocr", "ocr", wait=False)
        try:
            pending = asyncio.create_task(asyncio.to_thread(permit.__enter__))
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                await asyncio.to_thread(permit.__exit__, None, None, None)
                raise
        except Deferred as exc:
            raise OCRUnavailable("Local ML paused") from exc
        try:
            result = await self._native_async(*args, data=data)
        except BaseException as exc:
            await asyncio.to_thread(permit.__exit__, type(exc), exc, exc.__traceback__)
            raise
        await asyncio.to_thread(permit.__exit__, None, None, None)
        return result

    async def _native_async(self, *args: str, data: bytes = b"") -> bytes:
        try:
            result = await bounded_stdout(
                str(self.executable), *args, data=data, env=tesseract_environment(),
                seconds=OCR_SECONDS, output_limit=MAX_TSV_BYTES,
            )
        except OSError as exc:
            raise OCRUnavailable("Local OCR engine unavailable") from exc
        if result is None:
            raise OCRUnavailable("Local OCR engine unavailable")
        return result


def tesseract_environment() -> dict[str, str]:
    return {**local_environment("TESSDATA_PREFIX"), "OMP_THREAD_LIMIT": "1"}


def tesseract_version(output: bytes) -> str:
    match = re.match(rb"tesseract[ \t]+v?(5\.[0-9]+\.[0-9]+)[ \t\r\n+.-]", output)
    if match is None:
        raise OCRUnavailable("Tesseract 5 is required")
    return "tesseract-" + match[1].decode("ascii")
