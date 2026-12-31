from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session
from test_inbox import fixture_admin

from second_brain.capture_models import Grant, Source
from second_brain.revocation_models import RevocationReceipt
from second_brain.telegram.bridge import KEY_HEADER, Bridge, RemoteDirectory
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import Choice, DirectoryError, ResolvedSource
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.normalize import (
    ActorKind,
    EventKind,
    MessageKey,
    Peer,
    PeerKind,
    Role,
    Update,
)
from second_brain.telegram.reader import ReadBatch
from second_brain.telegram.service import build_reader

ORIGIN = Peer(9007199254740993, "fixture_forum", PeerKind.SUPERGROUP, public=True, forum=True)
OPTIONS = ResolvedSource(
    ORIGIN, "Synthetic forum", (Role.COLLECTION, Role.FEED), owner_id=17,
    topics=(Choice(41, "Tools"), Choice(42, "Agents")), authors=(Choice(22, "Sample author"),),
)


class FixtureDirectory:
    options = OPTIONS
    wait: tuple[Event, Event] | None = None
    protected = False
    gap = False
    reconcile_error = None

    def resolve(self, username, *, topic_id=None):
        if username != self.options.peer.username:
            raise DirectoryError("not_public")
        if topic_id is None:
            return self.options
        return replace(self.options, topics=tuple(topic for topic in self.options.topics if topic.id == topic_id))

    def reconcile(self, rule, peer, generation, after, *, mode):
        if self.reconcile_error:
            raise DirectoryError(self.reconcile_error)
        if self.wait is not None:
            called, resume = self.wait
            called.set()
            assert resume.wait(10)
        start = after if after is not None else 10
        event = Update(
            message=MessageKey(peer.id, 101), position=start + 4, occurred_at=rule.since + timedelta(seconds=1),
            actor_kind=ActorKind.USER, actor_id=17, topic_id=rule.topic_id,
            text="Synthetic material", copy_protected=self.protected,
        )
        verified = VerifiedRange(start, start + (2 if self.gap else 4))
        return ReadBatch(peer, generation, (event,), verified, start_after=start if after is None else None)


@pytest.fixture
def sources(capture_context):
    client, headers, _, _ = capture_context
    adapter = FixtureDirectory()
    client.app.state.source_directory = adapter
    return client, headers, adapter


def input_for(**overrides):
    return {
        "address": "@fixture_forum", "expected_peer_id": str(ORIGIN.id),
        "expected_peer_kind": ORIGIN.kind, "role": "collection", "topic_id": "41",
        "allowed_author_ids": [], **overrides,
    }


def register(sources, **overrides):
    client, headers, _ = sources
    response = client.post("/sources", headers=headers, json=input_for(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


def grant(capture_context, source_id, mode):
    engine = fixture_admin(capture_context)
    try:
        with Session(engine) as db, db.begin():
            binding = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == UUID(source_id))).one()
            record = db.get(Grant, (binding.workspace_id, binding.source_id, binding.policy_ref))
            assert record is not None
            record.mode = mode
    finally:
        engine.dispose()


def change(sources, source, action, **fields):
    client, headers, _ = sources
    return client.post(f"/sources/{source['id']}/{action}", headers=headers, json={
        "generation": source["generation"], **fields,
    })


def test_registration_resolves_again_and_starts_without_a_grant(capture_context, sources):
    client, headers, adapter = sources
    assert client.post("/sources/check", json={"address": "@fixture_forum"}).status_code == 403
    assert client.post("/sources/check", headers=headers, json={"address": "https://t.me/+example"}).status_code == 422
    assert client.post("/sources/check", headers=headers, json={"address": "@unknown_fixture"}).status_code == 422
    checked = client.post("/sources/check", headers=headers, json={"address": "https://t.me/fixture_forum"})
    assert checked.status_code == 200 and checked.json()["peer_id"] == str(ORIGIN.id)
    adapter.options = replace(OPTIONS, peer=replace(ORIGIN, id=ORIGIN.id + 1))
    assert client.post("/sources", headers=headers, json=input_for()).status_code == 409
    adapter.options = OPTIONS
    for fields in ({"role": "editorial"}, {"topic_id": "200"}, {"allowed_author_ids": ["29"]}, {"mode": "analyze"}):
        assert client.post("/sources", headers=headers, json=input_for(**fields)).status_code == 422
    assert client.get("/sources").json() == []

    source = register(sources)
    assert source["mode"] == "deny" and source["coverage"] is None
    assert client.get("/sources").json() == [source]
    assert client.get(f"/sources/{source['id']}/preview").status_code == 404
    assert change(sources, source, "coverage").status_code == 409
    assert client.post("/sources", headers=headers, json=input_for()).status_code == 409
    with Session(capture_context[2]) as db:
        with pytest.raises(ProgrammingError):
            db.execute(text("UPDATE capture_grants SET mode = 'analyze'"))
        db.rollback()
        with pytest.raises(ProgrammingError):
            db.execute(text("DELETE FROM capture_sources"))


