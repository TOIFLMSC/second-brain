from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from xml.sax.saxutils import escape

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from test_analysis_fetch import ADDRESS, FixtureStream, public_dns
from test_inbox import fixture_admin
from test_retention import approved, rules

from second_brain import brief, rss_reader
from second_brain.capture_models import Capture, Job, Revision, Source
from second_brain.captures import digest
from second_brain.restore import replay
from second_brain.retention_sweep import sweep_local_source
from second_brain.revoke import checked_journal
from second_brain.rss_fetch import FeedValidators, InvalidFeed, RssFetcher, feed_address, parse_feed
from second_brain.rss_models import RssCheck, RssEdition, RssSubscription

URL = "https://notes.example.test/engineering/feed.xml?view=updates"
OTHER = "https://journal.example.test/releases.xml"


def xml(*entries):
    items = "".join(
        f'<item><guid isPermaLink="false">{key}</guid><title>{escape(title)}</title>'
        f'<link>https://notes.example.test/engineering/{key}</link><description>{escape(body)}</description></item>'
        for key, title, body in entries
    )
    return f'<rss version="2.0"><channel><title>Engineering fixture</title>{items}</channel></rss>'.encode()


FIRST = ("1", "Synthetic restoration", "Synthetic retained text")
SECOND = ("2", "Synthetic timings", "Another synthetic entry")


def response(*entries, etag='"fixture-v1"'):
    return httpx.Response(200, headers={"Content-Type": "application/rss+xml", "ETag": etag},
                          stream=FixtureStream([xml(*entries)]))


def connect(context, address=URL, *, mode="analyze"):
    client, headers, _, _ = context
    checked = client.post("/rss/sources/check", headers=headers, json={"address": address})
    assert checked.status_code == 200, checked.text
    preview = checked.json()
    assert preview["address"] == address and preview["example"] == FIRST[1]
    command = {"proof": preview["proof"], "mode": mode}
    registration = client.post("/rss/sources", headers=headers, json=command)
    assert registration.status_code == 201, registration.text
    assert registration.json()["state"] == "pending"
    return registration.json(), command


def poll(context, source):
    result = context[0].post(f"/rss/sources/{source}/poll", headers=context[1])
    assert result.status_code == 200, result.text
    return result.json()


def use_feed(context, serve):
    client = context[0]
    client.app.state.rss_fetcher = RssFetcher(resolver=public_dns, transport=httpx.MockTransport(serve))


def entry_revisions(context, source):
    with Session(context[2]) as db:
        return list(db.scalars(select(Revision).where(Revision.source_id == source).order_by(Revision.source_order, Revision.id)))


def test_only_the_approved_feed_url_is_requested_and_redirects_are_reported():
    requested = []

    def serve(request):
        requested.append(request)
        assert request.url.host == ADDRESS
        assert request.headers["Host"] == request.extensions["sni_hostname"] == "notes.example.test"
        assert request.url.query == b"view=updates"
        assert {"authorization", "cookie"}.isdisjoint(request.headers)
        return httpx.Response(302, headers={"Location": OTHER})

    fetcher = RssFetcher(resolver=public_dns, transport=httpx.MockTransport(serve))
    assert fetcher.read(URL, lambda: True).outcome == "redirect"
    assert feed_address("https://notes.example.test/feed.xml?author=sample") is not None
    assert feed_address("https://notes.example.test/feed.xml?access_token=sample") is None
    assert feed_address("https://notes.example.test/feed.xml?feed_token=sample") is None
    assert feed_address("https://faß.example.test/feed") == "https://xn--fa-hia.example.test/feed"
    assert len(requested) == 1


