"""Provision one encrypted Telegram session from a local owner's browser."""

import asyncio
import io
from base64 import b64encode, urlsafe_b64encode
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import ceil
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

import segno
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from telethon import errors, functions, types
from telethon.sessions import StringSession

from second_brain.telegram.qr_types import QrError, QrOwner, QrState, QrStatus, ReaderState
from second_brain.telegram.scoped_client import ScopedTelegramClient

ATTEMPT_SECONDS = 180
NETWORK_SECONDS = 15
OWNER_LEASE_SECONDS = 15
WORKING = frozenset(("starting", "scanning", "password", "verifying"))
Publish = Callable[[Callable[[], None]], None]
Commit = Callable[[QrOwner, str, Publish], Awaitable[None]]


class LoginConnection(Protocol):
    async def open(self) -> None: ...
    async def issue(self) -> object: ...
    async def password(self, secret: SecretStr) -> types.User | None: ...
    async def accept(self, result: types.auth.LoginTokenSuccess) -> types.User | None: ...
    async def confirm(self) -> types.User | None: ...
    async def close(self) -> None: ...
    def serialized(self) -> str: ...


class TelegramLoginConnection:
    def __init__(self, api_id: int, api_hash: str, changed: asyncio.Event) -> None:
        self.api_id, self.api_hash = api_id, api_hash
        self.session = StringSession()

        def observe(envelope: object) -> None:
            updates = getattr(envelope, "updates", ()) or (getattr(envelope, "update", None) or envelope,)
            if any(isinstance(update, types.UpdateLoginToken) for update in updates):
                changed.set()

        self.client = ScopedTelegramClient(self.session, api_id, api_hash, on_envelope=observe, one_shot=True)

    async def open(self) -> None:
        await self.client.connect()

    async def issue(self) -> object:
        result = await self.client(functions.auth.ExportLoginTokenRequest(self.api_id, self.api_hash, []))
        if isinstance(result, types.auth.LoginTokenMigrateTo):
            await self.client._switch_dc(result.dc_id)
            result = await self.client(functions.auth.ImportLoginTokenRequest(result.token))
        return result

    async def password(self, secret: SecretStr) -> types.User | None:
        return await self.client.sign_in(password=secret.get_secret_value())

    async def accept(self, result: types.auth.LoginTokenSuccess) -> types.User | None:
        if isinstance(result.authorization, types.auth.Authorization):
            return await self.client._on_login(result.authorization.user)
        return None

    async def confirm(self) -> types.User | None:
        return await self.client.get_me()

    async def close(self) -> None:
        await self.client.disconnect()

    def serialized(self) -> str:
        return self.session.save()


def qr_png(value: bytes) -> str:
    encoded = urlsafe_b64encode(value).decode("ascii").rstrip("=")
    stream = io.BytesIO()
    segno.make_qr(f"tg://login?token={encoded}").save(stream, kind="png", scale=6, border=4)
    return b64encode(stream.getvalue()).decode("ascii")