def test_reader_bridge_only_fetches_a_registered_scope_with_a_current_grant(capture_context, sources, monkeypatch):
    client, headers, adapter = sources
    adapter.options = replace(OPTIONS, start_after=70)
    original = adapter.reconcile
    calls = []

    def observe(rule, peer, generation, after, *, mode):
        calls.append((after, mode))
        return original(rule, peer, generation, after, mode=mode)

    monkeypatch.setattr(adapter, "reconcile", observe)
    bridge = Bridge(8760, "0" * 64)
    settings = client.app.state.settings
    with TestClient(build_reader(settings, bridge, adapter), base_url=bridge.url) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        assert reader.post("/resolve", json={"username": ORIGIN.username}).status_code == 401
        access = {KEY_HEADER: bridge.key}
        assert reader.post("/reconcile", headers=access, json={"username": ORIGIN.username}).status_code == 422
        assert reader.post("/reconcile", headers=access, json={
            "workspace_id": str(uuid4()), "source_id": str(uuid4()), "generation": 1,
        }).status_code == 503
        client.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        source = register(sources)
        assert source["coverage"] is None
        assert change(sources, source, "coverage").status_code == 409
        assert calls == []
        grant(capture_context, source["id"], "reference")
        covered = change(sources, source, "coverage")
        assert covered.status_code == 200, covered.text
        assert covered.json()["coverage"]["through"] == "74"
        assert calls == [(70, "reference")]
        assert client.get(f"/sources/{source['id']}/preview", headers=headers).json()["items"][0]["body"] is None


def test_reader_bridge_verifies_topics_outside_the_discovery_page(capture_context, sources, monkeypatch):
    client, headers, adapter = sources
    adapter.options = replace(OPTIONS, topics=(Choice(41, "First page"),), start_after=70)
    resolve = adapter.resolve
    calls = []

    def resolve_topic(username, *, topic_id=None):
        calls.append(topic_id)
        found = resolve(username, topic_id=topic_id)
        if topic_id in (141, 142):
            return replace(found, topics=(Choice(topic_id, "Outside the discovery page"),))
        return found

    monkeypatch.setattr(adapter, "resolve", resolve_topic)
    bridge = Bridge(8760, "0" * 64)
    with TestClient(build_reader(client.app.state.settings, bridge, adapter), base_url=bridge.url) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        client.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        discovery = client.post("/sources/check", headers=headers, json={"address": "@fixture_forum"})
        assert discovery.status_code == 200 and [topic["id"] for topic in discovery.json()["topics"]] == ["41"]
        source = register(sources, topic_id="141")
        assert source["mode"] == "deny" and source["topic_id"] == "141"
        grant(capture_context, source["id"], "reference")
        checked = change(sources, source, "recheck")
        assert checked.status_code == 200 and checked.json()["blocked_reason"] is None
        covered = change(sources, checked.json(), "coverage")
        assert covered.status_code == 200 and covered.json()["coverage"]["through"] == "74"
        missing = change(sources, covered.json(), "settings", topic_id="143", allowed_author_ids=[])
        assert missing.status_code == 422
        assert client.get(f"/sources/{source['id']}").json()["topic_id"] == "141"
        edited = change(sources, covered.json(), "settings", topic_id="142", allowed_author_ids=[])
        assert edited.status_code == 200 and edited.json()["topic_id"] == "142" and edited.json()["mode"] == "deny"
        invalid = client.post("/sources", headers=headers, json=input_for(topic_id=str(2**31)))
        assert invalid.status_code == 422 and calls == [None, 141, 141, 141, 143, 142]


