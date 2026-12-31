import asyncio
from base64 import b64decode
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from telethon import errors, types
from test_access import PASSPHRASE, bind, client_for

from second_brain.auth import COOKIE, digest, lock_owner_session
from second_brain.settings import Settings
from second_brain.telegram import service
from second_brain.telegram.bridge import KEY_HEADER, Bridge, RemoteDirectory
from second_brain.telegram.catalog import CatalogPage
from second_brain.telegram.qr_login import QrLogin
from second_brain.telegram.qr_types import QrError, QrOwner
from second_brain.telegram.session_file import SessionFile

USER = types.User(id=17, first_name="Fixture")
QR_ROUTE = "/owner/telegram/qr-login"
SEALED_FIXTURE = "synthetic-session-fixture"


class LoginFixture:
    def __init__(self, changed, *, two_step=False, expire_first=False):
        self.changed = changed
        self.two_step = two_step
        self.expire_first = expire_first
        self.calls = 0
        self.accepted = False
        self.confirmed = False
        self.closed = False

    async def open(self):
        pass

    async def issue(self):
        self.calls += 1
        if self.accepted:
            if self.two_step:
                raise errors.SessionPasswordNeededError(request=None)
            authorization = types.auth.Authorization(user=USER)
            return types.auth.LoginTokenSuccess(authorization=authorization)
        expires = -1 if self.expire_first and self.calls == 1 else 30
        return types.auth.LoginToken(expires=datetime.now(UTC) + timedelta(seconds=expires), token=b"synthetic QR fixture")

    async def password(self, secret):
        if secret.get_secret_value() != "synthetic second password":
            raise errors.PasswordHashInvalidError(request=None)
        return USER

    async def accept(self, result):
        return result.authorization.user

    async def confirm(self):
        self.confirmed = True
        return USER

    async def close(self):
        self.closed = True

    def serialized(self):
        return SEALED_FIXTURE

    def scan(self):
        self.accepted = True
        self.changed.set()


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(.01)


def test_qr_password_retry_and_cancel_are_bound_to_the_attempt():
    async def exercise():
        owner = QrOwner(workspace_id=uuid4(), session_digest="a" * 64)
        different_login = QrOwner(workspace_id=owner.workspace_id, session_digest="b" * 64)
        connections = []
        committed = []
        activation = asyncio.Event()

        def connect(changed):
            connection = LoginFixture(changed, two_step=True, expire_first=True)
            connections.append(connection)
            return connection

        async def commit(actor, value, publish):
            publish(lambda: committed.append((actor, value)))

        login = QrLogin(connect, reader=lambda: "missing", commit=commit, activate=activation.set)
        original = login.start(owner)
        assert login.start(owner).attempt_id == original.attempt_id
        with pytest.raises(QrError, match="telegram_qr_in_progress"):
            login.start(different_login)
        with pytest.raises(QrError, match="telegram_qr_attempt_unavailable"):
            login.status(different_login, original.attempt_id)
        await until(lambda: login.status(owner, original.attempt_id).state == "scanning")
        first = login.status(owner, original.attempt_id)
        assert first.expires_at > datetime.now(UTC) and b64decode(first.qr_png).startswith(b"\x89PNG")
        assert connections[0].calls == 2
        connections[0].scan()
        await until(lambda: login.status(owner, first.attempt_id).state == "password")
        prompt = login.status(owner, first.attempt_id)
        assert prompt.qr_png is None and prompt.expires_at is None
        assert login.password(owner, first.attempt_id, SecretStr("incorrect")).state == "verifying"
        await until(lambda: login.status(owner, first.attempt_id).state == "password")
        assert login.status(owner, first.attempt_id).error == "telegram_qr_password_invalid"
        cancelled = await login.cancel(owner, first.attempt_id)
        assert cancelled.state == "cancelled" and not cancelled.qr_png
        assert connections[0].closed and not committed

        next_attempt = login.start(owner)
        assert next_attempt.attempt_id != first.attempt_id
        await until(lambda: login.status(owner, next_attempt.attempt_id).state == "scanning")
        connections[1].scan()
        await until(lambda: login.status(owner, next_attempt.attempt_id).state == "password")
        login.password(owner, next_attempt.attempt_id, SecretStr("synthetic second password"))
        await asyncio.wait_for(activation.wait(), 2)
        assert connections[1].closed and committed == [(owner, SEALED_FIXTURE)]
        assert login.status(owner, next_attempt.attempt_id).state == "saved"
        assert (await login.cancel(owner, next_attempt.attempt_id)).state == "saved"
        await login.close()

    asyncio.run(exercise())


