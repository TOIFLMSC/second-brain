"""Read one explicitly approved RSS 2.0 address with bounded local parsing."""

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime, parsedate_to_datetime
from hashlib import sha256
from typing import Literal
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit
from xml.etree.ElementTree import Element, ParseError, TreeBuilder, XMLParser

import httpx
from pydantic import HttpUrl, ValidationError

from second_brain.analysis.fetch import (
    REDIRECTS,
    FetchStopped,
    VisibleText,
    canonical_host,
    canonical_url,
    normalized_text,
    pinned_get,
    resolve_host,
)

FETCH_SECONDS = 8
MAX_BYTES = 512 * 1024
MAX_ENTRIES = 100
MAX_TEXT = 16_000
XML_TYPES = {"application/rss+xml", "application/xml", "text/xml"}
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
CREDENTIAL_PARAMETERS = frozenset({
    "auth", "authorization", "token", "accesstoken", "apikey", "key", "password", "secret",
    "signature", "session", "sessionid", "credential", "credentials", "xamzsignature", "xamzcredential",
})
ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]*"')


def feed_address(value: str) -> str | None:
    """Normalize a public HTTPS URL while preserving non-credential query parameters."""
    if len(value) > 2048 or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    try:
        parts = urlsplit(value)
        if not parts.hostname or parts.fragment or parts.username is not None or parts.port not in (443, None):
            return None
        host = canonical_host(httpx.URL(value).raw_host.decode("ascii"))
        base = canonical_url(urlunsplit((parts.scheme, host, parts.path, "", "")), frozenset({host}))
        if base is None or any(credential_parameter(key) for key, _ in parse_qsl(
            parts.query, keep_blank_values=True, max_num_fields=40,
        )):
            return None
        result = str(httpx.URL(base + ("?" + parts.query if parts.query else "")))
        if HttpUrl(result).host != host:
            return None
        return result if len(result) <= 2048 else None
    except (ValueError, ValidationError, httpx.InvalidURL):
        return None


def credential_parameter(key: str) -> bool:
    name = re.sub(r"[^a-z0-9]", "", key.lower())
    return name in CREDENTIAL_PARAMETERS or name.endswith(("token", "password", "secret"))


class InvalidFeed(ValueError):
    pass