def test_unanchored_304_is_rejected_and_body_reads_recheck_access():
    seen = []

    class ObservedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for block in (xml(FIRST), b"not read once scope closes"):
                seen.append(block)
                yield block

    def serve(request):
        if "If-None-Match" in request.headers:
            return httpx.Response(304)
        return httpx.Response(200, headers={"Content-Type": "application/rss+xml"}, stream=ObservedStream())

    fetcher = RssFetcher(resolver=public_dns, transport=httpx.MockTransport(serve))
    assert fetcher.read(URL, lambda: not seen).outcome == "stopped"
    assert seen == [xml(FIRST)]
    assert fetcher.read(URL, lambda: True, FeedValidators('"fixture-v1"')).outcome == "not_modified"
    opaque = RssFetcher(resolver=public_dns, transport=httpx.MockTransport(lambda _: httpx.Response(304)))
    assert opaque.read(URL, lambda: True).outcome == "invalid"
    inconsistent = RssFetcher(resolver=public_dns, transport=httpx.MockTransport(
        lambda _: httpx.Response(304, headers={"ETag": '"different-fixture"'}),
    ))
    assert inconsistent.read(URL, lambda: True, FeedValidators('"fixture-v1"')).outcome == "invalid"


def test_owned_fixture_xml_preserves_plain_text_and_rejects_ambiguous_documents():
    parsed = parse_feed(xml(("1", "Synthetic <strong>title</strong>", "<p>Text only</p><script>hidden</script>")), URL)
    [item] = parsed.items
    assert item.body == "Synthetic title\n\nText only"
    assert item.origin == "https://notes.example.test/engineering/1"
    with pytest.raises(InvalidFeed):
        parse_feed(b"<!DOCTYPE rss>" + xml(FIRST), URL)
    with pytest.raises(InvalidFeed):
        parse_feed(xml(FIRST, ("1", SECOND[1], SECOND[2])), URL)
    with pytest.raises(InvalidFeed):
        parse_feed(xml(FIRST).replace(b"notes.example.test/engineering/1", b"xn--bad.example.test/1"), URL)
    with pytest.raises(InvalidFeed):
        parse_feed(xml(FIRST).replace(b"<title>Synthetic restoration", b"<guid>ambiguous</guid><title>Synthetic restoration"), URL)
    [untitled] = parse_feed(xml(FIRST).replace(b"<title>Synthetic restoration</title>", b""), URL).items
    assert untitled.title == "Запись RSS" and untitled.body == FIRST[2]


def test_registered_feed_edits_deduplicates_and_applies_revocation(capture_context):
    client, headers, engine, base = capture_context
    calls = []
    items = [FIRST, SECOND]
    not_modified = False

    def serve(request):
        calls.append(request)
        if not_modified:
            assert request.headers["If-None-Match"] == '"fixture-v1"'
            return httpx.Response(304)
        return response(*items)

    use_feed(capture_context, serve)
    registration, command = connect(capture_context)
    source = UUID(registration["id"])
    assert entry_revisions(capture_context, source) == []
    duplicate = client.post("/rss/sources/check", headers=headers, json={"address": URL}).json()
    assert duplicate["existing"]["id"] == str(source) and duplicate["proof"] is None and len(calls) == 1
    assert client.post("/rss/sources", headers=headers, json={**command, "mode": "reference"}).status_code == 409
    assert client.post("/rss/sources", headers=headers, json=command).status_code == 200
    first = poll(capture_context, source)
    assert first["state"] == "first"
    assert len(entry_revisions(capture_context, source)) == 2
    not_modified = True
    assert poll(capture_context, source)["state"] == "unchanged"
    assert len(entry_revisions(capture_context, source)) == 2
    not_modified = False
    items = [SECOND]
    assert poll(capture_context, source)["state"] == "unchanged"
    items = [SECOND, FIRST]
    assert poll(capture_context, source)["state"] == "unchanged"
    assert len(entry_revisions(capture_context, source)) == 2
    items = [SECOND, ("1", FIRST[1], "Revised synthetic body")]
    assert poll(capture_context, source)["state"] == "updated"
    assert len(entry_revisions(capture_context, source)) == 3
    with Session(engine) as db:
        capture = db.scalars(select(Capture).where(Capture.source_id == source).order_by(Capture.source_order.desc())).first()
        assert capture is not None
        bad = {**base, "source_id": str(source), "policy_ref": str(capture.policy_ref)}
        assert client.post("/captures", headers=headers, json=bad).status_code == 403
    assert client.post(f"/sources/{source}/revoke", headers=headers).status_code == 200
    revoked = client.get(f"/rss/sources/{source}").json()
    assert revoked["revoked"] and revoked["address"] is None and revoked["last_success"] is None
    assert client.post("/rss/sources", headers=headers, json=command).status_code == 409
    with Session(engine) as db:
        for model in (RssEdition, RssCheck, Revision):
            assert db.scalars(select(model).where(model.source_id == source)).first() is None
    items = [FIRST]
    replacement, _ = connect(capture_context)
    assert replacement["id"] != str(source)


