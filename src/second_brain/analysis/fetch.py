"""Read a bounded public text document from an explicitly enabled host."""

import asyncio
import os
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from html.parser import HTMLParser
from ipaddress import IPv6Address, ip_address, ip_network
from pathlib import Path
from threading import BoundedSemaphore, Thread
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from second_brain.analysis.ocr import TesseractEngine
from second_brain.analysis.pdf import MAX_PDF_BYTES, PDF_TYPE, extract_pdf_pages
from second_brain.analysis.pdf_ocr import (
    SCAN_SECONDS,
    AsyncOcrEngine,
    PdfOcrLine,
    PdfOcrPage,
    scan_pdf_pages,
)

MAX_BYTES = 128 * 1024
MAX_TEXT = 16_000
MAX_DOCUMENTS = 2
MAX_REDIRECTS = 2
FETCH_SECONDS = 8
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}")
HTTPS_LINK = re.compile(r"""(?i)\bhttps://[^\s<>"']+""")
REDIRECTS = {301, 302, 303, 307, 308}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
TEXT_TYPES = HTML_TYPES | {"text/plain", "text/markdown"}
PDF_HEADER = re.compile(rb"%PDF-[0-9]+\.[0-9]+(?=[\r\n]|$)")
TRANSLATED = tuple(ip_network(value) for value in ("64:ff9b::/96", "64:ff9b:1::/48"))
DNS_SLOTS = BoundedSemaphore(2)


class PdfPageSpan(BaseModel):
    model_config = ConfigDict(frozen=True)

    page: int
    start: int
    end: int


@dataclass(frozen=True)
class DocumentBody:
    media_type: str
    text: str
    pdf_pages: tuple[PdfPageSpan, ...] = ()
    pdf_ocr_pages: tuple[PdfOcrPage, ...] = ()
    pdf_scan_checked: bool = False


@dataclass(frozen=True)
class FetchedDocument:
    requested_url: str
    final_url: str
    media_type: str
    fetched_at: datetime
    text: str
    pdf_pages: tuple[PdfPageSpan, ...] = ()
    telegram_message_id: int | None = None
    pdf_ocr_pages: tuple[PdfOcrPage, ...] = ()
    pdf_scan_checked: bool = False

    @property
    def digest(self) -> str:
        return sha256(self.text.encode("utf-8")).hexdigest()

    def stored_pdf_pages(self) -> list[dict[str, int]] | None:
        return [{"page": page.page, "start": page.start, "end": page.end} for page in self.pdf_pages] or None

    def stored_pdf_ocr(self) -> list[dict[str, object]] | None:
        return [page.model_dump(mode="json") for page in self.pdf_ocr_pages] or None


def canonical_host(value: str) -> str:
    host = value.lower().encode("idna").decode("ascii")
    if len(host) > 253 or not HOST.fullmatch(host) or host.endswith("-"):
        raise ValueError("Expected a fully qualified document hostname")
    return host


def canonical_url(value: str, hosts: frozenset[str]) -> str | None:
    if len(value) > 2048 or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.port not in (443, None) or "?" in value.split("#", 1)[0]
        ):
            return None
        host = canonical_host(parts.hostname)
        if host not in hosts:
            return None
        normalized = str(httpx.URL(urlunsplit(("https", host, parts.path or "/", "", ""))))
        return normalized if len(normalized) <= 2048 else None
    except (ValueError, httpx.InvalidURL):
        return None


def prose_url(value: str) -> str:
    value = value.rstrip(".,;!")
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        excess = value.count(closing) - value.count(opening)
        if excess > 0:
            value = value[:-excess] if value.endswith(closing * excess) else value
    return value


def public_address(values: tuple[str, ...]) -> str | None:
    addresses = []
    for value in values:
        address = ip_address(value)
        if (
            not address.is_global or address.is_multicast or address.is_reserved
            or address.is_loopback or address.is_link_local or address.is_unspecified
        ):
            return None
        if isinstance(address, IPv6Address) and (
            address.scope_id is not None or address.ipv4_mapped is not None
            or address.sixtofour is not None or address.teredo is not None
            or address.is_site_local or any(address in network for network in TRANSLATED)
        ):
            return None
        addresses.append(str(address))
    return next(iter(addresses), None)


