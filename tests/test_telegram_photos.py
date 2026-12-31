import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy import update as update_rows
from sqlalchemy.orm import Session, sessionmaker
from telethon import TelegramClient, errors, functions, types
from telethon.client import downloads
from telethon.sessions import StringSession
from test_album_verification import channel_messages
from test_analysis import QUOTE, seed_projects, stored_idea
from test_mtproto_adapter import resolved
from test_ocr import screenshot
from test_ocr_analysis import OCRFixture, OCRProvider, step
from test_reader import FEED, apply, event, register

from second_brain.analysis.ocr import MAX_IMAGE_BYTES
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.provider import AnalysisRuntime
from second_brain.capture_models import Capture, Job, Revision
from second_brain.jobs import TELEGRAM_PHOTO_PREFIX
from second_brain.policy import AccessMode
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import DirectoryError, ResolvedSource
from second_brain.telegram.models import TelegramBinding, TelegramCapturePhoto
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.mtproto_events import decode_message
from second_brain.telegram.mtproto_media import MediaUnavailable, MtprotoMedia
from second_brain.telegram.normalize import EventKind, PeerKind, PhotoReference, Role, SourceRule
from second_brain.telegram.photo_reader import TelegramPhotoReader
from second_brain.telegram.scoped_client import ScopedTelegramClient, media_request_guard


class FixtureStream:
    def __init__(self, chunks, *, action=None, error=None):
        self.chunks = chunks
        self.action = action
        self.error = error
        self.closed = False
        self.yielded = 0

    async def __aiter__(self):
        if self.error is not None:
            raise self.error
        if self.action is not None:
            await asyncio.to_thread(self.action)
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    async def close(self):
        self.closed = True


def test_attachment_expiry_stops_before_pulling_the_next_chunk():
    stream = FixtureStream([b"first", b"second"])

    class DownloadClient:
        def iter_download(self, *args, **kwargs):
            return stream

    async def allowed():
        return stream.yielded == 0

    async def unexpected_rpc(_):
        pytest.fail("Unexpected metadata request")

    media = MtprotoMedia(MtprotoDirectory(unexpected_rpc, 17), DownloadClient())
    with pytest.raises(MediaUnavailable, match="photo_grant_changed"):
        asyncio.run(media.download_media(object(), 11, 2, "photo", allowed))
    assert stream.yielded == 1 and stream.closed


class FixtureMTProto:
    def __init__(self, messages, data, *, action=None, expire_first=False, length_delta=0):
        self.messages = messages
        self.data = data
        self.action = action
        self.expire_first = expire_first
        self.length_delta = length_delta
        self.requests = []
        self.streams = []
        self.client = MtprotoMedia(MtprotoDirectory(self.rpc, 17), self)

    async def rpc(self, request):
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            assert request.username == FEED.username
            return resolved()
        assert isinstance(request, functions.channels.GetMessagesRequest)
        assert request.channel.channel_id == FEED.id
        requested, = request.id
        message = self.messages[requested.id]
        self.requests.append(requested.id)
        return channel_messages([message], through=30)

    def iter_download(self, file, *, limit, request_size, file_size, dc_id):
        assert isinstance(file, types.InputPhotoFileLocation)
        assert file.id in {message.media.photo.id for message in self.messages.values() if message.media}
        assert file.thumb_size == "x" and dc_id == 2
        assert file_size == len(self.data) and limit == (file_size + request_size - 1) // request_size
        data = self.data
        if self.length_delta < 0:
            data = data[:self.length_delta]
        elif self.length_delta > 0:
            data += b"x" * self.length_delta
        stream = FixtureStream(
            [data[:100], memoryview(data)[100:]], action=self.action,
            error=errors.FileReferenceExpiredError(None) if self.expire_first and not self.streams else None,
        )
        self.streams.append(stream)
        return stream


def wire(update, size, **overrides):
    photo = types.Photo(
        update.photo_id, 990, b"synthetic-location", update.occurred_at,
        [types.PhotoSize("x", 850, 220, size)], 2,
    )
    fields = {
        "date": update.occurred_at, "message": update.text or "", "edit_date": update.edited_at,
        "grouped_id": update.grouped_id, "media": types.MessageMediaPhoto(photo=photo),
    }
    return types.Message(update.message.message_id, types.PeerChannel(FEED.id), **(fields | overrides))


def make_reader(context, source, transport, *, enabled=True):
    client, _, engine, _ = context
    settings = replace(
        client.app.state.settings,
        telegram_photo_sources=frozenset({source[1]}) if enabled else frozenset(),
    )
    return TelegramPhotoReader(sessionmaker(bind=engine, expire_on_commit=False), settings, transport, OCRFixture())


