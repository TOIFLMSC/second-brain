"""Read a PDF text layer in a bounded child process."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import suppress
from io import BytesIO

from second_brain.analysis.pdf_limits import limit_memory

PDF_TYPE = "application/pdf"
MAX_PDF_BYTES = 4 * 1024 * 1024
MAX_PDF_PAGES = 40
MAX_PDF_EXTRACTED_CHARS = 32_000
MAX_PDF_RESULT_BYTES = 128 * 1024
PDF_PARSE_SECONDS = 3


async def extract_pdf_pages(data: bytes | bytearray) -> list[str] | None:
    if not data.startswith(b"%PDF-") or len(data) > MAX_PDF_BYTES:
        return None
    # The parser needs its installed packages and the platform loader.
    # Provider, source and database configuration stay in the parent.
    environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-m", "second_brain.analysis.pdf",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=environment, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        async with asyncio.timeout(PDF_PARSE_SECONDS):
            output, _ = await process.communicate(bytes(data))
    except TimeoutError:
        return None
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0 or not output or len(output) > MAX_PDF_RESULT_BYTES:
        return None
    try:
        pages = json.loads(output)
    except ValueError:
        return None
    if (
        not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PDF_PAGES
        or not all(isinstance(page, str) for page in pages)
        or sum(map(len, pages)) > MAX_PDF_EXTRACTED_CHARS
    ):
        return None
    return pages


def parse_pdf_body(data: bytes) -> list[str] | None:
    from pypdf import PdfReader, apply_configuration

    stream_limit = 4 * 1024 * 1024
    with apply_configuration(
        maximum_declared_stream_length=stream_limit,
        array_based_stream_maximum_output_length=stream_limit,
        jbig2_maximum_output_length=stream_limit,
        lzw_maximum_output_length=stream_limit,
        run_length_maximum_output_length=stream_limit,
        zlib_maximum_output_length=stream_limit,
        brotli_maximum_output_length=stream_limit,
        stream_filters_maximum_length=6,
        stream_decoding_work_maximum_length=2 * stream_limit,
        stream_parsing_work_maximum_count=200_000,
        page_tree_maximum_entries=500,
        page_tree_maximum_depth=20,
        page_tree_maximum_page_entries=10_000,
        xform_maximum_invocations_per_extraction=200,
        jbig2dec_binary=None,
        disable_legacy_handling=True,
    ), PdfReader(BytesIO(data), strict=True, xref_stream_maximum_entries=20_000) as reader:
        if reader.is_encrypted or not 1 <= len(reader.pages) <= MAX_PDF_PAGES:
            return None
        pages = []
        size = 0
        for page in reader.pages:
            content = page.get_contents()
            if content is not None and len(content.get_data()) > 256 * 1024:
                return None
            text = page.extract_text()
            size += len(text)
            if size > MAX_PDF_EXTRACTED_CHARS:
                return None
            pages.append(text)
        return pages


def main() -> None:
    limit_memory()
    data = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if not data.startswith(b"%PDF-") or len(data) > MAX_PDF_BYTES:
        return
    pages = parse_pdf_body(data)
    if pages is not None:
        output = json.dumps(pages, ensure_ascii=False).encode("utf-8")
        if len(output) <= MAX_PDF_RESULT_BYTES:
            sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