@dataclass
class Attempt:
    owner: QrOwner
    id: UUID = field(default_factory=uuid4)
    state: QrState = "starting"
    expiry: datetime | None = None
    image: str | None = field(default=None, repr=False)
    error: str | None = None
    lease_until: float = field(default_factory=lambda: monotonic() + OWNER_LEASE_SECONDS)
    pending_password: asyncio.Queue[SecretStr] = field(default_factory=lambda: asyncio.Queue(maxsize=1), repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    def transition(self, state: QrState, *, error: str | None = None) -> None:
        self.state, self.error = state, error
        self.expiry, self.image = None, None


class QrLogin:
    def __init__(
        self, connection: Callable[[asyncio.Event], LoginConnection], *, reader: Callable[[], ReaderState],
        commit: Commit, activate: Callable[[], None], require_restart: Callable[[], None] = lambda: None,
    ) -> None:
        self.connection = connection
        self.reader = reader
        self.commit = commit
        self.activate = activate
        self.require_restart = require_restart
        self.attempt: Attempt | None = None
        self.retry_at: float = 0

    def start(self, owner: QrOwner) -> QrStatus:
        active = self.attempt
        if active is not None and active.task is not None and not active.task.done():
            if active.owner != owner:
                raise QrError(409, "telegram_qr_in_progress")
            self.heartbeat(active)
            return self.view(active)
        if self.reader() != "missing" or active is not None and active.state == "saved":
            raise QrError(409, "telegram_qr_session_exists")
        if (remaining := self.cooldown()) is not None:
            raise QrError(429, "telegram_qr_rate_limited", retry_after=remaining)
        attempt = Attempt(owner)
        self.attempt = attempt
        attempt.task = asyncio.create_task(self.run(attempt))
        return self.view(attempt)

    def scoped(self, owner: QrOwner, attempt_id: UUID) -> Attempt:
        attempt = self.attempt
        if attempt is None or attempt.owner != owner or attempt.id != attempt_id:
            raise QrError(404, "telegram_qr_attempt_unavailable")
        return attempt

    def status(self, owner: QrOwner, attempt_id: UUID) -> QrStatus:
        attempt = self.scoped(owner, attempt_id)
        self.heartbeat(attempt)
        return self.view(attempt)

    @staticmethod
    def heartbeat(attempt: Attempt) -> None:
        if attempt.state in WORKING:
            if attempt.lease_until <= monotonic():
                attempt.transition("expired")
                if attempt.task is not None:
                    attempt.task.cancel()
            else:
                attempt.lease_until = monotonic() + OWNER_LEASE_SECONDS

    def password(self, owner: QrOwner, attempt_id: UUID, password: SecretStr) -> QrStatus:
        attempt = self.scoped(owner, attempt_id)
        self.heartbeat(attempt)
        if attempt.state != "password":
            raise QrError(409, "telegram_qr_password_unavailable")
        attempt.transition("verifying")
        attempt.pending_password.put_nowait(password)
        return self.view(attempt)

    async def cancel(self, owner: QrOwner, attempt_id: UUID) -> QrStatus:
        attempt = self.scoped(owner, attempt_id)
        if attempt.state in WORKING:
            await self.stop(attempt)
        return self.view(attempt)

    async def close(self) -> None:
        if self.attempt is not None:
            await self.stop(self.attempt)

    @staticmethod
    async def stop(attempt: Attempt) -> None:
        if attempt.task is not None and not attempt.task.done():
            if attempt.state in WORKING:
                attempt.transition("cancelled")
                attempt.task.cancel()
            with suppress(asyncio.CancelledError):
                await attempt.task

    def cooldown(self) -> int | None:
        remaining = self.retry_at - monotonic()
        return max(1, ceil(remaining)) if remaining > 0 else None

    def view(self, attempt: Attempt) -> QrStatus:
        show = attempt.state == "scanning" and attempt.expiry is not None and attempt.expiry > datetime.now(UTC)
        state = "starting" if attempt.state == "scanning" and not show else attempt.state
        return QrStatus(
            attempt_id=attempt.id, state=state, reader=self.reader(),
            expires_at=attempt.expiry if show else None, qr_png=attempt.image if show else None,
            error=attempt.error, retry_after=self.cooldown(),
        )

    def can_attach_external(self) -> bool:
        attempt = self.attempt
        return attempt is None or bool(attempt.task and attempt.task.done() and attempt.state != "saved")

    async def run(self, attempt: Attempt) -> None:
        changed = asyncio.Event()
        connection: LoginConnection | None = None
        window = asyncio.timeout(ATTEMPT_SECONDS)
        try:
            async with window:
                connection = self.connection(changed)
                await asyncio.wait_for(connection.open(), NETWORK_SECONDS)
                user = await self.await_authorization(attempt, connection, changed)
                confirmed = await asyncio.wait_for(connection.confirm(), NETWORK_SECONDS) if user is not None else None
                if user is None or confirmed is None or confirmed.id != user.id or confirmed.bot:
                    raise QrError(409, "telegram_qr_user_required")
                def publish(write: Callable[[], None]) -> None:
                    if attempt.state != "verifying" or attempt.lease_until <= monotonic():
                        raise QrError(409, "telegram_qr_owner_expired")
                    write()
                    attempt.transition("saved")

                await self.commit(attempt.owner, connection.serialized(), publish)
        except asyncio.CancelledError:
            if attempt.state not in ("saved", "expired"):
                attempt.transition("cancelled")
            raise
        except TimeoutError:
            if attempt.state != "saved":
                attempt.transition("expired" if window.expired() else "failed", error=None if window.expired() else "telegram_qr_connection")
        except errors.FloodWaitError as failure:
            self.retry_at = monotonic() + max(1, failure.seconds)
            attempt.transition("failed", error="telegram_qr_rate_limited")
        except QrError as failure:
            attempt.transition("failed", error=failure.code)
        except FileExistsError:
            attempt.transition("failed", error="telegram_qr_session_exists")
        except (OSError, SQLAlchemyError, ValueError, RuntimeError, errors.RPCError, errors.InvalidBufferError):
            if attempt.state != "saved":
                attempt.transition("failed", error="telegram_qr_connection")
        finally:
            with suppress(asyncio.QueueEmpty):
                attempt.pending_password.get_nowait()
            if connection is not None:
                try:
                    await asyncio.wait_for(connection.close(), NETWORK_SECONDS)
                except (TimeoutError, OSError, RuntimeError, errors.RPCError):
                    if attempt.state == "saved":
                        attempt.error = "telegram_qr_restart_required"
                        self.require_restart()
                else:
                    if attempt.state == "saved" or attempt.error == "telegram_qr_session_exists":
                        self.activate()

    async def await_authorization(
        self, attempt: Attempt, connection: LoginConnection, changed: asyncio.Event,
    ) -> types.User | None:
        while True:
            changed.clear()
            try:
                result = await asyncio.wait_for(connection.issue(), NETWORK_SECONDS)
            except errors.SessionPasswordNeededError:
                attempt.transition("password")
                while True:
                    entered = await attempt.pending_password.get()
                    try:
                        return await asyncio.wait_for(connection.password(entered), NETWORK_SECONDS)
                    except errors.PasswordHashInvalidError:
                        attempt.transition("password", error="telegram_qr_password_invalid")
                    finally:
                        del entered
            if isinstance(result, types.auth.LoginTokenSuccess):
                attempt.transition("verifying")
                return await asyncio.wait_for(connection.accept(result), NETWORK_SECONDS)
            if not isinstance(result, types.auth.LoginToken) or not result.expires or not 1 <= len(result.token) <= 512:
                raise QrError(503, "telegram_qr_connection")
            remaining = (result.expires - datetime.now(UTC)).total_seconds()
            if remaining > 0:
                attempt.transition("scanning")
                attempt.image, attempt.expiry = qr_png(result.token), result.expires
                try:
                    await asyncio.wait_for(changed.wait(), remaining)
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(.2)
            attempt.transition("starting")
