"""Start the Web acceptance API against an isolated synthetic PostgreSQL schema."""

import asyncio
import json
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from uuid import UUID, uuid4

import httpx
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from telegram_batch_fixture import BrowserBatchAnalysis, seed_batches

from second_brain import captures, decisions, ideas, inbox, projects, revoke
from second_brain.analysis.ocr import ImageBox, OCRLine, PreparedImage, Recognition
from second_brain.app import create_app
from second_brain.auth import MutationIdentity
from second_brain.capture_models import Grant, Source
from second_brain.comparison_models import PilotComparison
from second_brain.db import Owner, ProjectSnapshot, grant_runtime_privileges
from second_brain.decision_models import ProposalContent
from second_brain.revocation_journal import Journal, JournalConfig
from second_brain.rss_fetch import RssFetcher
from second_brain.settings import Settings, local_database_url
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_poll import PersonalBotPoller, TelegramBotAPI, send_proposal_card
from second_brain.telegram.catalog import (
    CatalogError,
    CatalogItem,
    CatalogPage,
    PrivateHistory,
    PrivateHistoryMessage,
    PrivateHistoryPage,
    TopicItem,
    TopicsPage,
    VerifiedCatalog,
)
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.delivery import dispatch_next, record_poll_success
from second_brain.telegram.directory import Choice, DirectoryError, ResolvedSource
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.normalize import ActorKind, MessageKey, Peer, PeerKind, Role, Update
from second_brain.telegram.personal_photo_transport import PhotoSize, download_photo
from second_brain.telegram.qr_login import qr_png
from second_brain.telegram.qr_types import QrError, QrStatus
from second_brain.telegram.reader import ReadBatch
from second_brain.telegram.topic_watch import commit_page, watch_target
from second_brain.telegram.topic_watch_models import ResearchTurn, TopicFinding

SOURCE = UUID("81a8b326-2d60-477d-9998-1c9a8d7fbe01")
GRANT = UUID("38c4e493-d1be-42a4-9cb6-7a54187fe002")
PASSPHRASE = "synthetic browser fixture phrase"
PERSONAL_BOT = BotConfig(3201, "fixture_personal_brain_bot", 3202)
PERSONAL_MESSAGES = count(1000)


def fixture_image() -> bytes:
    with BytesIO() as data, Image.new("RGB", (240, 160), "white") as image:
        image.save(data, format="PNG")
        return data.getvalue()


def fixture_recognition(image: PreparedImage) -> Recognition:
    assert (image.width, image.height) == (240, 160)
    box = ImageBox(left=10, top=20, width=200, height=28)
    return Recognition("browser-ocr-fixture", (
        OCRLine(text="Импорт календаря", state="recognized", confidence=95, box=box),
        OCRLine(text="Расхождение на 1 час после переноса", state="needs_review", confidence=55, box=box),
    ))


class FixtureClock(datetime):
    offset = timedelta()

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + cls.offset


class BrowserRssStream(httpx.AsyncByteStream):
    def __init__(self, content: str) -> None:
        self.content = content.encode()

    async def __aiter__(self):
        yield self.content


class BrowserRss:
    state = "normal"

    async def resolve(self, host: str) -> tuple[str, ...]:
        return ("1.1.1.1",) if host in {"notes.example.test", "journal.example.test"} else ()

    def read(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "1.1.1.1"
        host = request.headers["Host"]
        if request.url.path == "/redirect" or self.state == "redirect":
            return httpx.Response(302, headers={"Location": "https://elsewhere.example.test/feed.xml"})
        if request.url.path != "/engineering/releases/incident-recovery/feed.xml" or self.state == "failed":
            return httpx.Response(503)
        title = "Инженерные заметки" if host == "notes.example.test" else "Учебный журнал выпусков"
        entry = "Тест восстановления" if self.state != "edit" else "Проверка восстановления после сбоя"
        etag = '"feed-fixture-edit"' if self.state == "edit" else '"feed-fixture-first"'
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304, headers={"ETag": etag})
        stream = BrowserRssStream(f'<rss version="2.0"><channel><title>{title}</title><item>'
                                  f'<guid isPermaLink="false">fixture-edition</guid><title>{entry}</title>'
                                  f'<link>https://{host}/entry</link><description>Вымышленный текст испытания.</description>'
                                  '</item></channel></rss>')
        return httpx.Response(200, headers={"Content-Type": "application/rss+xml", "ETag": etag}, stream=stream)


