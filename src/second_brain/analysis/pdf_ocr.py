"""Recognize text-free pages of a validated PDF within a shared budget."""

import asyncio
import sys
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from second_brain.analysis.local_process import bounded_stdout, local_environment
from second_brain.analysis.ocr import (
    ImageBox,
    OCRInputError,
    OCRUnavailable,
    PreparedImage,
    Recognition,
    prepare_image,
)
from second_brain.analysis.pdf_render import MAX_RASTER_BYTES

MAX_SCAN_PAGES = 4
SCAN_SECONDS = 25
RENDER_SECONDS = 4


class PdfOcrLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    start: int
    end: int
    box: ImageBox
    confidence: float | None
    state: Literal["recognized", "needs_review", "verified"]


class PdfOcrPage(BaseModel):
    model_config = ConfigDict(frozen=True)

    page: int
    width: int
    height: int
    engine_version: str
    lines: tuple[PdfOcrLine, ...]


class AsyncOcrEngine(Protocol):
    async def recognize_async(self, image: PreparedImage) -> Recognition: ...


@dataclass(frozen=True)
class ScannedPage:
    width: int
    height: int
    recognition: Recognition


async def scan_pdf_pages(
    data: bytes, pages: Sequence[str], engine: AsyncOcrEngine, allowed: Callable[[], Awaitable[bool]],
) -> dict[int, ScannedPage] | None:
    blanks = [index for index, text in enumerate(pages) if not text]
    if len(blanks) > MAX_SCAN_PAGES:
        return None
    scanned = {}
    try:
        async with asyncio.timeout(SCAN_SECONDS):
            for index in blanks:
                if not await allowed():
                    return None
                raster = await bounded_stdout(
                    sys.executable, "-I", "-m", "second_brain.analysis.pdf_render", str(index), str(len(pages)),
                    data=data, env=local_environment(), seconds=RENDER_SECONDS, output_limit=MAX_RASTER_BYTES,
                )
                if not raster or not await allowed():
                    return None
                image = prepare_image(raster, "image/png")
                result = await engine.recognize_async(image)
                if not await allowed():
                    return None
                if result.lines:
                    scanned[index] = ScannedPage(image.width, image.height, result)
    except (TimeoutError, OSError, OCRInputError, OCRUnavailable):
        return None
    return scanned