def test_reference_mode_keeps_only_the_title_and_link(capture_context):
    client, _, engine, _ = capture_context
    use_feed(capture_context, lambda request: response(FIRST))
    source = UUID(connect(capture_context, OTHER, mode="reference")[0]["id"])
    poll(capture_context, source)
    with Session(engine) as db:
        revision = db.scalars(select(Revision).where(Revision.source_id == source)).one()
        item = db.scalars(select(Capture).where(Capture.source_id == source)).one()
        assert revision.body is None and item.title == FIRST[1]
        assert db.scalars(select(Job).where(Job.source_id == source)).first() is None
        detail = client.get(f"/inbox/captures/{item.id}")
    assert detail.status_code == 200 and detail.json()["title"] == FIRST[1] and detail.json()["note"] is None


def test_coverage_preserves_gap_after_no_overlap_and_after_pause(capture_context, monkeypatch):
    client, headers, _, _ = capture_context
    items = [FIRST]
    use_feed(capture_context, lambda request: response(*items))
    source = connect(capture_context)[0]["id"]

    class Clock(datetime):
        instant = (datetime.now(UTC) + timedelta(days=1)).replace(hour=10, minute=0)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(rss_reader, "datetime", Clock)
    monkeypatch.setattr(brief, "datetime", Clock)

    def coverage():
        return client.get("/brief", params={"day": Clock.instant.date(), "timezone": "UTC"}).json()["coverage"][0]

    poll(capture_context, source)
    assert coverage()["reason"] == "rss_first"
    Clock.instant += timedelta(minutes=10)
    poll(capture_context, source)
    assert len(coverage()["intervals"]) == 1
    items = [SECOND]
    Clock.instant += timedelta(minutes=10)
    poll(capture_context, source)
    assert len(coverage()["intervals"]) == 1
    Clock.instant += timedelta(minutes=10)
    poll(capture_context, source)
    assert coverage()["status"] == "partial" and len(coverage()["intervals"]) == 2
    paused = client.post(f"/rss/sources/{source}/pause", headers=headers, json={"paused": True, "generation": 1})
    assert paused.status_code == 200
    resumed = client.post(f"/rss/sources/{source}/pause", headers=headers, json={"paused": False, "generation": 2})
    assert resumed.status_code == 200
    Clock.instant += timedelta(minutes=10)
    poll(capture_context, source)
    assert len(coverage()["intervals"]) == 2
    Clock.instant += timedelta(minutes=10)
    poll(capture_context, source)
    assert len(coverage()["intervals"]) == 3


def test_delayed_response_cannot_commit_after_pause(capture_context):
    client, headers, engine, _ = capture_context
    source = None

    def serve(request):
        if source is not None:
            paused = client.post(f"/rss/sources/{source}/pause", headers=headers, json={"paused": True, "generation": 1})
            assert paused.status_code == 200
        return response(FIRST)

    use_feed(capture_context, serve)
    source = UUID(connect(capture_context)[0]["id"])
    poll_result = client.post(f"/rss/sources/{source}/poll", headers=headers)
    assert poll_result.status_code == 409 and poll_result.json()["detail"]["code"] == "superseded"
    assert entry_revisions(capture_context, source) == []
    with Session(engine) as db:
        saved = db.scalars(select(RssSubscription).where(RssSubscription.source_id == source)).one()
        assert saved.paused and saved.last_success is None and saved.lease_id is None


