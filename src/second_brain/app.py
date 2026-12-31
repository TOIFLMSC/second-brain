import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from threading import Lock

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware

from second_brain import (
    auth,
    brief,
    brief_comparison,
    brief_feedback,
    brief_grouping,
    brief_omissions,
    brief_pilot_scope,
    brief_schedule,
    captures,
    decisions,
    dot_api,
    handoffs,
    ideas,
    inbox,
    ocr_capture,
    projects,
    research_api,
    revoke,
    rss_sources,
    sources,
    telegram_batches,
    telegram_catalog,
    telegram_login,
    topic_watch_api,
)
from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.ocr import OCREngine, TesseractEngine
from second_brain.codex_projects import CodexDiscovery, watch_projects
from second_brain.db import Db, Owner
from second_brain.revocation_journal import JournalUnavailable
from second_brain.rss_fetch import RssFetcher
from second_brain.settings import Settings
from second_brain.telegram import bot, delivery
from second_brain.telegram.batch_web import WebBatchRunner
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bridge import Bridge, RemoteDirectory
from second_brain.telegram.directory import RegisteredDirectory, SourceDirectory


def create_app(
    settings: Settings, *, source_directory: SourceDirectory | RegisteredDirectory | None = None,
    ocr_engine: OCREngine | None = None, rss_fetcher: RssFetcher | None = None, batch_runner: WebBatchRunner | None = None,
) -> FastAPI:
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        stop_discovery = asyncio.Event()
        discovery = (
            asyncio.create_task(watch_projects(settings.codex_discovery, session_factory, stop_discovery,
                                               activate_new=True))
            if settings.codex_discovery is not None else None
        )
        try:
            yield
        finally:
            stop_discovery.set()
            try:
                if discovery is not None:
                    await discovery
            finally:
                engine.dispose()

    app = FastAPI(
        title="Second Brain", lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.state.settings = settings
    app.state.batch_runner = batch_runner if batch_runner is not None else WebBatchRunner.from_settings(settings)
    app.state.source_directory = source_directory
    app.state.ocr_engine = (
        TesseractEngine(settings.ocr_executable) if ocr_engine is None and settings.ocr_executable is not None
        else ocr_engine
    )
    app.state.ocr_lock = Lock()
    app.state.document_fetcher = DocumentFetcher.from_env()
    app.state.rss_fetcher = rss_fetcher if rss_fetcher is not None else RssFetcher()
    app.state.document_recheck_lock = Lock()
    app.state.session_factory = session_factory
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])
    app.include_router(auth.router)
    app.include_router(bot.router)
    app.include_router(delivery.router)
    app.include_router(projects.router)
    app.include_router(captures.router)
    app.include_router(ocr_capture.router)
    app.include_router(revoke.router)
    app.include_router(ideas.router)
    app.include_router(decisions.router)
    app.include_router(handoffs.router)
    app.include_router(inbox.router)
    app.include_router(brief.router)
    app.include_router(brief_pilot_scope.router)
    app.include_router(brief_comparison.router)
    app.include_router(brief_feedback.router)
    app.include_router(brief_grouping.router)
    app.include_router(brief_omissions.router)
    app.include_router(brief_schedule.router)
    app.include_router(telegram_batches.router)
    app.include_router(telegram_catalog.router)
    app.include_router(telegram_login.router)
    app.include_router(topic_watch_api.router)
    app.include_router(research_api.router)
    app.include_router(dot_api.router)
    app.include_router(sources.router)
    app.include_router(rss_sources.router)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, __: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @app.exception_handler(JournalUnavailable)
    async def revocation_unavailable(_: Request, __: JournalUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": "Revocation journal unavailable"})

    @app.get("/healthz")
    def health(db: Db) -> JSONResponse:
        try:
            db.execute(select(Owner.id).limit(1))
        except SQLAlchemyError:
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(content={"status": "ok"})

    return app


def create_default_app() -> FastAPI:
    bridge = Bridge.from_env()
    try:
        discovery = CodexDiscovery.from_env()
    except (OSError, ValueError, TypeError) as error:
        logging.getLogger(__name__).warning("Codex project discovery is disabled (%s)", type(error).__name__)
        discovery = None
    settings = replace(Settings.from_env(), personal_bot=BotConfig.from_env(), codex_discovery=discovery)
    return create_app(settings, source_directory=RemoteDirectory(bridge) if bridge else None)