async def resolve_host(host: str) -> tuple[str, ...]:
    # A stalled OS lookup must not keep the worker past its lease. Also bound
    # the number of lookups that can outlive a cancelled fetch.
    if not DNS_SLOTS.acquire(blocking=False):
        return ()
    loop = asyncio.get_running_loop()
    result: asyncio.Future[tuple[str, ...]] = loop.create_future()

    def deliver(addresses: tuple[str, ...]) -> None:
        if not result.done():
            result.set_result(addresses)

    def lookup() -> None:
        try:
            entries = socket.getaddrinfo(
                host + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
            )
            addresses = tuple(dict.fromkeys(str(entry[4][0]) for entry in entries))
        except OSError:
            addresses = ()
        finally:
            DNS_SLOTS.release()
        try:
            loop.call_soon_threadsafe(deliver, addresses)
        except RuntimeError:
            pass  # The worker already closed its event loop.

    try:
        Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        DNS_SLOTS.release()
        return ()
    return await result


class VisibleText(HTMLParser):
    BLOCKS = frozenset({
        "address", "article", "aside", "br", "div", "h1", "h2", "h3", "h4", "li", "p",
        "section", "td", "th", "tr",
    })
    SKIP = frozenset({"head", "script", "style", "template", "noscript", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipped: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skipped.append(tag)
        elif tag in self.BLOCKS and not self.skipped:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.skipped and tag == self.skipped[-1]:
            self.skipped.pop()
        elif tag in self.BLOCKS and not self.skipped:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skipped:
            self.parts.append(data)


def normalized_text(text: str) -> str:
    lines = (" ".join(line.split()) for line in text.replace("\0", "").splitlines())
    return "\n".join(line for line in lines if line)


async def read_response_body(
    response: httpx.Response, *, allow_pdf: bool, allowed: Callable[[], bool], pdf_allowed: Callable[[], bool] | None,
) -> tuple[str, bytearray] | None:
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    length = response.headers.get("content-length")
    is_pdf = media_type == PDF_TYPE and allow_pdf
    if encoding != "identity" or (media_type not in TEXT_TYPES and not is_pdf):
        return None
    limit = MAX_PDF_BYTES if is_pdf else MAX_BYTES
    if length is not None and (not length.isdecimal() or int(length) > limit):
        return None
    body = bytearray()
    chunks = response.aiter_raw()
    while True:
        if not allowed():
            raise FetchStopped
        if is_pdf and pdf_allowed is not None and not pdf_allowed():
            return None
        chunk = await anext(chunks, None)
        if chunk is None:
            break
        if len(body) + len(chunk) > limit:
            return None
        body.extend(chunk)
    return media_type, body


async def read_document(
    media_type: str, body: bytearray, *, allowed: Callable[[], bool], scanner: AsyncOcrEngine | None,
) -> DocumentBody | None:
    if media_type == PDF_TYPE:
        async def may_scan() -> bool:
            if not allowed():
                raise FetchStopped
            return True

        await may_scan()
        return await read_pdf(body, scanner=scanner, allowed=may_scan)
    if PDF_HEADER.search(body, 0, 1024):
        return None
    text = body.decode("utf-8-sig")
    if media_type in HTML_TYPES:
        parser = VisibleText()
        try:
            parser.feed(text)
            parser.close()
        except AssertionError:
            return None  # HTMLParser rejects malformed marked sections this way on Python 3.12.
        text = "".join(parser.parts)
    text = normalized_text(text)
    return DocumentBody(media_type, text) if 0 < len(text) <= MAX_TEXT else None


async def read_pdf(
    body: bytearray, *, scanner: AsyncOcrEngine | None = None,
    allowed: Callable[[], Awaitable[bool]] | None = None,
) -> DocumentBody | None:
    parsed = await extract_pdf_pages(body)
    if not parsed:
        return None
    pages = [normalized_text(page) for page in parsed]
    if sum(map(len, pages)) + 2 * (len(pages) - 1) > MAX_TEXT:
        return None
    scanned = {}
    if scanner is not None and allowed is not None:
        recognized = await scan_pdf_pages(bytes(body), pages, scanner, allowed)
        if recognized is None:
            return None
        scanned = recognized
        for index, page_ocr in scanned.items():
            pages[index] = "\n".join(line.text for line in page_ocr.recognition.lines)
    if not any(pages):
        return None
    text = "\n\n".join(pages)
    if len(text) > MAX_TEXT:
        return None
    spans = []
    ocr_pages = []
    start = 0
    for number, page in enumerate(pages, 1):
        end = start + len(page)
        spans.append(PdfPageSpan(page=number, start=start, end=end))
        if number - 1 in scanned:
            result = scanned[number - 1]
            cursor = start
            lines = []
            for line in result.recognition.lines:
                last = cursor + len(line.text)
                lines.append(PdfOcrLine(start=cursor, end=last, box=line.box,
                                        confidence=line.confidence, state=line.state))
                cursor = last + 1
            ocr_pages.append(PdfOcrPage(
                page=number, width=result.width, height=result.height, engine_version=result.recognition.engine_version,
                lines=tuple(lines),
            ))
        start = end + 2
    return DocumentBody(PDF_TYPE, text, tuple(spans), tuple(ocr_pages), scanner is not None and allowed is not None)


class FetchStopped(Exception):
    """The capture may no longer be sent for analysis."""


@asynccontextmanager
async def pinned_get(
    endpoint: httpx.URL, resolver: Callable[[str], Awaitable[tuple[str, ...]]],
    transport: httpx.AsyncBaseTransport | None, allowed: Callable[[], bool], deadline: float,
    headers: dict[str, str] | None = None,
) -> AsyncIterator[httpx.Response | None]:
    loop = asyncio.get_running_loop()
    if not allowed():
        raise FetchStopped
    if loop.time() >= deadline:
        raise TimeoutError
    hostname = endpoint.raw_host.decode("ascii")
    address = public_address(await resolver(hostname))
    if address is None:
        yield None
        return
    # Each request uses a direct, empty pool with no proxy, cookie jar or automatic redirects.
    async with transport or httpx.AsyncHTTPTransport(trust_env=False) as connection:
        if not allowed():
            raise FetchStopped
        if loop.time() >= deadline:
            raise TimeoutError
        response = await connection.handle_async_request(httpx.Request(
            "GET", endpoint.copy_with(host=address),
            headers={**(headers or {}), "Host": hostname, "Accept-Encoding": "identity"},
            extensions={"sni_hostname": hostname, "timeout": httpx.Timeout(3).as_dict()},
        ))
        try:
            yield response
        finally:
            await response.aclose()


@dataclass
class NetworkBudget:
    remaining: float


class DocumentFetcher:
    def __init__(
        self, hosts: frozenset[str], *,
        resolver: Callable[[str], Awaitable[tuple[str, ...]]] = resolve_host,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_pdf: bool = False,
        pdf_ocr_sources: frozenset[UUID] = frozenset(),
        pdf_ocr_engine: AsyncOcrEngine | None = None,
    ) -> None:
        self.hosts = frozenset(canonical_host(host) for host in hosts)
        self.resolver = resolver
        self.transport = transport
        self.allow_pdf = allow_pdf
        self.pdf_ocr_sources = pdf_ocr_sources
        self.pdf_ocr_engine = pdf_ocr_engine

    def scanner(self, source_id: UUID | None) -> AsyncOcrEngine | None:
        return self.pdf_ocr_engine if self.allow_pdf and source_id in self.pdf_ocr_sources else None

    @classmethod
    def from_env(cls) -> "DocumentFetcher | None":
        hosts = frozenset(host.strip() for host in os.environ.get(
            "SECOND_BRAIN_DOCUMENT_HOSTS", "",
        ).split(",") if host.strip())
        if not hosts:
            return None
        allow_pdf = os.environ.get("SECOND_BRAIN_LINKED_PDF") == "1"
        sources = frozenset(UUID(value.strip()) for value in os.environ.get(
            "SECOND_BRAIN_LINKED_PDF_OCR_SOURCES", "",
        ).split(",") if value.strip())
        executable = os.environ.get("SECOND_BRAIN_OCR_EXECUTABLE")
        if sources and (not allow_pdf or not executable):
            raise ValueError("Linked PDF OCR requires PDF extraction and the local OCR executable")
        return cls(hosts, allow_pdf=allow_pdf, pdf_ocr_sources=sources,
                   pdf_ocr_engine=TesseractEngine(Path(executable)) if sources and executable else None)

    def collect(
        self, body: str, allowed: Callable[[], bool], *, source_id: UUID | None = None,
    ) -> tuple[FetchedDocument, ...]:
        return asyncio.run(self._collect(self.note_urls(body), allowed, self.scanner(source_id)))

    def note_urls(self, body: str) -> tuple[str, ...]:
        return self._approved_urls(prose_url(match.group()) for match in HTTPS_LINK.finditer(body))

    def supports(self, media_type: str) -> bool:
        return media_type in TEXT_TYPES or (self.allow_pdf and media_type == PDF_TYPE)

    def collect_urls(
        self, candidates: Iterable[str], allowed: Callable[[], bool], *, source_id: UUID | None = None,
        pdf_allowed: Callable[[], bool] | None = None,
    ) -> tuple[FetchedDocument, ...]:
        return asyncio.run(self._collect(self._approved_urls(candidates), allowed, self.scanner(source_id), pdf_allowed))

    def _approved_urls(self, candidates: Iterable[str]) -> tuple[str, ...]:
        urls = dict.fromkeys(url for value in candidates if (url := canonical_url(value, self.hosts)) is not None)
        return tuple(urls)[:MAX_DOCUMENTS]

    async def _collect(
        self, urls: tuple[str, ...], allowed: Callable[[], bool], scanner: AsyncOcrEngine | None,
        pdf_allowed: Callable[[], bool] | None = None,
    ) -> tuple[FetchedDocument, ...]:
        found = []
        deadline = asyncio.get_running_loop().time() + FETCH_SECONDS + (SCAN_SECONDS if scanner is not None else 0)
        network = NetworkBudget(FETCH_SECONDS)
        try:
            async with asyncio.timeout_at(deadline):
                for url in urls:
                    try:
                        document = await self._fetch(url, allowed, deadline, scanner, network, pdf_allowed)
                    except TimeoutError:
                        raise
                    except (httpx.HTTPError, OSError, ValueError):
                        continue
                    if document is not None:
                        found.append(document)
        except TimeoutError:
            pass
        except FetchStopped:
            return ()
        return tuple(found)

    async def _fetch(
        self, requested: str, allowed: Callable[[], bool], deadline: float,
        scanner: AsyncOcrEngine | None = None,
        network: NetworkBudget | None = None,
        pdf_allowed: Callable[[], bool] | None = None,
    ) -> FetchedDocument | None:
        loop = asyncio.get_running_loop()
        budget = network if network is not None else NetworkBudget(FETCH_SECONDS)
        started = loop.time()
        if budget.remaining <= 0:
            raise TimeoutError
        network_deadline = min(deadline, started + budget.remaining)
        try:
            async with asyncio.timeout_at(network_deadline):
                downloaded = await self._download(requested, allowed, network_deadline, pdf_allowed)
        finally:
            budget.remaining -= loop.time() - started
        if downloaded is None:
            return None
        final_url, media_type, body = downloaded
        def parsing_allowed() -> bool:
            return allowed() and (media_type != PDF_TYPE or pdf_allowed is None or pdf_allowed())

        payload = await read_document(media_type, body, allowed=parsing_allowed, scanner=scanner)
        if payload is None:
            return None
        return FetchedDocument(
            requested, final_url, payload.media_type, datetime.now(UTC), payload.text,
            payload.pdf_pages, pdf_ocr_pages=payload.pdf_ocr_pages, pdf_scan_checked=payload.pdf_scan_checked,
        )

    async def _download(
        self, requested: str, allowed: Callable[[], bool], deadline: float,
        pdf_allowed: Callable[[], bool] | None,
    ) -> tuple[str, str, bytearray] | None:
        url = requested
        for hop in range(MAX_REDIRECTS + 1):
            endpoint = httpx.URL(url)
            async with pinned_get(endpoint, self.resolver, self.transport, allowed, deadline) as response:
                if response is None:
                    return None
                if response.status_code in REDIRECTS and hop < MAX_REDIRECTS:
                    target = response.headers.get("location")
                    if not target or any(char.isspace() or ord(char) < 32 for char in target):
                        return None
                    validated = canonical_url(urljoin(url, target), self.hosts)
                    if validated is None or validated == url:
                        return None
                    url = validated
                    continue
                if response.status_code != 200:
                    return None
                body = await read_response_body(
                    response, allow_pdf=self.allow_pdf, allowed=allowed, pdf_allowed=pdf_allowed,
                )
                return (str(endpoint), *body) if body is not None else None
        return None