class BoundedTree(TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.nodes = 0

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise InvalidFeed("RSS does not accept a document type declaration")

    def start(self, tag: str, attrs: dict[str, str]) -> Element:
        self.depth += 1
        self.nodes += 1
        if self.depth > 32 or self.nodes > 8_000:
            raise InvalidFeed("RSS XML structure exceeds limits")
        return super().start(tag, attrs)

    def end(self, tag: str) -> Element:
        self.depth -= 1
        return super().end(tag)


@dataclass(frozen=True)
class FeedItem:
    key: str
    title: str
    origin: str
    body: str
    published_at: datetime | None


@dataclass(frozen=True)
class Feed:
    title: str
    items: tuple[FeedItem, ...]


def plain_text(markup: str) -> str:
    parser = VisibleText()
    try:
        parser.feed(markup)
        parser.close()
    except (AssertionError, ValueError):
        raise InvalidFeed("Invalid markup in the RSS feed") from None
    return normalized_text("".join(parser.parts))


def rss_date(value: str | None) -> datetime | None:
    if not value or len(value) > 100:
        return None
    try:
        result = parsedate_to_datetime(value)
        return result.astimezone(UTC) if result.tzinfo is not None else result.replace(tzinfo=UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def plain_label(value: str) -> str:
    return " ".join(plain_text(value).split())[:160]


def field_text(parent: Element, field: str) -> str:
    elements = parent.findall(field)
    if len(elements) > 1 or elements and len(elements[0]):
        raise InvalidFeed("Ambiguous RSS element")
    return elements[0].text or "" if elements else ""


def parse_feed(raw: bytes | bytearray, address: str) -> Feed:
    if len(raw) > MAX_BYTES:
        raise InvalidFeed("RSS response exceeds byte limit")
    parser = XMLParser(target=BoundedTree())
    try:
        parser.feed(raw)
        root = parser.close()
    except (ParseError, LookupError, UnicodeError):
        raise InvalidFeed("Invalid RSS XML") from None
    channels = root.findall("channel")
    if root.tag != "rss" or root.get("version") not in ("2.0", "2.0.1") or len(channels) != 1:
        raise InvalidFeed("Expected an RSS 2.0 channel")
    channel = channels[0]
    title = plain_label(field_text(channel, "title"))
    entries = channel.findall("item")
    if not title or len(entries) > MAX_ENTRIES:
        raise InvalidFeed("RSS channel title missing or item limit exceeded")
    items: dict[str, FeedItem] = {}
    for entry in entries:
        guid = field_text(entry, "guid").strip()
        link = field_text(entry, "link").strip()
        origin = feed_address(urljoin(address, link)) if link else None
        if link and origin is None:
            raise InvalidFeed("Invalid link in an RSS entry")
        if not guid and origin is None:
            raise InvalidFeed("RSS item has no stable identifier")
        text = plain_text(field_text(entry, CONTENT) or field_text(entry, "description"))
        heading = plain_label(field_text(entry, "title"))
        if not heading and not text:
            raise InvalidFeed("RSS item title and text are missing")
        raw_key = f"guid:{guid}" if guid else f"url:{origin}"
        key = sha256(raw_key.encode()).hexdigest()
        body = "\n\n".join(dict.fromkeys(part for part in (heading, text) if part))[:MAX_TEXT]
        item = FeedItem(key, heading or "Запись RSS", origin or address, body, rss_date(field_text(entry, "pubDate")))
        if key in items and items[key] != item:
            raise InvalidFeed("Ambiguous RSS item identifier")
        items[key] = item
    return Feed(title, tuple(items.values()))


@dataclass(frozen=True)
class FeedValidators:
    etag: str | None = None
    last_modified: str | None = None

    def headers(self) -> dict[str, str]:
        return {key: value for key, value in (("If-None-Match", self.etag), ("If-Modified-Since", self.last_modified))
                if value is not None}


type FeedOutcome = Literal["read", "not_modified", "redirect", "failed", "invalid", "stopped"]


@dataclass(frozen=True)
class FeedRead:
    outcome: FeedOutcome
    feed: Feed | None = None
    validators: FeedValidators = FeedValidators()


def response_validators(response: httpx.Response) -> FeedValidators:
    etag = response.headers.get("etag", "")
    modified = rss_date(response.headers.get("last-modified"))
    return FeedValidators(etag if len(etag) <= 512 and ETAG.fullmatch(etag) else None,
                          format_datetime(modified, usegmt=True) if modified is not None else None)


class RssFetcher:
    def __init__(
        self, *, resolver: Callable[[str], Awaitable[tuple[str, ...]]] = resolve_host,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.resolver = resolver
        self.transport = transport

    def read(self, address: str, allowed: Callable[[], bool], validators: FeedValidators = FeedValidators()) -> FeedRead:
        if feed_address(address) != address:
            return FeedRead("invalid")
        try:
            return asyncio.run(self.read_exact(address, allowed, validators))
        except FetchStopped:
            return FeedRead("stopped")
        except InvalidFeed:
            return FeedRead("invalid")
        except (TimeoutError, httpx.HTTPError, OSError, ValueError):
            return FeedRead("failed")

    async def read_exact(self, address: str, allowed: Callable[[], bool], validators: FeedValidators) -> FeedRead:
        headers = validators.headers()
        deadline = asyncio.get_running_loop().time() + FETCH_SECONDS
        async with asyncio.timeout_at(deadline), pinned_get(
            httpx.URL(address), self.resolver, self.transport, allowed, deadline,
            {"Accept": "application/rss+xml, application/xml, text/xml", **headers},
        ) as response:
            if response is None:
                return FeedRead("failed")
            if response.status_code in REDIRECTS:
                return FeedRead("redirect")
            if response.status_code == 304:
                if not headers:
                    return FeedRead("invalid")
                returned = response_validators(response)
                if "etag" in response.headers and (returned.etag is None or validators.etag is not None
                        and returned.etag.removeprefix("W/") != validators.etag.removeprefix("W/")):
                    return FeedRead("invalid")
                return FeedRead("not_modified", validators=FeedValidators(
                    returned.etag or validators.etag, returned.last_modified or validators.last_modified,
                ))
            if response.status_code != 200:
                return FeedRead("failed")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            length = response.headers.get("content-length")
            if (content_type not in XML_TYPES or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or (length is not None and (not length.isdecimal() or len(length) > 8 or int(length) > MAX_BYTES))):
                return FeedRead("invalid")
            body = bytearray()
            chunks = response.aiter_raw()
            while True:
                if not allowed():
                    raise FetchStopped
                chunk = await anext(chunks, None)
                if chunk is None:
                    break
                if len(body) + len(chunk) > MAX_BYTES:
                    return FeedRead("invalid")
                body.extend(chunk)
            if not allowed():
                raise FetchStopped
            return FeedRead("read", parse_feed(body, address), response_validators(response))