def test_manual_reconciliation_observes_fresh_remote_pts(capture_context, sources, monkeypatch):
    _, _, adapter = sources
    adapter.options = replace(OPTIONS, start_after=70)
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    observed = 72

    def reconcile(rule, peer, generation, after, *, mode):
        assert after == 70
        return ReadBatch(
            peer, generation, (), observed_through=observed, track_transport=True, requested_after=after,
        )

    monkeypatch.setattr(adapter, "reconcile", reconcile)
    for remote, observed, highest in ((80, 72, "80"), (75, 82, "82"), (74, 74, "82")):
        adapter.options = replace(OPTIONS, start_after=remote)
        response = change(sources, source, "coverage")
        assert response.status_code == 200, response.text
        coverage = response.json()["coverage"]
        assert coverage["through"] == "70"
        assert coverage["highest_seen"] == highest
        assert coverage["gap_after"] == "70" and coverage["gap_through"] == highest


def test_transport_advances_past_an_unsettled_album(capture_context, sources, monkeypatch):
    client, _, adapter = sources
    adapter.options = replace(OPTIONS, start_after=70)
    calls = []

    def reconcile(rule, peer, generation, after, *, mode):
        calls.append(after)
        first = after == 70
        member = Update(
            message=MessageKey(peer.id, 101 if first else 102), position=after + 4,
            occurred_at=rule.since + timedelta(seconds=1), actor_kind=ActorKind.CHANNEL,
            actor_id=peer.id, topic_id=rule.topic_id,
            grouped_id=200 if first else None, revision_order=1, first_possible_position=after + 1,
        )
        return ReadBatch(peer, generation, (member,), VerifiedRange(after, after + 4),
                         track_transport=True, requested_after=after)

    monkeypatch.setattr(adapter, "reconcile", reconcile)
    source = register(sources, role="feed", topic_id=None)
    grant(capture_context, source["id"], "reference")
    first = change(sources, source, "coverage")
    second = change(sources, source, "coverage")
    assert first.status_code == second.status_code == 200
    assert calls == [70, 74]
    assert second.json()["coverage"]["through"] == "70"
    assert second.json()["coverage"]["gap_through"] == "78"
    assert len(client.get(f"/sources/{source['id']}/preview").json()["items"]) == 1


def test_reconciliation_settings_and_pause_are_bound_to_generation(capture_context, sources):
    client, _, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    adapter.gap = True
    covered = change(sources, source, "coverage")
    assert covered.status_code == 200, covered.text
    data = covered.json()
    assert data["coverage"]["through"] == "12"
    assert data["coverage"]["highest_seen"] == "14"
    assert data["coverage"]["gap_after"] == "12" and data["coverage"]["gap_through"] == "14"
    preview = client.get(f"/sources/{source['id']}/preview").json()["items"]
    assert len(preview) == 1 and preview[0]["body"] is None
    assert preview[0]["origin"] == "https://t.me/fixture_forum/101"

    paused = change(sources, data, "pause", paused=True).json()
    assert paused["paused"] and paused["coverage"] == data["coverage"]
    assert change(sources, data, "coverage").status_code == 409
    assert change(sources, paused, "coverage").status_code == 409
    resumed = change(sources, paused, "pause", paused=False).json()
    assert resumed["generation"] > paused["generation"] and not resumed["paused"]

    called, finish = Event(), Event()
    adapter.wait = called, finish
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(change, sources, resumed, "coverage")
        try:
            assert called.wait(10)
            edited = change(sources, resumed, "settings", topic_id="42", allowed_author_ids=["22"])
            assert edited.status_code == 200, edited.text
        finally:
            finish.set()
        assert pending.result(timeout=10).status_code == 409
    current = client.get(f"/sources/{source['id']}").json()
    assert current["topic_id"] == "42" and current["allowed_author_ids"] == ["22"]
    assert current["coverage"] is None and current["last_received_at"] is None
    assert current["mode"] == "deny"
    assert change(sources, current, "coverage").status_code == 409
    assert client.get(f"/sources/{source['id']}/preview").status_code == 404
    evidence = client.get(f"/evidence/{source['id']}/{preview[0]['revision_id']}")
    assert evidence.status_code == 200 and evidence.json()["origin"] == preview[0]["origin"]
    assert register(sources)["id"] != source["id"]


