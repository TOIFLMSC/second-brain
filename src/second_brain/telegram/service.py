"""Run MTProto in a local process separate from the owner API."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from hmac import compare_digest
from typing import Annotated
from uuid import UUID

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware
from telethon import errors, types
from telethon.sessions import StringSession

from second_brain.analysis.ocr import TesseractEngine
from second_brain.auth import active_owner_session, lock_owner_session
from second_brain.backup import BackupError, read_key
from second_brain.policy import AccessMode
from second_brain.revocation_journal import JournalUnavailable
from second_brain.settings import Settings
from second_brain.sources import reconcile_binding
from second_brain.telegram.album import AlbumProbe
from second_brain.telegram.bridge import KEY_HEADER, SOURCE, Bridge
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogPage,
    CatalogRequest,
    CatalogVerification,
    PrivateHistory,
    PrivateHistoryAccess,
    PrivateHistoryRequest,
    TelegramCatalog,
    TopicsPage,
    TopicsRequest,
    VerifiedCatalog,
)
from second_brain.telegram.directory import (
    MAX_TOPIC_ID,
    DirectoryError,
    ResolvedSource,
    SourceDirectory,
)
from second_brain.telegram.mtproto_directory import TRANSPORT_COOLDOWN_SECONDS, MtprotoDirectory
from second_brain.telegram.mtproto_media import MediaUnavailable, MtprotoMedia
from second_brain.telegram.normalize import Peer, SourceRule, Update, public_handle
from second_brain.telegram.passive import PassiveReader
from second_brain.telegram.pdf_reader import TelegramPdfReader
from second_brain.telegram.photo_reader import TelegramPhotoReader
from second_brain.telegram.qr_login import Publish, QrLogin, TelegramLoginConnection
from second_brain.telegram.qr_types import (
    QrAttemptRequest,
    QrError,
    QrOwner,
    QrPasswordRequest,
    QrStatus,
)
from second_brain.telegram.reader import ReadBatch
from second_brain.telegram.research_media import AttachmentRequest, serve
from second_brain.telegram.scoped_client import ScopedTelegramClient
from second_brain.telegram.session_file import SessionFile, telegram_api
from second_brain.telegram.topic_assets import read_assets
from second_brain.telegram.topic_photos import PhotoRequest, read_photos
from second_brain.telegram.topic_watch import configured_watch, watch_topic
from second_brain.telegram_catalog import private_history_context, visible_history

logger = logging.getLogger(__name__)
RECONNECT_SECONDS = 10
IDLE_SESSION_CHECK_SECONDS = 2


async def connect_user(client: ScopedTelegramClient) -> types.User:
    await asyncio.wait_for(client.connect(), timeout=20)
    user = await asyncio.wait_for(client.get_me(), timeout=12)
    if user is None or user.bot:
        raise RuntimeError("The Telegram reader requires an authorized user session")
    return user


async def keep_connected(
    app: FastAPI, client: ScopedTelegramClient, adapter: SourceDirectory, user_id: int,
    background: PassiveReader | None,
) -> None:
    while True:
        delay = RECONNECT_SECONDS
        try:
            await client.disconnected
        except errors.InvalidBufferError:
            delay = TRANSPORT_COOLDOWN_SECONDS
        except (OSError, errors.RPCError, errors.AuthKeyNotFound):
            pass
        app.state.directory = None
        app.state.reader_state = "connecting"
        while True:
            await asyncio.sleep(delay)
            try:
                await client.disconnect()
                user = await connect_user(client)
            except (OSError, RuntimeError, errors.RPCError, errors.AuthKeyNotFound, errors.InvalidBufferError) as exc:
                logger.warning("Telegram reader reconnect failed (%s)", type(exc).__name__)
                if isinstance(exc, errors.InvalidBufferError):
                    delay = TRANSPORT_COOLDOWN_SECONDS
                continue
            if user.id != user_id:
                logger.error("Telegram reader stopped because the session account changed")
                app.state.reader_state = "invalid"
                await client.disconnect()
                return
            app.state.directory = adapter
            app.state.reader_state = "ready"
            if background is not None:
                background.recover()
            break


class LoopDirectory:
    def __init__(self, client: MtprotoDirectory, loop: asyncio.AbstractEventLoop) -> None:
        self.client = client
        self.loop = loop

    def resolve(self, username: str, *, topic_id: int | None = None) -> ResolvedSource:
        resolved = self.client.resolve(username) if topic_id is None else self.client.resolve(username, topic_id=topic_id)
        return asyncio.run_coroutine_threadsafe(resolved, self.loop).result()

    def reconcile(
        self, rule: SourceRule, peer: Peer, generation: int, after: int | None, *,
        mode: AccessMode = AccessMode.REFERENCE,
    ) -> ReadBatch:
        return asyncio.run_coroutine_threadsafe(
            self.client.reconcile(rule, peer, generation, after, mode=mode), self.loop,
        ).result()

    def confirm_album(
        self, rule: SourceRule, peer: Peer, probe: AlbumProbe, *, mode: AccessMode,
    ) -> tuple[Update, ...] | None:
        return asyncio.run_coroutine_threadsafe(
            self.client.confirm_album(rule, peer, probe, mode=mode), self.loop,
        ).result()


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=32)
    topic_id: Annotated[int, Field(ge=1, le=MAX_TOPIC_ID, strict=True)] | None = None

    @field_validator("username")
    @classmethod
    def canonical_username(cls, value: str) -> str:
        if public_handle(value) != value:
            raise ValueError("A canonical public username is required")
        return value


class ReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace_id: UUID
    source_id: UUID
    generation: int = Field(ge=1, le=2**31 - 1, strict=True)


async def store_session(
    factory: sessionmaker[Session], target: SessionFile, owner: QrOwner, session: str, publish: Publish,
) -> None:
    loop = asyncio.get_running_loop()

    async def publish_if_current(write: Callable[[], None]) -> None:
        publish(write)

    def publish_from_worker(write: Callable[[], None]) -> None:
        future = asyncio.run_coroutine_threadsafe(publish_if_current(write), loop)
        try:
            future.result(timeout=3)
        except TimeoutError:
            future.cancel()
            raise

    def prepare() -> None:
        with factory() as db:
            db.execute(text("SET LOCAL lock_timeout = '2s'")).close()
            db.execute(text("SET LOCAL statement_timeout = '4s'")).close()
            lock_owner_session(db, owner.session_digest)
            try:
                authenticated = active_owner_session(db, owner.session_digest)
            except HTTPException:
                raise QrError(401, "telegram_qr_owner_expired") from None
            if authenticated.workspace_id != owner.workspace_id:
                raise QrError(401, "telegram_qr_owner_expired")
            target.write(session, publish=publish_from_worker)

    await asyncio.to_thread(prepare)


async def run_connected(
    app: FastAPI, settings: Settings, factory: sessionmaker[Session], session: str,
    api: tuple[int, str], *, passive: bool,
) -> None:
    source_id = configured_watch()
    background = PassiveReader(factory, settings) if passive and source_id is None else None
    client = ScopedTelegramClient(
        StringSession(session), *api, on_envelope=background.accept if background is not None else None,
        on_reconnect=background.recover if background is not None else None,
    )
    try:
        user = await connect_user(client)

        async def rpc(request: object) -> object:
            return await asyncio.wait_for(client(request), timeout=8)

        mtproto = MtprotoDirectory(rpc, user.id)
        adapter = LoopDirectory(mtproto, asyncio.get_running_loop())
        app.state.directory = adapter
        catalog = TelegramCatalog(mtproto)
        app.state.catalog = catalog
        app.state.reader_state = "ready"
        background_task = asyncio.create_task(background.run(adapter)) if background is not None else None
        media = MtprotoMedia(mtproto, client)
        app.state.topic_media = media
        media_tasks = []
        if source_id is not None:
            media_tasks.append(asyncio.create_task(watch_topic(factory, settings, catalog, source_id, user.id)))
        if source_id is None and settings.telegram_photo_sources and settings.ocr_executable is not None:
            photos = TelegramPhotoReader(factory, settings, media, TesseractEngine(settings.ocr_executable))
            media_tasks.append(asyncio.create_task(photos.run(lambda: app.state.directory is adapter)))
        if source_id is None and settings.telegram_pdf_sources:
            pdfs = TelegramPdfReader(factory, settings, media)
            media_tasks.append(asyncio.create_task(pdfs.run(lambda: app.state.directory is adapter)))
        monitor = asyncio.create_task(keep_connected(app, client, adapter, user.id, background))
        try:
            await monitor
        finally:
            app.state.directory, app.state.catalog = None, None
            app.state.topic_media = None
            if background is not None:
                background.stop()
            monitor.cancel()
            for task in media_tasks:
                task.cancel()
            for task in [monitor, *media_tasks]:
                with suppress(asyncio.CancelledError):
                    await task
            if background_task is not None:
                await background_task
    finally:
        await client.disconnect()


async def supervise_reader(
    app: FastAPI, settings: Settings, factory: sessionmaker[Session], target: SessionFile,
    api: tuple[int, str], activated: asyncio.Event, *, passive: bool,
) -> None:
    while True:
        try:
            session = target.read()
        except FileNotFoundError:
            if target.path.exists():
                app.state.reader_state = "invalid"
                return
            app.state.reader_state = "missing"
            login: QrLogin = app.state.qr
            while not activated.is_set():
                try:
                    await asyncio.wait_for(activated.wait(), IDLE_SESSION_CHECK_SECONDS)
                except TimeoutError:
                    if login.can_attach_external() and target.path.is_file():
                        break
            activated.clear()
            continue
        except (ValueError, OSError, BackupError):
            app.state.reader_state = "invalid"
            return
        app.state.reader_state = "connecting"
        try:
            await run_connected(app, settings, factory, session, api, passive=passive)
        except (ValueError, RuntimeError, errors.AuthKeyUnregisteredError, errors.AuthKeyDuplicatedError,
                errors.AuthKeyNotFound, errors.SessionRevokedError):
            app.state.reader_state = "invalid"
            return
        except (OSError, errors.RPCError, errors.InvalidBufferError):
            app.state.reader_state = "unavailable"
            await asyncio.sleep(RECONNECT_SECONDS)
        else:
            return


def build_reader(
    settings: Settings, bridge: Bridge, directory: SourceDirectory | None = None, *, passive: bool = False,
    catalog: TelegramCatalog | None = None, qr: QrLogin | None = None,
) -> FastAPI:
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            if directory is not None:
                try:
                    yield
                finally:
                    if qr is not None:
                        await qr.close()
                return
            try:
                api = telegram_api()
                target = SessionFile.from_env()
                read_key(target.key_path)
            except (ValueError, OSError, BackupError):
                app.state.reader_state = "unavailable"
                logger.warning("Telegram reader configuration is unavailable")
                yield
                return
            activated = asyncio.Event()

            def activate() -> None:
                app.state.reader_state = "connecting"
                activated.set()

            def require_restart() -> None:
                app.state.reader_state = "unavailable"

            login = QrLogin(
                lambda changed: TelegramLoginConnection(*api, changed),
                reader=lambda: app.state.reader_state,
                commit=lambda owner, session, publish: store_session(factory, target, owner, session, publish),
                activate=activate,
                require_restart=require_restart,
            )
            app.state.qr = login
            supervisor = asyncio.create_task(supervise_reader(app, settings, factory, target, api, activated, passive=passive))
            try:
                yield
            finally:
                supervisor.cancel()
                await login.close()
                with suppress(asyncio.CancelledError):
                    await supervisor
        finally:
            engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.directory = directory
    app.state.catalog = catalog
    app.state.qr = qr
    app.state.reader_state = "ready" if directory is not None else "connecting"
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    def authenticate(key: Annotated[str, Header(alias=KEY_HEADER)] = "") -> None:
        if not compare_digest(key.encode(), bridge.key.encode()):
            raise HTTPException(401, "Telegram reader authentication failed")

    def active_directory() -> SourceDirectory:
        adapter: SourceDirectory | None = app.state.directory
        if adapter is None:
            raise DirectoryError("unavailable")
        return adapter

    def active_catalog() -> TelegramCatalog:
        adapter: TelegramCatalog | None = app.state.catalog
        if app.state.directory is None or adapter is None:
            if directory is not None:
                raise CatalogError(503, "telegram_session_unavailable")
            raise CatalogError(503, {
                "missing": "telegram_session_missing", "connecting": "telegram_reader_connecting",
                "invalid": "telegram_session_invalid",
            }.get(app.state.reader_state, "telegram_reader_unavailable"))
        return adapter

    def active_qr() -> QrLogin:
        login: QrLogin | None = app.state.qr
        if login is None:
            raise QrError(503, "telegram_reader_unavailable")
        return login

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @app.exception_handler(DirectoryError)
    async def directory_error(_: Request, exc: DirectoryError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"reason": exc.reason})

    @app.exception_handler(CatalogError)
    async def catalog_error(_: Request, exc: CatalogError) -> JSONResponse:
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail()}, headers=headers)

    @app.exception_handler(QrError)
    async def qr_error(_: Request, exc: QrError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail()}, headers=exc.headers())

    @app.exception_handler(JournalUnavailable)
    async def revocation_unavailable(_: Request, __: JournalUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Revocation journal unavailable"})

    @app.post("/resolve", dependencies=[Depends(authenticate)])
    def resolve(body: ResolveRequest) -> JSONResponse:
        adapter = active_directory()
        found = (
            adapter.resolve(body.username) if body.topic_id is None
            else adapter.resolve(body.username, topic_id=body.topic_id)
        )
        return JSONResponse(SOURCE.dump_python(found, mode="json"))

    @app.post("/catalog", dependencies=[Depends(authenticate)])
    async def catalog_page(body: CatalogRequest, response: Response) -> CatalogPage:
        response.headers["Cache-Control"] = "no-store"
        return await active_catalog().page(body)

    @app.post("/catalog/topics", dependencies=[Depends(authenticate)])
    async def topics_page(body: TopicsRequest, response: Response) -> TopicsPage:
        response.headers["Cache-Control"] = "no-store"
        return await active_catalog().topics(body)

    @app.post("/catalog/verify", dependencies=[Depends(authenticate)])
    async def verify_catalog(body: CatalogVerification, response: Response) -> VerifiedCatalog:
        response.headers["Cache-Control"] = "no-store"
        return await active_catalog().verify(body)

    @app.post("/catalog/research-media", dependencies=[Depends(authenticate)])
    async def research_media(body: AttachmentRequest) -> Response:
        media = getattr(app.state, "topic_media", None)
        if media is None:
            raise HTTPException(503, "Reader unavailable")
        return await serve(factory, settings, body, active_catalog(), media)

    @app.post("/catalog/topic-assets", dependencies=[Depends(authenticate)])
    async def topic_assets(body: PhotoRequest, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        media = getattr(app.state, "topic_media", None)
        if media is None:
            raise HTTPException(503, "Reader unavailable")
        return await read_assets(factory, settings, body, active_catalog(), media)

    @app.post("/catalog/topic-photos", dependencies=[Depends(authenticate)])
    async def topic_photos(body: PhotoRequest, response: Response) -> dict[int, str]:
        response.headers["Cache-Control"] = "no-store"
        media = getattr(app.state, "topic_media", None)
        if media is None:
            raise HTTPException(503, "Reader unavailable")
        try:
            return await read_photos(factory, settings, body, active_catalog(), media)
        except MediaUnavailable:
            raise HTTPException(503, "Media unavailable") from None

    @app.post("/catalog/private-history", dependencies=[Depends(authenticate)])
    async def private_history(body: PrivateHistoryAccess, response: Response) -> PrivateHistory:
        response.headers["Cache-Control"] = "no-store"

        def verify() -> PrivateHistoryRequest:
            with factory() as db:
                scope, _, _ = private_history_context(db, settings, body)
                return scope

        selected = await asyncio.to_thread(verify)
        history = await active_catalog().private_history(selected)

        def finish() -> PrivateHistory:
            with factory() as db:
                _, journal, snapshot = private_history_context(db, settings, body, previous=selected)
                with journal.guard_epoch(snapshot.epoch):
                    return visible_history(history, selected, snapshot)

        return await asyncio.to_thread(finish)

    @app.post("/auth/qr/start", dependencies=[Depends(authenticate)])
    async def qr_start(body: QrOwner, response: Response) -> QrStatus:
        response.headers["Cache-Control"] = "no-store"
        return active_qr().start(body)

    @app.post("/auth/qr/status", dependencies=[Depends(authenticate)])
    async def qr_status(body: QrAttemptRequest, response: Response) -> QrStatus:
        response.headers["Cache-Control"] = "no-store"
        return active_qr().status(QrOwner(workspace_id=body.workspace_id, session_digest=body.session_digest), body.attempt_id)

    @app.post("/auth/qr/password", dependencies=[Depends(authenticate)])
    async def qr_password(body: QrPasswordRequest, response: Response) -> QrStatus:
        response.headers["Cache-Control"] = "no-store"
        owner = QrOwner(workspace_id=body.workspace_id, session_digest=body.session_digest)
        return active_qr().password(owner, body.attempt_id, body.password)

    @app.post("/auth/qr/cancel", dependencies=[Depends(authenticate)])
    async def qr_cancel(body: QrAttemptRequest, response: Response) -> QrStatus:
        response.headers["Cache-Control"] = "no-store"
        owner = QrOwner(workspace_id=body.workspace_id, session_digest=body.session_digest)
        return await active_qr().cancel(owner, body.attempt_id)

    @app.post("/reconcile", dependencies=[Depends(authenticate)])
    def reconcile(body: ReconcileRequest) -> JSONResponse:
        with factory() as db:
            result = reconcile_binding(db, settings, body.workspace_id, body.source_id, body.generation, active_directory())
        return JSONResponse(result.model_dump(mode="json"))

    return app


def main() -> None:
    bridge = Bridge.from_env()
    if bridge is None:
        raise RuntimeError("Telegram bridge configuration is required")
    uvicorn.run(
        build_reader(Settings.from_env(), bridge, passive=os.environ.get("SECOND_BRAIN_TELEGRAM_PASSIVE") == "1"),
        host="127.0.0.1", port=bridge.port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
