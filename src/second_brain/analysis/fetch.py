"""Read a bounded public text document from an explicitly enabled host."""

import asyncio
import os
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from html.parser import HTMLParser
from ipaddress import IPv6Address, ip_address, ip_network
from threading import BoundedSemaphore, Thread
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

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
TRANSLATED = tuple(ip_network(value) for value in ("64:ff9b::/96", "64:ff9b:1::/48"))
DNS_SLOTS = BoundedSemaphore(2)


@dataclass(frozen=True)
class FetchedDocument:
    requested_url: str
    final_url: str
    media_type: str
    fetched_at: datetime
    text: str

    @property
    def digest(self) -> str:
        return sha256(self.text.encode("utf-8")).hexdigest()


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


async def read_text(response: httpx.Response) -> tuple[str, str] | None:
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    length = response.headers.get("content-length")
    if media_type not in TEXT_TYPES or encoding != "identity":
        return None
    if length is not None and (not length.isdecimal() or int(length) > MAX_BYTES):
        return None
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > MAX_BYTES:
            return None
        body.extend(chunk)
    text = body.decode("utf-8-sig")
    if media_type in HTML_TYPES:
        parser = VisibleText()
        try:
            parser.feed(text)
            parser.close()
        except AssertionError:
            return None  # HTMLParser rejects malformed marked sections this way on Python 3.12.
        text = "".join(parser.parts)
    lines = (" ".join(line.split()) for line in text.replace("\0", "").splitlines())
    text = "\n".join(line for line in lines if line)
    return (media_type, text) if len(text) <= MAX_TEXT else None


class FetchStopped(Exception):
    """The capture may no longer be sent for analysis."""


class DocumentFetcher:
    def __init__(
        self, hosts: frozenset[str], *,
        resolver: Callable[[str], Awaitable[tuple[str, ...]]] = resolve_host,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.hosts = frozenset(canonical_host(host) for host in hosts)
        self.resolver = resolver
        self.transport = transport

    @classmethod
    def from_env(cls) -> "DocumentFetcher | None":
        hosts = frozenset(host.strip() for host in os.environ.get(
            "SECOND_BRAIN_DOCUMENT_HOSTS", "",
        ).split(",") if host.strip())
        return cls(hosts) if hosts else None

    def collect(self, body: str, allowed: Callable[[], bool]) -> tuple[FetchedDocument, ...]:
        return asyncio.run(self._collect(self.note_urls(body), allowed))

    def note_urls(self, body: str) -> tuple[str, ...]:
        return self._approved_urls(prose_url(match.group()) for match in HTTPS_LINK.finditer(body))

    def collect_urls(self, candidates: Iterable[str], allowed: Callable[[], bool]) -> tuple[FetchedDocument, ...]:
        return asyncio.run(self._collect(self._approved_urls(candidates), allowed))

    def _approved_urls(self, candidates: Iterable[str]) -> tuple[str, ...]:
        urls = dict.fromkeys(url for value in candidates if (url := canonical_url(value, self.hosts)) is not None)
        return tuple(urls)[:MAX_DOCUMENTS]

    async def _collect(self, urls: tuple[str, ...], allowed: Callable[[], bool]) -> tuple[FetchedDocument, ...]:
        found = []
        deadline = asyncio.get_running_loop().time() + FETCH_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                for url in urls:
                    try:
                        document = await self._fetch(url, allowed, deadline)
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
    ) -> FetchedDocument | None:
        url = requested
        for hop in range(MAX_REDIRECTS + 1):
            loop = asyncio.get_running_loop()
            if loop.time() >= deadline:
                raise TimeoutError
            if not allowed():
                raise FetchStopped
            if loop.time() >= deadline:
                raise TimeoutError
            endpoint = httpx.URL(url)
            hostname = endpoint.raw_host.decode("ascii")
            address = public_address(await self.resolver(hostname))
            if address is None:
                return None
            # Use a direct, empty pool for each hop. The HTTPX client logs URLs
            # at INFO, and its cookie jar and redirect policies are irrelevant here.
            async with self.transport or httpx.AsyncHTTPTransport(trust_env=False) as transport:
                if not allowed():
                    raise FetchStopped
                if loop.time() >= deadline:
                    raise TimeoutError
                response = await transport.handle_async_request(httpx.Request(
                    "GET", endpoint.copy_with(host=address),
                    headers={"Host": hostname, "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": hostname, "timeout": httpx.Timeout(3).as_dict()},
                ))
                try:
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
                    payload = await read_text(response)
                    if payload is not None and payload[1]:
                        return FetchedDocument(requested, str(endpoint), payload[0], datetime.now(UTC), payload[1])
                    return None
                finally:
                    await response.aclose()
        return None