def photo_rows(db):
    return db.scalars(select(TelegramCapturePhoto).order_by(TelegramCapturePhoto.message_id)).all()


def photo_jobs(db):
    return db.scalars(select(Job).where(Job.stage.startswith(TELEGRAM_PHOTO_PREFIX, autoescape=True))).all()


def test_native_photo_without_caption_runs_from_reader_through_ocr_idea(capture_context):
    client, _, db_engine, _ = capture_context
    seed_projects(capture_context)
    source = register(capture_context, FEED)
    data = screenshot(fmt="JPEG")
    update = event(message=101, position=12, text=None, photo_id=7001, revision_order=1)
    original = wire(update, len(data))
    decoded = decode_message(original, FEED, 12, AccessMode.ANALYZE, revision_order=1)
    assert decoded is not None and decoded.photo_id == 7001
    assert apply(capture_context, source, FEED, (decoded,), VerifiedRange(10, 12)).accepted == 1
    transport = FixtureMTProto({101: original}, data, expire_first=True)
    assert not asyncio.run(make_reader(capture_context, source, transport.client, enabled=False).work_once())
    with Session(db_engine) as db:
        capture = db.scalars(select(Capture)).one()
        revision = db.get(Revision, (source[0], source[1], capture.revision_id))
        assert revision.mode == AccessMode.ANALYZE and revision.body == ""
        manifest, = photo_rows(db)
        assert (manifest.message_id, manifest.photo_id, manifest.revision_id) == (101, 7001, revision.id)
        assert photo_jobs(db)[0].state == "ready"
        capture_id = capture.id
    assert not transport.requests and not transport.streams
    assert step(capture_context)  # The ordinary worker can finish prepare, but cannot take the download.
    assert not step(capture_context)
    reader = make_reader(capture_context, source, transport.client)
    assert asyncio.run(reader.work_once())
    assert not asyncio.run(reader.work_once())
    assert len(transport.streams) == 2 and all(stream.closed for stream in transport.streams)
    assert transport.requests == [101, 101, 101]
    with Session(db_engine) as db:
        ocr = db.scalars(select(OCRSnapshot)).one()
        assert ocr.image_digest == sha256(data).hexdigest() and ocr.media_type == "image/jpeg"
        assert ocr.revision_id == revision.id and photo_jobs(db)[0].state == "done"
    approved = frozenset({source[1]})
    provider = OCRProvider()
    runtime = AnalysisRuntime(provider, 500, approved, ocr_sources=approved)
    assert step(capture_context, runtime)
    proposal = client.get(f"/ideas/{stored_idea(capture_context)}").json()
    fragment, = proposal["fragments"]
    assert fragment["quote"] == QUOTE and fragment["ocr"]["capture_id"] == str(capture_id)


def test_photo_replacement_is_a_new_edition_and_legacy_replay_has_no_backfill(capture_context):
    source = register(capture_context, FEED)
    legacy = event(message=101, position=12, revision_order=1)
    assert apply(capture_context, source, FEED, (legacy,), VerifiedRange(10, 12)).accepted == 1
    assert apply(capture_context, source, FEED, (replace(legacy, photo_id=7001),)).repeats == 1
    with Session(capture_context[2]) as db:
        assert not photo_rows(db) and not photo_jobs(db)
    first = replace(legacy, revision_order=15, position=14, photo_id=7001,
                    edited_at=legacy.occurred_at + timedelta(seconds=2))
    second = replace(first, revision_order=17, position=16, photo_id=7002,
                     edited_at=legacy.occurred_at + timedelta(seconds=4))
    for update in (first, second):
        assert apply(capture_context, source, FEED, (update,)).accepted == 1
        assert apply(capture_context, source, FEED, (update,)).repeats == 1
    with Session(capture_context[2]) as db:
        assert {row.photo_id for row in photo_rows(db)} == {7001, 7002}
        revisions = db.scalars(select(Revision)).all()
        assert len({row.digest for row in revisions}) == 3
        assert {row.body for row in revisions} == {legacy.text}