def test_reuse_and_revoke_close_preview(capture_context, sources):
    client, headers, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    path = f"/sources/{source['id']}"
    assert client.get(path + "/preview").json()["items"][0]["body"] == "Synthetic material"
    grant(capture_context, source["id"], "reference")
    assert client.get(path + "/preview").json()["items"][0]["body"] is None

    adapter.options = replace(OPTIONS, peer=replace(ORIGIN, id=ORIGIN.id + 1))
    assert change(sources, source, "coverage").status_code == 409
    checked = client.get(path).json()
    assert checked["blocked_reason"] == "address_reassigned" and checked["peer_id"] == source["peer_id"]
    assert client.get(path + "/preview").status_code == 404
    assert change(sources, checked, "pause", paused=False).status_code == 409
    adapter.options = OPTIONS
    restored = change(sources, checked, "recheck").json()
    assert restored["blocked_reason"] is None and restored["mode"] == "reference"

    assert client.post(path + "/revoke", headers=headers).status_code == 200
    assert client.get(path).json()["revoked"] is True
    assert client.get(path + "/preview").status_code == 404
    assert change(sources, restored, "settings", topic_id="42", allowed_author_ids=[]).status_code == 404
    assert client.post("/sources", headers=headers, json=input_for()).status_code == 409
    with Session(capture_context[2]) as db:
        assert db.scalars(select(Source).where(Source.kind == "telegram")).one().id == UUID(source["id"])


@pytest.mark.parametrize("later_rpc_failed", [False, True])
def test_stale_reconciliation_preserves_deletion_after_topic_change(
    capture_context, sources, monkeypatch, later_rpc_failed,
):
    client, _, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "reference")
    assert change(sources, source, "coverage").status_code == 200
    preview = client.get(f"/sources/{source['id']}/preview").json()["items"][0]
    evidence = f"/evidence/{source['id']}/{preview['revision_id']}"
    called, finish = Event(), Event()

    def report_deletion(rule, peer, generation, after, *, mode):
        called.set()
        assert finish.wait(10)
        deletion = Update(MessageKey(peer.id, 101), after + 1, rule.since, EventKind.DELETE)
        if later_rpc_failed:
            raise DirectoryError("unavailable", deletions=(deletion,))
        return ReadBatch(peer, generation, (deletion,), VerifiedRange(after, after + 1))

    monkeypatch.setattr(adapter, "reconcile", report_deletion)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(change, sources, source, "coverage")
        try:
            assert called.wait(10)
            edited = change(sources, source, "settings", topic_id="42", allowed_author_ids=[])
            assert edited.status_code == 200, edited.text
            assert client.get(evidence).status_code == 200
        finally:
            finish.set()
        assert pending.result(timeout=10).status_code == 409
    assert client.get(evidence).status_code == 404
    current = client.get(f"/sources/{source['id']}").json()
    assert current["generation"] == edited.json()["generation"]
    assert current["coverage"] is None


def test_peer_recheck_cannot_clear_a_message_copy_restriction(capture_context, sources):
    client, _, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    adapter.protected = True
    blocked = change(sources, source, "coverage").json()
    assert blocked["blocked_reason"] == "message_copy_restricted"
    assert blocked["coverage"]["through"] == "14"
    assert change(sources, blocked, "recheck").json()["blocked_reason"] == "message_copy_restricted"
    assert client.get(f"/sources/{source['id']}/preview").status_code == 404


def test_missing_topic_can_be_replaced_without_inheriting_its_grant(capture_context, sources):
    client, _, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    adapter.options = replace(OPTIONS, topics=(Choice(42, "Agents"),))
    stopped = change(sources, source, "recheck").json()
    assert stopped["blocked_reason"] == "topic_unavailable"
    assert change(sources, stopped, "settings", topic_id="42").status_code == 422
    repaired = change(sources, stopped, "settings", topic_id="42", allowed_author_ids=[])
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["blocked_reason"] is None and repaired.json()["mode"] == "deny"
    assert client.get(f"/sources/{source['id']}/preview").status_code == 404


