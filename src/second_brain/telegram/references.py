"""Read public references from the selected Telegram messages. Never execute source instructions."""
import re
from collections.abc import Callable
from urllib.parse import urlsplit

from second_brain.analysis.fetch import (
    HTTPS_LINK,
    DocumentFetcher,
    canonical_host,
    canonical_url,
    prose_url,
)
from second_brain.analysis.redaction import redacted
from second_brain.research_library import fingerprint
from second_brain.telegram.catalog import PrivateHistoryMessage

MAX_REFERENCES = 12
GITHUB = re.compile(r"^/([a-zA-Z0-9_.-]+)/([a-zA-Z0-9_.-]+)/?$")


def public_target(value: str) -> str | None:
    try:
        parts = urlsplit(value)
        host = canonical_host(parts.hostname or "")
    except ValueError:
        return None
    if host in {"t.me", "telegram.me"} and not re.fullmatch(r"/[a-zA-Z0-9_]{4,}/?(?:[0-9]+)?/?", parts.path):
        return None
    return canonical_url(value, frozenset({host}))


def references(originals: list[PrivateHistoryMessage], ids: tuple[int, ...],
               allowed: Callable[[], bool], fetcher: DocumentFetcher | None = None, *,
               public_links: bool = False) -> list[dict]:
    targets: dict[str, list[int]] = {}
    for item in originals:
        if item.id not in ids:
            continue
        for raw in [*(m.href for m in item.marks or [] if m.href),
                    *(prose_url(m.group()) for m in HTTPS_LINK.finditer(item.body))]:
            origins = targets.setdefault(raw, [])
            if item.id not in origins:
                origins.append(item.id)
    if not targets:
        return []
    configured = fetcher or DocumentFetcher.from_env()
    result: list[dict] = []
    for n, (raw, origins) in enumerate(targets.items()):
        url = public_target(raw)
        row: dict = {"messages": origins, "reference": n + 1, "key": fingerprint(raw),
                     "status": "blocked" if not url else "limit"}
        result.append(row)
        if not url or n >= MAX_REFERENCES:
            continue
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (configured is None and not public_links) or (configured and host not in configured.hosts):
            row["status"] = "blocked"
            continue
        if not allowed():
            raise PermissionError("Reference access revoked")
        row["host"] = host
        options = [url]
        hosts = {host}
        if host == "github.com" and (repo := GITHUB.fullmatch(parts.path)):
            hosts.add("raw.githubusercontent.com")
            options.insert(0, f"https://raw.githubusercontent.com/{repo[1]}/{repo[2]}/HEAD/README.md")
        reader = configured or DocumentFetcher(frozenset(hosts))
        documents = reader.collect_urls(options, allowed)
        if not allowed():
            raise PermissionError("Reference access revoked")
        row["status"] = "unavailable"
        if documents:
            doc = documents[0]
            row.update(status="read", digest=doc.digest, excerpt=redacted(doc.text)[:3600],
                       provider=urlsplit(doc.final_url).hostname, truncated=len(doc.text) > 3600)
    return result