def test_cancel_and_expired_owner_lease_block_a_late_publication(monkeypatch):
    from second_brain.telegram import qr_login

    async def exercise():
        now = 100.0
        monkeypatch.setattr(qr_login, "monotonic", lambda: now)
        owner = QrOwner(workspace_id=uuid4(), session_digest="a" * 64)
        publishers = []
        connections = []
        writes = []
        activation = asyncio.Event()

        def connect(changed):
            connection = LoginFixture(changed)
            connections.append(connection)
            return connection

        async def commit(_, value, publish):
            publishers.append(publish)
            await asyncio.sleep(.2)
            publish(lambda: writes.append(value))

        login = QrLogin(connect, reader=lambda: "missing", commit=commit, activate=activation.set)
        first = login.start(owner)
        await until(lambda: login.status(owner, first.attempt_id).state == "scanning")
        connections[-1].scan()
        await until(lambda: len(publishers) == 1)
        assert (await login.cancel(owner, first.attempt_id)).state == "cancelled"
        with pytest.raises(QrError, match="telegram_qr_owner_expired"):
            publishers[0](lambda: writes.append(SEALED_FIXTURE))

        second = login.start(owner)
        await until(lambda: login.status(owner, second.attempt_id).state == "scanning")
        connections[-1].scan()
        await until(lambda: len(publishers) == 2)
        now += qr_login.OWNER_LEASE_SECONDS + 1
        await until(lambda: connections[-1].closed)
        assert login.status(owner, second.attempt_id).state == "failed"
        assert not writes and not activation.is_set()
        await login.close()

    asyncio.run(exercise())


def test_session_write_creates_complete_file_and_never_replaces_one(tmp_path, monkeypatch):
    target = tmp_path / "reader.sealed"
    key_path = tmp_path / "fixture.key"
    key_path.write_bytes(bytes(range(32)))
    session = SessionFile(target, key_path)
    with monkeypatch.context() as failed:
        def interrupted(_):
            raise OSError("synthetic interruption")

        failed.setattr(service.os, "fsync", interrupted)
        with pytest.raises(OSError, match="synthetic interruption"):
            session.write(SEALED_FIXTURE)
    assert not target.exists() and not list(tmp_path.glob("*.new"))
    session.write(SEALED_FIXTURE)
    original = target.read_bytes()
    with pytest.raises(FileExistsError):
        session.write("different fixture")
    assert target.read_bytes() == original and session.read() == SEALED_FIXTURE


class EmptyCatalog:
    async def page(self, _):
        return CatalogPage(items=[], next_cursor=None)


def test_readers_hot_attach_through_signed_owner_routes(database_url, tmp_path, monkeypatch):
    target = tmp_path / "reader.sealed"
    key_path = tmp_path / "fixture.key"
    key_path.write_bytes(bytes(range(32)))
    connections = []
    attached = []

    def connect(_, __, changed):
        connection = LoginFixture(changed)
        connections.append(connection)
        return connection

    async def attach(app, settings, factory, session, api, *, passive):
        assert connections[-1].closed
        attached.append(session)
        app.state.directory = object()
        app.state.catalog = EmptyCatalog()
        app.state.reader_state = "ready"
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "telegram_api", lambda: (1, "fixture"))
    monkeypatch.setattr(SessionFile, "from_env", lambda: SessionFile(target, key_path))
    monkeypatch.setattr(service, "TelegramLoginConnection", connect)
    monkeypatch.setattr(service, "run_connected", attach)
    bridge = Bridge(8760, "0" * 64)

    with client_for(database_url) as owner, client_for(database_url) as other, TestClient(
        service.build_reader(owner.app.state.settings, bridge), base_url=bridge.url,
    ) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        remote = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        owner.app.state.source_directory = other.app.state.source_directory = remote
        assert owner.post(QR_ROUTE).status_code == 401
        headers = bind(owner)
        assert owner.post(QR_ROUTE).status_code == 403
        assert reader.post("/auth/qr/start", json={"workspace_id": str(uuid4()), "session_digest": "a" * 64}).status_code == 401
        assert reader.post("/catalog", headers={KEY_HEADER: bridge.key}, json={}).json()["detail"] == {
            "code": "telegram_session_missing",
        }
        started = owner.post(QR_ROUTE, headers=headers)
        assert started.status_code == 200 and started.headers["Cache-Control"] == "no-store"
        path = f"{QR_ROUTE}/{started.json()['attempt_id']}"
        other_headers = {"X-CSRF-Token": other.post("/session", json={"passphrase": PASSPHRASE}).json()["csrf_token"]}
        assert other.get(path, headers=other_headers).status_code == 404

        async def scan():
            await until(lambda: bool(connections) and connections[0].calls > 0)
            connections[0].scan()
            await until(lambda: bool(attached))

        assert reader.portal is not None
        reader.portal.call(scan)
        finished = owner.get(path, headers=headers)
        assert finished.status_code == 200 and finished.headers["Cache-Control"] == "no-store"
        assert finished.json()["state"] == "saved" and finished.json()["reader"] == "ready"
        assert finished.json()["qr_png"] is None and SEALED_FIXTURE not in finished.text
        assert attached == [SEALED_FIXTURE] and SessionFile(target, key_path).read() == SEALED_FIXTURE
        assert owner.post("/sources/catalog", headers=headers, json={}).json() == {"items": [], "next_cursor": None}
        assert owner.post(QR_ROUTE, headers=headers).status_code == 409