def test_due_worker_shares_one_lease_and_keeps_interrupted_and_offline_gaps(capture_context, monkeypatch):
    client, _, engine, _ = capture_context
    workspace = None
    source = None
    config = client.app.state.settings.revocations
    factory = client.app.state.session_factory
    seen = []

    class Clock(datetime):
        instant = datetime.now(UTC) + timedelta(seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(rss_reader, "datetime", Clock)

    def serve(request):
        if source is not None:
            seen.append(rss_reader.claim_poll(factory, config, workspace, source, manual=True, owner_token=None))
        if "If-None-Match" in request.headers:
            return httpx.Response(304)
        return response(FIRST)

    use_feed(capture_context, serve)
    source = UUID(connect(capture_context)[0]["id"])
    with Session(engine) as db:
        workspace = db.scalars(select(RssSubscription.workspace_id).where(RssSubscription.source_id == source)).one()
    fetcher = client.app.state.rss_fetcher
    assert rss_reader.run_due_feed(factory, config, fetcher)
    Clock.instant += timedelta(minutes=31)
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(RssSubscription).where(RssSubscription.source_id == source).values(
                lease_id=uuid4(), lease_until=Clock.instant - timedelta(seconds=1),
            ))
    finally:
        admin.dispose()
    assert rss_reader.run_due_feed(factory, config, fetcher)
    Clock.instant += timedelta(minutes=50)
    assert rss_reader.run_due_feed(factory, config, fetcher)
    assert seen == ["busy", "busy", "busy"]
    with Session(engine) as db:
        records = list(db.scalars(select(RssCheck).where(RssCheck.source_id == source).order_by(RssCheck.sequence)))
        assert [row.outcome for row in records] == ["first", "failed", "unchanged", "unchanged"]
        assert all(row.covered_from is None for row in records)


def test_older_snapshot_does_not_readmit_retired_rss_content_or_drop_a_new_edit(capture_context):
    client = capture_context[0]
    items = [FIRST]
    use_feed(capture_context, lambda request: response(*items))
    source = UUID(connect(capture_context)[0]["id"])
    poll(capture_context, source)
    retired = ("1", FIRST[1], "Retired synthetic edition")
    items = [retired]
    poll(capture_context, source)
    before, latest = entry_revisions(capture_context, source)
    config = client.app.state.settings.revocations
    approved(capture_context, rules())
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Revision).where(Revision.id == latest.id).values(observed_at=datetime.now(UTC) - timedelta(days=1)))
        assert sweep_local_source(sessionmaker(bind=admin), config, before.workspace_id, source) == 1
        assert [row.id for row in entry_revisions(capture_context, source)] == [before.id]
        with Session(admin) as db, db.begin():
            saved = db.get(RssSubscription, (before.workspace_id, source))
            saved.sequence = 1
            loaded = db.scalars(select(RssEdition).where(RssEdition.source_id == source)).one()
            loaded.digest = digest(FIRST[1], before.origin, before.body)
        assert poll(capture_context, source)["state"] == "unchanged"
        assert len(entry_revisions(capture_context, source)) == 1
        items = [("1", FIRST[1], "New synthetic revision after recovery")]
        assert poll(capture_context, source)["state"] == "updated"
        after = entry_revisions(capture_context, source)
        assert len(after) == 2 and after[-1].source_order > latest.source_order
        with Session(admin) as db, db.begin():
            journal, snapshot = checked_journal(db, config, before.workspace_id)
            replay(db, journal, minimum_epoch=snapshot.epoch)
            saved = db.get(RssSubscription, (before.workspace_id, source))
            assert db.get(Source, (before.workspace_id, source)).enabled
            assert saved.paused and saved.state == "paused" and saved.sample_keys is None
    finally:
        admin.dispose()