class BrowserSourceDirectory:
    reassigned = False
    stale_topic = False
    qr: QrStatus | None = None
    qr_session: str | None = None
    qr_mode = "ready"
    next_page = "fixture-catalog-next-page-key-01"
    catalog_entries = (
        CatalogItem(peer_id="526", peer_kind="channel", username="fixture_catalog_news", title="Учебные новости ИИ",
                    public=True, forum=False),
        CatalogItem(peer_id="527", peer_kind="supergroup", username="fixture_catalog_open", title="Учебный открытый форум",
                    public=True, forum=True),
        CatalogItem(peer_id="528", peer_kind="supergroup", username=None, title="Учебная лаборатория", public=False, forum=True),
        CatalogItem(peer_id="529", peer_kind="channel", username="fixture_catalog_far", title="Дальняя лента",
                    public=True, forum=False),
    )
    entries: ClassVar[dict[str, ResolvedSource]] = {
        "fixture_browser_forum": ResolvedSource(
            Peer(521, "fixture_browser_forum", PeerKind.SUPERGROUP, public=True, forum=True),
            "Учебная подборка", (Role.COLLECTION, Role.FEED), owner_id=17,
            topics=(Choice(41, "Агенты"), Choice(42, "Инструменты")), authors=(Choice(22, "Ирина Соколова"),),
        ),
        "fixture_browser_editorial": ResolvedSource(
            Peer(522, "fixture_browser_editorial", PeerKind.CHANNEL, public=True),
            "Учебная редакция", (Role.COLLECTION, Role.EDITORIAL, Role.FEED), owner_id=17,
        ),
        "fixture_browser_reused": ResolvedSource(
            Peer(523, "fixture_browser_reused", PeerKind.CHANNEL, public=True),
            "Учебная открытая лента", (Role.FEED,),
        ),
    }

    def resolve(self, username, *, topic_id=None):
        found = self.entries.get(username)
        if found is None:
            raise DirectoryError("not_public")
        if self.reassigned and username == "fixture_browser_reused":
            return ResolvedSource(Peer(524, username, PeerKind.CHANNEL, public=True), "Другая лента", (Role.FEED,))
        if topic_id is None:
            return found
        return replace(found, topics=tuple(topic for topic in found.topics if topic.id == topic_id))

    def catalog_page(self, body):
        if self.qr_mode == "missing":
            raise CatalogError(503, "telegram_session_missing")
        if self.qr_mode == "connecting":
            raise CatalogError(503, "telegram_reader_connecting")
        query = body.query.casefold()
        entries = self.catalog_entries[3:] if body.cursor else self.catalog_entries[:3]
        return CatalogPage(items=[entry for entry in entries if query in entry.title.casefold() or query in (entry.username or "")],
                           next_cursor=None if body.cursor else self.next_page)

    def catalog_topics(self, body):
        if body.peer_id == "527" and not body.cursor:
            return TopicsPage(topics=[TopicItem(id="51", label="Архив")], next_cursor=None)
        if body.peer_id == "528":
            if body.cursor:
                return TopicsPage(topics=[TopicItem(id="62", label="Разбор моделей")], next_cursor=None)
            topics = [TopicItem(id="61", label="Интеграции")]
            if not self.stale_topic:
                topics.append(TopicItem(id="63", label="Устаревшая тема"))
            return TopicsPage(topics=topics, next_cursor=self.next_page)
        raise CatalogError(404, "telegram_catalog_source_unavailable")

    def verify_catalog(self, body):
        sources = []
        for scope in body.sources:
            # The archive remains active after the source-removal scenario revokes its own peer.
            if scope.peer_id in {"525", "8529", "8530", "8540"} and (
                scope.peer_kind, scope.username, scope.topic_id
            ) == ("supergroup", None, "22"):
                sources.append(ResolvedSource(
                    Peer(int(scope.peer_id), "", PeerKind.SUPERGROUP, public=False, forum=True),
                    "Форум исследований" if scope.peer_id in {"8530", "8540"} else "Учебный закрытый форум",
                    (Role.COLLECTION,), topics=(Choice(22, "Инструменты"),),
                ))
                continue
            entry = next((entry for entry in self.catalog_entries if (
                entry.peer_id, entry.peer_kind, entry.username,
            ) == (scope.peer_id, scope.peer_kind, scope.username)), None)
            if entry is None:
                raise CatalogError(409, "registration_scope_unavailable", scope=scope)
            peer = Peer(int(entry.peer_id), entry.username or "", PeerKind(entry.peer_kind), entry.public, entry.forum)
            if entry.peer_id == "528":
                if scope.topic_id not in ("61", "62"):
                    self.stale_topic = True
                    raise CatalogError(409, "registration_scope_unavailable", scope=scope)
                topics = (Choice(61, "Интеграции"), Choice(62, "Разбор моделей"))
                sources.append(ResolvedSource(peer, entry.title, (Role.COLLECTION,), topics=topics))
            elif entry.forum and scope.topic_id in (None, "51"):
                sources.append(ResolvedSource(peer, entry.title, (Role.COLLECTION, Role.FEED), owner_id=17,
                                              topics=(Choice(51, "Архив"),)))
            elif not entry.forum and scope.topic_id is None:
                sources.append(ResolvedSource(peer, entry.title, (Role.FEED,)))
            else:
                raise CatalogError(409, "registration_scope_unavailable", scope=scope)
        return VerifiedCatalog(sources=sources)

    def qr_request(self, action, payload):
        if action == "start":
            if self.qr_mode != "missing":
                raise QrError(409, "telegram_qr_session_exists")
            self.qr_session = payload["session_digest"]
            self.qr = QrStatus(attempt_id=uuid4(), state="scanning", reader="missing",
                               qr_png=qr_png(b"synthetic initial image"), expires_at=datetime.now(UTC) + timedelta(seconds=30))
            return self.qr
        active = self.qr
        if active is None or str(active.attempt_id) != payload.get("attempt_id") or self.qr_session != payload.get("session_digest"):
            raise QrError(404, "telegram_qr_attempt_unavailable")
        if action == "cancel":
            self.qr = QrStatus(attempt_id=active.attempt_id, state="cancelled", reader="missing")
        elif action == "password":
            if payload.get("password") == "fixture two-step code":
                self.qr_mode = "connecting"
                self.qr = QrStatus(attempt_id=active.attempt_id, state="saved", reader="connecting")
            else:
                self.qr = QrStatus(attempt_id=active.attempt_id, state="password", reader="missing",
                                   error="telegram_qr_password_invalid")
        return self.qr

    def qr_fixture(self, state):
        if state == "missing":
            self.qr_mode = "missing"
            self.qr = None
            return
        if self.qr is None:
            raise HTTPException(409, "No synthetic QR attempt")
        if state == "refresh":
            self.qr = QrStatus(attempt_id=self.qr.attempt_id, state="starting", reader="missing")
        elif state == "refresh_ready":
            self.qr = QrStatus(attempt_id=self.qr.attempt_id, state="scanning", reader="missing",
                               qr_png=qr_png(b"synthetic updated image"), expires_at=datetime.now(UTC) + timedelta(seconds=30))
        elif state == "scan":
            self.qr = QrStatus(attempt_id=self.qr.attempt_id, state="password", reader="missing")
        elif state == "ready":
            self.qr_mode = "ready"
            self.qr = QrStatus(attempt_id=self.qr.attempt_id, state="saved", reader="ready")
        else:
            raise HTTPException(422, "Unknown Telegram fixture state")

    def reconcile(self, rule, peer, generation, after, *, mode):
        event = Update(
            message=MessageKey(peer.id, 21), position=14, occurred_at=rule.since + timedelta(seconds=1),
            actor_kind=ActorKind.USER, actor_id=17, topic_id=rule.topic_id, text="Вымышленный текст для источника",
        )
        if after is None:
            return ReadBatch(peer, generation, (event,), VerifiedRange(10, 12), start_after=10)
        return ReadBatch(peer, generation, (event,), VerifiedRange(12, 14))