def test_cancel_is_responsive_while_the_owner_transaction_holds_the_lock(database_url, tmp_path, monkeypatch):
    target = tmp_path / "reader.sealed"
    key_path = tmp_path / "fixture.key"
    key_path.write_bytes(bytes(range(32)))
    connections = []

    def connect(_, __, changed):
        connection = LoginFixture(changed)
        connections.append(connection)
        return connection

    monkeypatch.setattr(service, "telegram_api", lambda: (1, "fixture"))
    monkeypatch.setattr(SessionFile, "from_env", lambda: SessionFile(target, key_path))
    monkeypatch.setattr(service, "TelegramLoginConnection", connect)
    bridge = Bridge(8760, "0" * 64)
    with client_for(database_url) as owner, TestClient(
        service.build_reader(owner.app.state.settings, bridge), base_url=bridge.url,
    ) as reader:
        def send(request):
            return reader.request(request.method, request.url.path, headers=request.headers, content=request.content)

        owner.app.state.source_directory = RemoteDirectory(bridge, transport=httpx.MockTransport(send))
        headers = bind(owner)
        attempt = owner.post(QR_ROUTE, headers=headers).json()["attempt_id"]
        path = f"{QR_ROUTE}/{attempt}"

        async def scan():
            await until(lambda: bool(connections) and connections[0].calls > 0)
            connections[0].scan()
            await until(lambda: connections[0].confirmed)

        assert reader.portal is not None
        with owner.app.state.session_factory() as held:
            lock_owner_session(held, digest(owner.cookies.get(COOKIE)))
            reader.portal.call(scan)
            assert owner.delete(path, headers=headers).json()["state"] == "cancelled"
        assert not target.exists()


def test_dormant_reader_notices_a_session_published_by_the_cli(database_url, tmp_path, monkeypatch):
    target = tmp_path / "reader.sealed"
    key_path = tmp_path / "fixture.key"
    key_path.write_bytes(bytes(range(32)))
    attached = []

    async def attach(app, settings, factory, session, api, *, passive):
        attached.append(session)
        app.state.reader_state = "ready"
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "IDLE_SESSION_CHECK_SECONDS", .05)
    monkeypatch.setattr(service, "telegram_api", lambda: (1, "fixture"))
    monkeypatch.setattr(SessionFile, "from_env", lambda: SessionFile(target, key_path))
    monkeypatch.setattr(service, "run_connected", attach)
    bridge = Bridge(8760, "0" * 64)
    app = service.build_reader(Settings(database_url), bridge)
    with TestClient(app, base_url=bridge.url) as reader:
        assert reader.post("/catalog", headers={KEY_HEADER: bridge.key}, json={}).json()["detail"] == {
            "code": "telegram_session_missing",
        }
        SessionFile(target, key_path).write(SEALED_FIXTURE)

        async def attached_once():
            await until(lambda: app.state.reader_state == "ready")

        assert reader.portal is not None
        reader.portal.call(attached_once)
        assert attached == [SEALED_FIXTURE]