def test_closed_album_keeps_each_photo_and_detects_replacement(capture_context):
    source = register(capture_context, FEED)
    group = 71
    first = event(message=101, position=12, grouped_id=group, text=None, photo_id=7001, revision_order=1)
    second = event(message=102, position=13, grouped_id=group, photo_id=7002, revision_order=1)
    outcome = apply(capture_context, source, FEED, (first, second), VerifiedRange(10, 13), closed_albums={group})
    assert outcome.accepted == 1
    assert apply(capture_context, source, FEED, (first, second), VerifiedRange(10, 13),
                 closed_albums={group}).repeats == 1
    changed = replace(second, photo_id=7003, position=15, revision_order=16,
                      edited_at=second.occurred_at + timedelta(seconds=4))
    assert apply(capture_context, source, FEED, (changed,), VerifiedRange(13, 15), closed_albums={group}).accepted == 1
    with Session(capture_context[2]) as db:
        first_rev, latest = db.scalars(select(Revision).order_by(Revision.source_order)).all()
        assert first_rev.body == latest.body == second.text and first_rev.digest != latest.digest
        manifested = {(row.revision_id, row.message_id, row.photo_id) for row in photo_rows(db)}
        assert manifested == {
            (first_rev.id, 101, 7001), (first_rev.id, 102, 7002),
            (latest.id, 101, 7001), (latest.id, 102, 7003),
        }


@pytest.mark.parametrize("reason", ["reference", "forward", "protected", "spoiler", "message_ttl", "photo_ttl"])
def test_media_excluded_before_any_photo_job(capture_context, reason):
    allowed = AccessMode.REFERENCE if reason == "reference" else AccessMode.ANALYZE
    source = register(capture_context, FEED, mode=allowed)
    update = event(message=101, photo_id=7001)
    original = wire(update, 1000)
    if reason == "forward":
        original.fwd_from = types.MessageFwdHeader(update.occurred_at)
    elif reason == "protected":
        original.noforwards = True
    elif reason == "spoiler":
        original.media.spoiler = True
    elif reason == "message_ttl":
        original.ttl_period = 60
    elif reason == "photo_ttl":
        original.media.ttl_seconds = 60
    decoded = decode_message(original, FEED, 12, allowed, revision_order=1)
    assert decoded is not None and decoded.photo_id is None
    apply(capture_context, source, FEED, (decoded,), VerifiedRange(10, 12))
    with Session(capture_context[2]) as db:
        assert not photo_rows(db) and not photo_jobs(db)


@pytest.mark.parametrize(
    "change", [
        "different_photo", "oversize", "short", "extra", "removed", "deleted", "revoked",
        "protected", "late_protection",
    ],
)
def test_photo_result_is_discarded_on_mismatch_or_revocation(capture_context, change):
    client, headers, engine, _ = capture_context
    source = register(capture_context, FEED)
    data = screenshot(fmt="JPEG")
    update = event(message=101, photo_id=7001, revision_order=1)
    assert apply(capture_context, source, FEED, (update,), VerifiedRange(10, 12)).accepted == 1
    remote = replace(update, photo_id=7010) if change == "different_photo" else update
    size = MAX_IMAGE_BYTES + 1 if change == "oversize" else len(data)
    messages = {101: wire(remote, size)}
    if change == "protected":
        messages[101].noforwards = True

    def mid_download():
        if change == "revoked":
            response = client.post(f"/sources/{source[1]}/revoke", headers=headers)
            assert response.status_code == 200
        elif change == "removed":
            messages[101] = types.MessageEmpty(101, types.PeerChannel(FEED.id))
        elif change == "deleted":
            apply(capture_context, source, FEED, (
                event(message=101, position=13, kind=EventKind.DELETE),
            ), VerifiedRange(12, 13))
        elif change == "late_protection":
            messages[101].noforwards = True

    transport = FixtureMTProto(messages, data, action=mid_download,
                               length_delta={"short": -1, "extra": 1}.get(change, 0))
    reader = make_reader(capture_context, source, transport.client)
    assert asyncio.run(reader.work_once())
    assert len(transport.streams) == (0 if change in {"different_photo", "oversize", "protected"} else 1)
    assert all(stream.closed for stream in transport.streams)
    with Session(engine) as db:
        assert list(db.scalars(select(OCRSnapshot))) == []
        if change in {"revoked", "deleted"}:
            assert not photo_rows(db) and not photo_jobs(db)
        else:
            assert photo_jobs(db)[0].state == "failed"
        if change in {"protected", "late_protection"}:
            assert db.get(TelegramBinding, source[:2]).blocked_reason == "message_copy_restricted"


