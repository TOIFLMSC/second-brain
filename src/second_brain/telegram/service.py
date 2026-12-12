"""Run MTProto in a local process separate from the owner API."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hmac import compare_digest
from typing import Annotated
from uuid import UUID

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware
from telethon import TelegramClient
from telethon.sessions import StringSession

from second_brain.policy import AccessMode
from second_brain.revocation_journal import JournalUnavailable
from second_brain.settings import Settings
from second_brain.sources import reconcile_binding
from second_brain.telegram.bridge import KEY_HEADER, SOURCE, Bridge
from second_brain.telegram.directory import DirectoryError, ResolvedSource, SourceDirectory
from second_brain.telegram.mtproto_directory import MtprotoDirectory
from second_brain.telegram.normalize import Peer, SourceRule, public_handle
from second_brain.telegram.reader import ReadBatch
from second_brain.telegram.session_file import SessionFile, telegram_api


class LoopDirectory:
    def __init__(self, client: MtprotoDirectory, loop: asyncio.AbstractEventLoop) -> None:
        self.client = client
        self.loop = loop

    def resolve(self, username: str) -> ResolvedSource:
        return asyncio.run_coroutine_threadsafe(self.client.resolve(username), self.loop).result()

    def reconcile(
        self, rule: SourceRule, peer: Peer, generation: int, after: int | None, *,
        mode: AccessMode = AccessMode.REFERENCE,
    ) -> ReadBatch:
        return asyncio.run_coroutine_threadsafe(
            self.client.reconcile(rule, peer, generation, after, mode=mode), self.loop,
        ).result()


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(max_length=32)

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


def build_reader(
    settings: Settings, bridge: Bridge, directory: SourceDirectory | None = None,
) -> FastAPI:
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            if directory is not None:
                yield
                return
            api_id, api_hash = telegram_api()
            client = TelegramClient(
                StringSession(SessionFile.from_env().read()), api_id, api_hash,
                flood_sleep_threshold=0, request_retries=0, connection_retries=1, raise_last_call_error=True,
                auto_reconnect=True, receive_updates=False,
            )
            try:
                await asyncio.wait_for(client.connect(), timeout=20)
                user = await asyncio.wait_for(client.get_me(), timeout=12)
                if user is None or user.bot:
                    raise RuntimeError("The Telegram reader requires an authorized user session")

                async def rpc(request: object) -> object:
                    return await asyncio.wait_for(client(request), timeout=8)

                app.state.directory = LoopDirectory(MtprotoDirectory(rpc, user.id), asyncio.get_running_loop())
                yield
            finally:
                await client.disconnect()
        finally:
            engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.directory = directory
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])

    def authenticate(key: Annotated[str, Header(alias=KEY_HEADER)] = "") -> None:
        if not compare_digest(key.encode(), bridge.key.encode()):
            raise HTTPException(401, "Telegram reader authentication failed")

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @app.exception_handler(DirectoryError)
    async def directory_error(_: Request, exc: DirectoryError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"reason": exc.reason})

    @app.exception_handler(JournalUnavailable)
    async def revocation_unavailable(_: Request, __: JournalUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Revocation journal unavailable"})

    @app.post("/resolve", dependencies=[Depends(authenticate)])
    def resolve(body: ResolveRequest) -> JSONResponse:
        adapter: SourceDirectory = app.state.directory
        return JSONResponse(SOURCE.dump_python(adapter.resolve(body.username), mode="json"))

    @app.post("/reconcile", dependencies=[Depends(authenticate)])
    def reconcile(body: ReconcileRequest) -> JSONResponse:
        adapter: SourceDirectory = app.state.directory
        with factory() as db:
            result = reconcile_binding(db, settings, body.workspace_id, body.source_id, body.generation, adapter)
        return JSONResponse(result.model_dump(mode="json"))

    return app


def main() -> None:
    bridge = Bridge.from_env()
    if bridge is None:
        raise RuntimeError("Telegram bridge configuration is required")
    uvicorn.run(
        build_reader(Settings.from_env(), bridge), host="127.0.0.1", port=bridge.port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