def seed_browser_sources(app, engine, directory):
    with TestClient(app, base_url="http://localhost") as client:
        session = client.post("/session", json={"passphrase": PASSPHRASE})
        session.raise_for_status()
        headers = {"X-CSRF-Token": session.json()["csrf_token"]}
        for username, role, topic in (
            ("fixture_browser_forum", "collection", "41"),
            ("fixture_browser_reused", "feed", None),
        ):
            entry = directory.resolve(username)
            reply = client.post("/sources", headers=headers, json={
                "address": f"@{username}", "expected_peer_id": str(entry.peer.id),
                "expected_peer_kind": entry.peer.kind, "role": role, "topic_id": topic, "allowed_author_ids": [],
            })
            reply.raise_for_status()
            source_id = UUID(reply.json()["id"])
            with Session(engine) as db, db.begin():
                binding = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == source_id)).one()
                grant = db.get(Grant, (binding.workspace_id, binding.source_id, binding.policy_ref))
                assert grant is not None
                grant.mode = "reference"
                grant.expires_at += timedelta(days=30)
            check = client.post(f"/sources/{source_id}/coverage", headers=headers, json={"generation": 1})
            check.raise_for_status()
        client.delete("/session", headers=headers).raise_for_status()
    directory.reassigned = True


def main() -> None:
    database = local_database_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    if not database.database or not database.database.endswith("_test"):
        raise ValueError("The browser test requires a disposable database ending in _test")

    schema = f"test_{uuid4().hex}"
    admin = create_engine(database, hide_parameters=True)
    test_url = database.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(test_url, hide_parameters=True)
    runtime = test_url.set(username="sb_runtime", password=os.environ["SECOND_BRAIN_TEST_RUNTIME_PASSWORD"])
    root = Path(__file__).resolve().parents[2]
    with TemporaryDirectory(prefix="browser-", dir=os.environ.get("SECOND_BRAIN_E2E_TEMP")) as run:
        try:
            with admin.begin() as conn:
                conn.execute(text(f"CREATE SCHEMA {schema}"))
            with engine.begin() as conn:
                config = Config(str(root / "alembic.ini"))
                config.set_main_option("script_location", str(root / "migrations"))
                config.attributes["connection"] = conn
                command.upgrade(config, "head")
                grant_runtime_privileges(conn, "sb_runtime", schema)

            bootstrap = uuid4().hex
            with TestClient(create_app(Settings(
                runtime.render_as_string(hide_password=False), bootstrap_token=bootstrap,
            )), base_url="http://localhost") as client:
                response = client.post(
                    "/owner/bootstrap", json={"token": bootstrap, "passphrase": PASSPHRASE}
                )
                response.raise_for_status()
            with Session(engine) as db, db.begin():
                workspace_id = db.scalars(select(Owner.workspace_id)).one()
                db.add(Source(
                    workspace_id=workspace_id, id=SOURCE, kind="manual", enabled=True, is_public=True,
                ))
                db.flush()
                now = datetime.now(UTC)
                db.add(Grant(
                    workspace_id=workspace_id, source_id=SOURCE, id=GRANT, mode="analyze",
                    starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=30),
                ))
            journal = Journal.initialize(Path(run) / "revocations.sqlite3", workspace_id)
            settings = Settings(
                runtime.render_as_string(hide_password=False),
                revocations=JournalConfig(journal.path, journal.journal_id),
                synthetic_proposals=True,
                personal_bot=PERSONAL_BOT,
            )
            for module in (captures, decisions, ideas, inbox, projects, revoke):
                module.datetime = FixtureClock
            directory = BrowserSourceDirectory()
            rss = BrowserRss()
            analysis_fixture = BrowserBatchAnalysis()
            app = create_app(settings, source_directory=directory, rss_fetcher=RssFetcher(
                resolver=rss.resolve, transport=httpx.MockTransport(rss.read),
            ), batch_runner=analysis_fixture.runner)
            seed_browser_sources(app, engine, directory)

            @app.post("/testing/telegram-qr", include_in_schema=False)
            def telegram_qr_state(body: dict, _: MutationIdentity) -> dict[str, str]:
                directory.qr_fixture(body.get("state"))
                return {"state": directory.qr.state if directory.qr else directory.qr_mode}

            @app.post("/testing/telegram-batch-fixture/{project_id}", include_in_schema=False)
            def telegram_batch_fixture(project_id: UUID, identity: MutationIdentity) -> dict[str, UUID]:
                with Session(engine) as db, db.begin():
                    project = db.get(ProjectSnapshot, (identity.workspace_id, project_id, 1))
                    if project is None:
                        raise HTTPException(404, "Missing synthetic project")
                    return {"source_id": seed_batches(db, identity.workspace_id, project, journal.snapshot())}

            @app.post("/testing/telegram-analysis-fixture/{project_id}", include_in_schema=False)
            def telegram_analysis_fixture(project_id: UUID, identity: MutationIdentity) -> dict[str, UUID]:
                with Session(engine) as db, db.begin():
                    project = db.get(ProjectSnapshot, (identity.workspace_id, project_id, 1))
                    if project is None:
                        raise HTTPException(404, "Missing synthetic project")
                    return {"source_id": analysis_fixture.seed(db, identity.workspace_id, project, journal, settings)}

            @app.post("/testing/telegram-analysis/{source_id}/{action}", include_in_schema=False)
            def telegram_analysis_action(source_id: UUID, action: str, identity: MutationIdentity) -> dict[str, int | bool]:
                key = identity.workspace_id, source_id
                fixture = analysis_fixture.states.get(key)
                if fixture is None:
                    raise HTTPException(404, "Missing synthetic analysis")
                if action == "release":
                    fixture.released.set()
                elif action == "cleanup":
                    with Session(engine) as db, db.begin():
                        analysis_fixture.cleanup(db, *key)
                elif action != "status":
                    raise HTTPException(422, "Choose a fixture action")
                return {"calls": fixture.calls, "awaiting_body": fixture.awaiting_body.is_set()}

            @app.post("/testing/rss-response", include_in_schema=False)
            def rss_response(body: dict, _: MutationIdentity) -> dict[str, str]:
                choice = body.get("state")
                if choice not in ("normal", "failed", "redirect", "edit"):
                    raise HTTPException(422, "Unknown RSS fixture state")
                rss.state = choice
                return {"state": rss.state}

            @app.post("/testing/advance-week", include_in_schema=False)
            def advance_week(_: MutationIdentity) -> dict[str, str]:
                if FixtureClock.offset:
                    raise HTTPException(409, "The fixture clock already advanced")
                FixtureClock.offset = timedelta(days=7)
                return {"now": FixtureClock.now(UTC).isoformat()}

            @app.post("/testing/compare-fixture", include_in_schema=False)
            def compare_fixture(idea: UUID, identity: MutationIdentity) -> dict[str, str]:
                now = datetime.now(UTC)
                day = now.date() - timedelta(days=1)
                with Session(engine) as db, db.begin():
                    proposal = db.get(ProposalContent, (identity.workspace_id, idea, 1))
                    if proposal is None:
                        raise HTTPException(404, "Missing synthetic proposal")
                    event_id = str(uuid4())
                    slots = [{
                        "id": str(uuid4()), "arm": arm, "event_id": event_id, "source_id": str(proposal.source_id),
                        "revision_id": str(proposal.revision_id), "policy_ref": str(proposal.policy_ref),
                        "idea_id": str(idea) if arm == "a" else None, "version": 1 if arm == "a" else None,
                    } for arm in ("a", "b")]
                    db.add(PilotComparison(
                        workspace_id=identity.workspace_id, day=day, id=uuid4(), timezone="Europe/Moscow", created_at=now,
                        cutoff=now - timedelta(days=1), state="ready", project_first=True,
                        coverage_complete=True, corpus_digest="0" * 64, slots=slots,
                    ))
                return {"day": day.isoformat()}

            @app.post("/testing/personal-bot-update", include_in_schema=False)
            def personal_bot_update(body: dict, _: MutationIdentity) -> dict[str, list[int]]:
                replies = []

                def emulate(request: httpx.Request) -> httpx.Response:
                    if request.url.path.endswith("/getUpdates"):
                        return httpx.Response(200, json={"ok": True, "result": [body]})
                    if request.url.path.endswith("/sendMessage"):
                        replies.append(json.loads(request.content)["chat_id"])
                        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
                    return httpx.Response(404)

                with httpx.Client(
                    base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(emulate),
                ) as client:
                    PersonalBotPoller(
                        app.state.session_factory, workspace_id, PERSONAL_BOT, TelegramBotAPI(client),
                    ).poll_once()
                return {"replies": replies}

            @app.post("/testing/personal-buttons", include_in_schema=False)
            def personal_buttons(body: dict, _: MutationIdentity) -> dict[str, list]:
                messages = []
                callbacks = []
                file_requests = []
                image = fixture_image()

                def poll(request: httpx.Request) -> httpx.Response:
                    if request.url.path.endswith("/getUpdates"):
                        return httpx.Response(200, json={"ok": True, "result": body.get("updates", [])})
                    if request.url.path.endswith("/answerCallbackQuery"):
                        callbacks.append(json.loads(request.content))
                        return httpx.Response(200, json={"ok": True, "result": True})
                    return httpx.Response(404)

                async def send(request: httpx.Request) -> httpx.Response:
                    payload = json.loads(request.content)
                    sent = {
                        "message_id": next(PERSONAL_MESSAGES), "text": payload["text"],
                        "chat": {"id": payload["chat_id"], "type": "private"},
                        "from": {"id": PERSONAL_BOT.bot_id, "is_bot": True},
                        "reply_markup": payload.get("reply_markup"),
                    }
                    messages.append(sent)
                    return httpx.Response(200, json={"ok": True, "result": sent})

                async def media(request: httpx.Request) -> httpx.Response:
                    file_requests.append(request.url.path)
                    if request.url.path.endswith("/getFile"):
                        payload = json.loads(request.content)
                        if payload.get("file_id") != "synthetic-browser-image":
                            return httpx.Response(404)
                        result = {
                            "file_unique_id": "synthetic-browser-image-id",
                            "file_path": "photos/browser-fixture.png", "file_size": len(image),
                        }
                        return httpx.Response(200, stream=httpx.ByteStream(json.dumps({"ok": True, "result": result}).encode()))
                    if request.url.path.endswith("/photos/browser-fixture.png"):
                        return httpx.Response(200, stream=httpx.ByteStream(image))
                    return httpx.Response(404)

                origin = "https://api.telegram.org/synthetic/"
                with httpx.Client(base_url=origin, transport=httpx.MockTransport(poll)) as client, asyncio.Runner() as runner:
                    async_client = httpx.AsyncClient(base_url=origin, transport=httpx.MockTransport(send))
                    files = httpx.AsyncClient(base_url=origin, transport=httpx.MockTransport(media))
                    try:
                        def outbound(chat_id: int, message: str, markup: dict | None) -> int:
                            return runner.run(send_proposal_card(async_client, chat_id, message, markup))

                        def retrieve(photo: PhotoSize, allowed: Callable[[], bool]) -> bytearray:
                            return runner.run(download_photo(files, files, photo, allowed))

                        PersonalBotPoller(
                            app.state.session_factory, workspace_id, PERSONAL_BOT, TelegramBotAPI(client),
                            journal=settings.revocations, send_card=outbound, download=retrieve, recognize=fixture_recognition,
                        ).poll_once()
                    finally:
                        runner.run(async_client.aclose())
                        runner.run(files.aclose())
                return {"messages": messages, "callbacks": callbacks, "file_requests": file_requests}

            @app.post("/testing/personal-card-lost-ack", include_in_schema=False)
            def personal_card_lost_ack(_: MutationIdentity) -> dict[str, list[str]]:
                messages = []

                async def emulate(request: httpx.Request) -> httpx.Response:
                    messages.append(json.loads(request.content)["text"])
                    raise httpx.ReadTimeout("synthetic lost reply")

                with asyncio.Runner() as runner:
                    async_client = httpx.AsyncClient(
                        base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(emulate),
                    )
                    try:
                        def send(chat_id: int, message: str, markup: dict | None) -> int:
                            return runner.run(send_proposal_card(async_client, chat_id, message, markup))

                        dispatch_next(app.state.session_factory, settings.revocations, workspace_id, PERSONAL_BOT, send)
                    finally:
                        runner.run(async_client.aclose())
                return {"messages": messages}

            @app.post("/testing/personal-bot-gap", include_in_schema=False)
            def personal_bot_gap(_: MutationIdentity) -> None:
                with app.state.session_factory.begin() as db:
                    record_poll_success(db, workspace_id, PERSONAL_BOT, datetime.now(UTC) + timedelta(hours=26))

            @app.post("/testing/personal-delivery-source", include_in_schema=False)
            def personal_delivery_source(identity: MutationIdentity, reuse: bool = False) -> dict[str, UUID | bool]:
                # The decision scenario revokes its own fixture. This scenario uses a separate public source.
                source_id, grant_id = uuid4(), uuid4()
                with Session(engine) as db, db.begin():
                    now = datetime.now(UTC)
                    if reuse:
                        existing = db.execute(select(Grant.source_id, Grant.id).join(
                            Source, (Source.workspace_id == Grant.workspace_id) & (Source.id == Grant.source_id),
                        ).where(
                            Grant.workspace_id == identity.workspace_id, Source.kind == "manual", Source.enabled,
                            Grant.mode == "analyze", Grant.revoked_at.is_(None), Grant.expires_at > now,
                        )).one_or_none()
                        if existing is not None:
                            return {"source_id": existing[0], "policy_ref": existing[1], "reused": True}
                    db.add(Source(workspace_id=identity.workspace_id, id=source_id, kind="manual", enabled=True, is_public=True))
                    db.flush()
                    db.add(Grant(
                        workspace_id=identity.workspace_id, source_id=source_id, id=grant_id,
                        mode="analyze", starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=30),
                    ))
                return {"source_id": source_id, "policy_ref": grant_id}

            @app.post("/testing/research/{source}/{project}", include_in_schema=False)
            def seed_research(source: UUID, project: UUID, identity: MutationIdentity, prospective: bool = False) -> None:
                messages = [PrivateHistoryMessage(
                    id=key, occurred_at=datetime.now(UTC), body="Замерить задержку при первом запросе.",
                    origin=f"https://t.me/c/{8540 if prospective else 8530}/22/{key}", forwarded=False, reply_to=None, reply_origin=None,
                ) for key in (18, 12)]
                with app.state.session_factory() as db:
                    target = watch_target(db, settings, source)
                    commit_page(db, settings, target, 998, None, PrivateHistoryPage(
                        history=PrivateHistory(items=messages), newest=18, oldest=12,
                    ))
                with app.state.session_factory.begin() as db:
                    rev = db.scalar(select(ProjectSnapshot.revision).where(
                        ProjectSnapshot.workspace_id == identity.workspace_id, ProjectSnapshot.project_id == project))
                    if prospective:
                        db.add(ResearchTurn(
                            thread_id=uuid4(), workspace_id=identity.workspace_id, source_id=source,
                            generation=target.generation, anchor_id=18, edition=0, project_id=project,
                            attempt=0, budget_day=datetime.now(UTC).date(),
                            usage={"tokens": {"total": 200, "input": 180, "cached": 60, "output": 20, "reasoning": 7},
                                   "stage": "deep", "model": "gpt-6.2-sol", "effort": "high", "status": "completed",
                                   "started": datetime.now(UTC).isoformat(), "ended": datetime.now(UTC).isoformat()},
                        ))
                        result = {"project_id": str(project), "project_revision": rev, "project": "Линия",
                                  "title": "Проверить перезапуск", "benefit": "Сохранить ответ.",
                                  "check": "Повторить запуск.", "uncertainty": "", "citations": []}
                        db.add(TopicFinding(
                            workspace_id=identity.workspace_id, source_id=source, anchor_id=18,
                            body={"message_ids": [18], "conclusion": "Есть идея.", "results": [], "ideas": [{
                                "project_id": str(project), "idea_id": "example", "result": result,
                                "info": {"verdict": "applicable", "prospective": True,
                                         "brief": {"context": "При повторном запуске задача ищет сохранённый ответ.",
                                                   "change": "Проверить повторный запуск.", "effect": "Ответ не теряется.",
                                                   "trial": None},
                                         "relevance": {
                                    "level": "investigate", "title": result["title"],
                                    "reason": "Неизвестна частота сбоев.", "trigger": "При следующем сбое.",
                                }},
                            }]},
                        ))
                        return
                    for message in messages:
                        db.add(TopicFinding(
                            workspace_id=identity.workspace_id, source_id=source, anchor_id=message.id,
                            body={
                                "message_ids": [message.id], "conclusion": "Тест использует прогретый кеш.",
                                "research_threads": {str(project): str(uuid4())},
                                "profiles": {"selection": "astra-medium", "investigation": "sol-high"},
                                "investigations": {str(project): {"kind": "unexpected", **({"relevance": {
                                    "level": "review", "title": "Сравнить холодный запуск",
                                    "reason": "Повторный запрос уже измерен, первый ещё нет.",
                                    "trigger": "До следующего замера",
                                }} if message.id == 18 else {})}},
                                "results": [{
                                    "project_id": str(project), "project_revision": rev, "project": "Атлас",
                                    "title": "Сравнить холодный запуск", "benefit": "Измерить задержку до прогрева.",
                                    "check": "Сравнить первый запрос с повторным.", "uncertainty": "Нужна одна карта.",
                                    "citations": [{"message_id": message.id, "quote": message.body}],
                                }],
                            },
                        ))

            uvicorn.run(app, host="127.0.0.1", port=8737, access_log=False)
        finally:
            engine.dispose()
            try:
                with admin.begin() as conn:
                    conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            finally:
                admin.dispose()


if __name__ == "__main__":
    main()