@pytest.mark.parametrize("when", ["before", "during"])
def test_pausing_scope_does_not_consume_queued_photo_job(capture_context, when):
    client, headers, engine, _ = capture_context
    source = register(capture_context, FEED)
    data = screenshot(fmt="JPEG")
    update = event(message=101, photo_id=7001, revision_order=1)
    assert apply(capture_context, source, FEED, (update,), VerifiedRange(10, 12)).accepted == 1
    endpoint = f"/sources/{source[1]}/pause"

    def pause():
        response = client.post(endpoint, headers=headers, json={"paused": True, "generation": 1})
        assert response.status_code == 200 and response.json()["generation"] == 2

    transport = FixtureMTProto({101: wire(update, len(data))}, data, action=pause if when == "during" else None)
    reader = make_reader(capture_context, source, transport.client)
    if when == "before":
        pause()
    assert asyncio.run(reader.work_once()) == (when == "during")
    assert not asyncio.run(reader.work_once())
    with Session(engine) as db, db.begin():
        job, = photo_jobs(db)
        assert job.state == "ready" and job.attempts == 0
        assert not db.scalars(select(OCRSnapshot)).all()
        db.execute(update_rows(Job).where(Job.id == job.id).values(available_at=datetime.now(UTC)))
    resume = client.post(endpoint, headers=headers, json={"paused": False, "generation": 2})
    assert resume.status_code == 200
    transport.action = None
    assert asyncio.run(reader.work_once())
    with Session(engine) as db:
        assert photo_jobs(db)[0].state == "done"
        assert db.scalars(select(OCRSnapshot)).one().image_digest == sha256(data).hexdigest()


@pytest.mark.parametrize("failure", ["different_owner", "hidden_topic"])
def test_photo_scope_requires_current_collection_owner_and_topic(failure):
    peer = replace(FEED, kind=PeerKind.SUPERGROUP, forum=True)
    observed = event(peer, message=101, photo_id=7001)
    found = types.Channel(peer.id, "Synthetic collection", types.ChatPhotoEmpty(), observed.occurred_at,
                          megagroup=True, forum=True, creator=True, username=peer.username, access_hash=31)
    calls = []

    async def rpc(request):
        calls.append(request)
        assert isinstance(request, functions.contacts.ResolveUsernameRequest)
        return types.contacts.ResolvedPeer(types.PeerChannel(peer.id), [found], [])

    class Directory(MtprotoDirectory):
        async def describe(self, channel, username, *, topic_id=None, before_rpc=None):
            assert topic_id == 41
            return ResolvedSource(peer, "Synthetic collection", (Role.COLLECTION,), owner_id=self.account_id)

    directory = Directory(rpc, 99 if failure == "different_owner" else 17)
    adapter = MtprotoMedia(directory, FixtureMTProto({}, bytearray()))
    rule = SourceRule(peer.id, peer.username, Role.COLLECTION, observed.occurred_at,
                      topic_id=41, owner_id=17)

    async def allowed():
        return True

    with pytest.raises(DirectoryError, match="scope_unavailable"):
        asyncio.run(adapter.current_photo(rule, peer, PhotoReference(101, 7001, None, None), allowed))
    assert len(calls) == 1


def test_native_file_retry_checks_access_before_resending(monkeypatch):
    calls = []

    async def transport(self, sender, request, **kwargs):
        assert isinstance(request, functions.upload.GetFileRequest)
        calls.append(request)
        raise errors.TimedOutError(request, "synthetic timeout")

    async def allowed():
        return not calls

    monkeypatch.setattr(TelegramClient, "_call", transport)
    monkeypatch.setattr(downloads, "TIMED_OUT_SLEEP", 0)
    session = StringSession()
    session.set_dc(2, "127.0.0.1", 443)
    client = ScopedTelegramClient(session, 1, "synthetic")
    adapter = MtprotoMedia(None, client)
    location = types.InputDocumentFileLocation(101, 2, b"sample", "")
    with pytest.raises(MediaUnavailable, match="pdf_grant_changed"):
        asyncio.run(adapter.download_media(location, 2, 2, "pdf", allowed))
    assert len(calls) == 1
    assert media_request_guard.get() is None


@pytest.mark.parametrize("error", [
    ValueError("Synthetic datacenter unavailable"), errors.TypeNotFoundError(0, b"synthetic"),
])
def test_telethon_download_error_retries_without_ending_the_reader(capture_context, error):
    source = register(capture_context, FEED)
    data = screenshot(fmt="JPEG")
    update = event(message=101, photo_id=7001, revision_order=1)
    apply(capture_context, source, FEED, (update,), VerifiedRange(10, 12))

    def unavailable():
        raise error

    transport = FixtureMTProto({101: wire(update, len(data))}, data, action=unavailable)
    reader = make_reader(capture_context, source, transport.client)
    assert asyncio.run(reader.work_once())
    with Session(capture_context[2]) as db, db.begin():
        job, = photo_jobs(db)
        assert job.state == "ready" and job.attempts == 1 and job.last_error == "transient_error"
        assert not db.scalars(select(OCRSnapshot)).all()
        db.execute(update_rows(Job).where(Job.id == job.id).values(available_at=datetime.now(UTC)))
    assert transport.streams[0].closed
    transport.action = None
    assert asyncio.run(reader.work_once())
    with Session(capture_context[2]) as db:
        assert photo_jobs(db)[0].state == "done"