def test_revoked_scope_survives_a_restore_from_before_registration(capture_context, sources):
    client, headers, _ = sources
    source = register(sources)
    moved = change(sources, source, "settings", topic_id="42", allowed_author_ids=[])
    assert moved.status_code == 200, moved.text
    assert client.post(f"/sources/{source['id']}/revoke", headers=headers).status_code == 200
    engine = fixture_admin(capture_context)
    try:
        with Session(engine) as db, db.begin():
            binding = db.scalars(select(TelegramBinding)).one()
            key = binding.workspace_id, binding.source_id
            db.delete(binding)
            db.flush()
            for record in db.scalars(select(Grant).where(Grant.source_id == key[1])):
                db.delete(record)
            receipt = db.get(RevocationReceipt, key)
            saved_source = db.get(Source, key)
            assert receipt is not None and saved_source is not None
            db.delete(receipt)
            db.flush()
            db.delete(saved_source)
    finally:
        engine.dispose()
    assert client.get("/sources").json() == []
    assert client.post("/sources", headers=headers, json=input_for(topic_id="42")).status_code == 409
    assert register(sources)["topic_id"] == "41"


def test_restored_binding_cannot_publish_under_a_later_revoked_scope(capture_context, sources):
    client, headers, _ = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    item = client.get(f"/sources/{source['id']}/preview").json()["items"][0]
    assert change(sources, source, "settings", topic_id="42", allowed_author_ids=[]).status_code == 200
    replacement = register(sources)
    assert client.post(f"/sources/{replacement['id']}/revoke", headers=headers).status_code == 200
    engine = fixture_admin(capture_context)
    try:
        with Session(engine) as db, db.begin():
            moved = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == UUID(source["id"]))).one()
            newer = db.get(TelegramBinding, (moved.workspace_id, UUID(replacement["id"])))
            assert newer is not None
            old_policy = db.scalars(select(Grant).where(
                Grant.source_id == UUID(source["id"]), Grant.mode == "analyze",
            )).one()
            db.delete(newer)
            db.flush()
            moved.topic_id, moved.policy_ref = 41, old_policy.id
    finally:
        engine.dispose()
    source_path = f"/sources/{source['id']}"
    assert client.get(source_path).json()["revoked"] is True
    assert client.get(source_path + "/preview").status_code == 404
    assert client.get(f"/evidence/{source['id']}/{item['revision_id']}").status_code == 404
    assert client.get("/inbox").json()["items"] == []


def test_loss_of_public_access_during_reconciliation_closes_preview(capture_context, sources):
    client, _, adapter = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    assert change(sources, source, "coverage").status_code == 200
    path = f"/sources/{source['id']}"
    assert client.get(path + "/preview").status_code == 200
    adapter.reconcile_error = "not_public"
    assert change(sources, source, "coverage").status_code == 503
    assert client.get(path).json()["blocked_reason"] == "not_public"
    assert client.get(path + "/preview").status_code == 404


def test_source_api_shows_a_gap_until_album_is_verified(capture_context, sources, monkeypatch):
    client, _, directory = sources
    source = register(sources)
    grant(capture_context, source["id"], "analyze")
    closed = False

    def reconcile(rule, peer, generation, after, *, mode):
        parts = tuple(Update(
            message=MessageKey(peer.id, message), position=position, occurred_at=rule.since + timedelta(seconds=1),
            actor_kind=ActorKind.USER, actor_id=17, topic_id=rule.topic_id, grouped_id=71,
            text=f"Synthetic album part {message}",
        ) for message, position in ((101, 12), (102, 14)))
        return ReadBatch(
            peer, generation, parts, VerifiedRange(after or 10, 14), start_after=10 if after is None else None,
            closed_albums=frozenset({71}) if closed else frozenset(),
        )

    monkeypatch.setattr(directory, "reconcile", reconcile)
    path = f"/sources/{source['id']}"
    open_reply = change(sources, source, "coverage")
    assert open_reply.status_code == 200 and open_reply.json()["coverage"]["through"] == "11"
    assert open_reply.json()["coverage"]["gap_through"] == "14"
    assert client.get(path + "/preview").json()["items"] == []
    closed = True
    settled_reply = change(sources, source, "coverage")
    assert settled_reply.status_code == 200 and settled_reply.json()["coverage"]["through"] == "14"
    assert settled_reply.json()["coverage"]["gap_through"] is None
    items = client.get(path + "/preview").json()["items"]
    assert len(items) == 1 and items[0]["body"] == "Synthetic album part 101\n\nSynthetic album part 102"
