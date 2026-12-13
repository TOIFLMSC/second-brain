import asyncio

import httpx
import pytest

from second_brain.analysis import fetch
from second_brain.analysis.fetch import MAX_BYTES, MAX_TEXT, DocumentFetcher

HOSTS = frozenset({"docs.example.test", "updates.example.test"})
ADDRESS = "1.1.1.1"


class FixtureStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def fixture_text(text, media_type="text/plain"):
    return httpx.Response(200, headers={"Content-Type": media_type},
                          stream=FixtureStream([text.encode("utf-8")]))


@pytest.mark.parametrize("media_allowed", [False, True])
def test_linked_pdf_rechecks_before_each_body_pull(media_allowed):
    pulled = []
    closed = []

    class ObservedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for block in (b"first block", b"second block"):
                pulled.append(block)
                yield block

        async def aclose(self):
            closed.append(True)

    def serve(_):
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, stream=ObservedStream())

    reader = DocumentFetcher(HOSTS, resolver=public_dns, transport=httpx.MockTransport(serve), allow_pdf=True)
    assert reader.collect_urls(
        ("https://docs.example.test/report",), lambda: True,
        pdf_allowed=lambda: media_allowed and not pulled,
    ) == ()
    assert pulled == ([b"first block"] if media_allowed else [])
    assert closed


async def public_dns(host):
    return (ADDRESS,)


def test_document_pins_address_and_checks_each_redirect():
    calls = []

    def serve(request):
        assert request.url.host == ADDRESS
        hostname = request.headers["Host"]
        assert request.extensions["sni_hostname"] == hostname
        assert request.headers["Accept-Encoding"] == "identity"
        assert "Cookie" not in request.headers and "Authorization" not in request.headers
        calls.append((hostname, request.url.path))
        if hostname == "docs.example.test":
            return httpx.Response(302, headers={
                "Location": "https://updates.example.test/stable",
                "Set-Cookie": "synthetic=value; Domain=example.test",
            })
        return fixture_text(
            "<html><head><title>Non-body</title></head><body><p>Проверено &amp; измерено.</p>"
            "<script>discard script</script><p>Сохранены исключения.</p></body></html>", "text/html",
        )

    reader = DocumentFetcher(HOSTS, resolver=public_dns, transport=httpx.MockTransport(serve))
    result, = reader.collect("https://docs.example.test/old#example", lambda: True)
    assert calls == [("docs.example.test", "/old"), ("updates.example.test", "/stable")]
    assert result.requested_url == "https://docs.example.test/old"
    assert result.final_url == "https://updates.example.test/stable"
    assert result.text == "Проверено & измерено.\nСохранены исключения."


@pytest.mark.parametrize("destination", [
    "https://out-of-scope.example.test/stable",
    "https://updates.example.test/stable",
    "https://docs.example.test/stable?signature=synthetic",
])
def test_document_declines_unapproved_redirect_targets(destination):
    requests = []

    async def dns(host):
        return (ADDRESS, "127.0.0.1") if host == "updates.example.test" else (ADDRESS,)

    def serve(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": destination})

    reader = DocumentFetcher(HOSTS, resolver=dns, transport=httpx.MockTransport(serve))
    assert reader.collect("https://docs.example.test/old", lambda: True) == ()
    assert len(requests) == 1


def test_recheck_permission_and_skip_links_with_authorization():
    checks = iter((True, False))
    looked_up = []

    async def dns(host):
        looked_up.append(host)
        return (ADDRESS,)

    def unexpected(request):
        pytest.fail("No HTTPS request is authorized")

    reader = DocumentFetcher(HOSTS, resolver=dns, transport=httpx.MockTransport(unexpected))
    assert reader.collect(
        "https://docs.example.test/private?key=synthetic https://name@docs.example.test/private "
        "http://docs.example.test/stable https://docs.example.test:8443/stable "
        "https://docs.example.test/allowed", lambda: next(checks),
    ) == ()
    assert looked_up == ["docs.example.test"]


@pytest.mark.parametrize(("headers", "chunks"), [
    ({"Content-Type": "application/pdf"}, [b"synthetic"]),
    ({"Content-Type": "text/plain", "Content-Encoding": "gzip"}, [b"synthetic"]),
    ({"Content-Type": "text/plain", "Content-Length": str(MAX_BYTES + 1)}, [b"synthetic"]),
    ({"Content-Type": "text/plain"}, [b"x" * MAX_BYTES, b"x"]),
])
def test_document_rejects_unsupported_or_excessive_body(headers, chunks):
    reader = DocumentFetcher(HOSTS, resolver=public_dns, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, headers=headers, stream=FixtureStream(chunks)),
    ))
    assert reader.collect("https://docs.example.test/guide", lambda: True) == ()


def test_fetch_deadline_includes_dns(monkeypatch):
    monkeypatch.setattr(fetch, "FETCH_SECONDS", 0.02)
    cancelled = []

    async def slow_dns(host):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(host)
        return (ADDRESS,)

    reader = DocumentFetcher(HOSTS, resolver=slow_dns, transport=httpx.MockTransport(
        lambda req: pytest.fail("The timed-out lookup cannot initiate HTTPS"),
    ))
    assert reader.collect("https://docs.example.test/guide", lambda: True) == ()
    assert cancelled == ["docs.example.test"]


def test_extraction_skips_incomplete_number_at_text_limit():
    reader = DocumentFetcher(HOSTS, resolver=public_dns, transport=httpx.MockTransport(
        lambda req: fixture_text("x" * (MAX_TEXT - 3) + " 12 345 items"),
    ))
    assert reader.collect("https://docs.example.test/guide", lambda: True) == ()


def test_extraction_skips_markup_rejected_by_the_parser(monkeypatch):
    def reject(parser, html):
        raise AssertionError("Synthetic markup rejected")

    monkeypatch.setattr(fetch.HTMLParser, "feed", reject)
    reader = DocumentFetcher(HOSTS, resolver=public_dns, transport=httpx.MockTransport(
        lambda req: fixture_text("<p>First line</p>", "text/html"),
    ))
    assert reader.collect("https://docs.example.test/guide", lambda: True) == ()
