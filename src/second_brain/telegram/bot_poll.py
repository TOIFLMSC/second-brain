"""Poll a dedicated Bot API account for personal-chat events."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from time import monotonic, sleep
from typing import Protocol
from uuid import UUID

import httpx
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Connection, create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.ocr import PreparedImage, Recognition, TesseractEngine
from second_brain.brief_delivery import (
    RunUnavailable,
    SendBrief,
    dispatch_brief,
    resolve_comparison_origin,
)
from second_brain.brief_windows import POLL_CONTINUITY, PollWindow
from second_brain.db import Owner
from second_brain.revocation_journal import JournalConfig
from second_brain.settings import Settings
from second_brain.telegram.bot import BotUpdate, receive_start
from second_brain.telegram.bot_config import BotConfig, matches_bot_credential
from second_brain.telegram.buttons import Markup
from second_brain.telegram.delivery import (
    BotSendUnknown,
    SendCard,
    dispatch_next,
    record_poll_success,
)
from second_brain.telegram.interactions import cleanup_expired, deliver_effect, process_interaction
from second_brain.telegram.personal_photo import DownloadPhoto, RecognizePhoto, process_photo_reply
from second_brain.telegram.personal_photo_transport import PhotoSize, download_photo

OFFSET_WINDOW_SECONDS = 24 * 60 * 60
UPDATES = TypeAdapter(list[BotUpdate])
CONFIRM_IN_WEB = "Подтвердите привязку в разделе «Telegram» в Second Brain."
CARD_SEND_SECONDS = 3
MAX_POLL_CLOCK_SKEW = 5
log = logging.getLogger(__name__)


class BotTransportError(RuntimeError):
    pass


class BotTransport(Protocol):
    def updates(self, offset: int | None) -> list[BotUpdate]: ...

    def pairing_received(self, chat_id: int) -> None: ...

    def answer_callback(self, callback_id: str, message: str | None) -> None: ...


class PilotPollMode(Protocol):
    def verify(self) -> None: ...

    def handle(self, update: BotUpdate) -> None: ...


class TelegramBotAPI:
    def __init__(self, client: httpx.Client, *, before_body: Callable[[], None] | None = None) -> None:
        self.client = client
        self.before_body = before_body

    def call(self, method: str, payload: dict[str, object]) -> object:
        try:
            request = self.client.build_request("POST", method, json=payload)
            response = self.client.send(guarded_body(request, self.before_body))
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise BotTransportError("Telegram Bot API unavailable") from None
        if not response.is_success or not isinstance(data, dict) or data.get("ok") is not True:
            raise BotTransportError("Telegram Bot API rejected the request")
        return data.get("result")

    def verify_identity(self, config: BotConfig) -> None:
        result = self.call("getMe", {})
        if (
            not isinstance(result, dict) or type(result.get("id")) is not int or result["id"] != config.bot_id
            or result.get("is_bot") is not True
            or str(result.get("username", "")).casefold() != config.username.casefold()
        ):
            raise BotTransportError("Telegram Bot API account differs from configuration")

    def updates(self, offset: int | None) -> list[BotUpdate]:
        payload: dict[str, object] = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            return UPDATES.validate_python(self.call("getUpdates", payload))
        except ValidationError:
            raise BotTransportError("Invalid Telegram Bot API update response") from None

    def pairing_received(self, chat_id: int) -> None:
        self.call("sendMessage", {"chat_id": chat_id, "text": CONFIRM_IN_WEB, "protect_content": True})

    def answer_callback(self, callback_id: str, message: str | None) -> None:
        payload: dict[str, object] = {"callback_query_id": callback_id}
        if message is not None:
            payload["text"] = message
        self.call("answerCallbackQuery", payload)


class CheckedBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, content: bytes, require: Callable[[], None]) -> None:
        self.content = content
        self.require = require

    def __iter__(self) -> Iterator[bytes]:
        self.require()
        yield self.content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.require()
        yield self.content


def guarded_body(request: httpx.Request, before_body: Callable[[], None] | None) -> httpx.Request:
    if before_body is None:
        return request
    return httpx.Request(
        request.method, request.url, headers=request.headers, extensions=request.extensions,
        stream=CheckedBody(request.content, before_body),
    )


async def send_proposal_card(
    client: httpx.AsyncClient, chat_id: int, message: str, markup: Markup | None = None,
    *, before_body: Callable[[], None] | None = None,
) -> int:
    payload: dict[str, object] = {
        "chat_id": chat_id, "text": message, "protect_content": True,
        "link_preview_options": {"is_disabled": True},
    }
    if markup is not None:
        payload["reply_markup"] = markup
    try:
        async with asyncio.timeout(CARD_SEND_SECONDS):
            request = client.build_request("POST", "sendMessage", json=payload)
            reply = await client.send(guarded_body(request, before_body))
            data = reply.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise BotSendUnknown("Could not confirm Telegram card delivery") from None
    if reply.is_success and isinstance(data, dict) and data.get("ok") is True:
        result = data.get("result")
        if isinstance(result, dict):
            message_id, chat = result.get("message_id"), result.get("chat")
            if (
                type(message_id) is int and 0 < message_id < 2**63
                and isinstance(chat, dict) and chat.get("type") == "private"
                and type(chat.get("id")) is int and chat["id"] == chat_id
            ):
                return message_id
    raise BotSendUnknown("Could not confirm Telegram card delivery")


class PersonalBotPoller:
    def __init__(
        self, factory: sessionmaker[Session], workspace_id: UUID, config: BotConfig, transport: BotTransport,
        *, journal: JournalConfig | None = None, send_card: SendCard | None = None,
        download: DownloadPhoto | None = None, recognize: RecognizePhoto | None = None,
        pilot: PilotPollMode | None = None, send_brief: SendBrief | None = None,
        require_worker: Callable[[], None] | None = None, clock: Callable[[], datetime] | None = None,
        comparison_origin: str | None = None, local_comparison: bool = False,
    ) -> None:
        self.factory = factory
        self.workspace_id = workspace_id
        self.config = config
        self.transport = transport
        self.journal = journal
        self.send_card = send_card
        self.download = download
        self.recognize = recognize
        self.pilot = pilot
        self.send_brief = send_brief
        self.require_worker = require_worker
        self.comparison_origin = comparison_origin
        self.local_comparison = local_comparison
        self.clock = clock or (lambda: datetime.now(UTC))
        self.brief_poll: tuple[datetime, float] | None = None
        self.offset: int | None = None
        self.offset_until = 0.0

    def poll_once(self) -> None:
        previous, self.brief_poll = self.brief_poll, None
        if self.pilot is not None:
            self.pilot.verify()
        elif self.send_card is not None:
            dispatch_next(self.factory, self.journal, self.workspace_id, self.config, self.send_card)
        # A previously confirmed ID can be larger than the first ID after idle reset.
        batch = self.transport.updates(self.offset if monotonic() < self.offset_until else None)
        checked_at, checked_monotonic = self.clock(), monotonic()
        self.offset = None
        offset_until = monotonic() + OFFSET_WINDOW_SECONDS
        if self.pilot is not None:
            self.pilot.verify()
        with self.factory.begin() as db:
            record_poll_success(db, self.workspace_id, self.config, datetime.now(UTC))
            if self.pilot is None:
                cleanup_expired(db, self.workspace_id, self.config, datetime.now(UTC))
        for update in sorted(batch, key=lambda event: event.update_id):
            if self.pilot is not None:
                self.pilot.handle(update)
                self.offset = update.update_id + 1
                self.offset_until = offset_until
                continue
            if update.callback_query is not None or (update.message is not None and update.message.reply_to_message is not None):
                if update.callback_query is None and update.message is not None and update.message.photo is not None:
                    result = process_photo_reply(
                        self.factory, self.journal, self.workspace_id, self.config, update,
                        download=self.download, recognize=self.recognize, send=self.send_card,
                    )
                else:
                    result = process_interaction(
                        self.factory, self.journal, self.workspace_id, self.config, update, datetime.now(UTC),
                    )
                self.offset = update.update_id + 1
                self.offset_until = offset_until
                if update.callback_query is not None:
                    try:
                        self.transport.answer_callback(update.callback_query.id, result.answer)
                    except BotTransportError:
                        log.warning("Telegram did not acknowledge the callback response")
                if result.effect is not None and self.send_card is not None:
                    deliver_effect(self.factory, self.journal, self.workspace_id, self.config, result.effect, self.send_card)
                continue
            with self.factory.begin() as db:
                chat_id = receive_start(db, self.workspace_id, self.config, update, datetime.now(UTC))
            self.offset = update.update_id + 1
            self.offset_until = offset_until
            if chat_id is not None:
                try:
                    self.transport.pairing_received(chat_id)
                except BotTransportError:
                    # The Web state is durable. A lost send acknowledgement must not cause another send.
                    log.warning("Telegram pairing reply could not be confirmed")
        if self.pilot is None and self.send_brief is not None and self.require_worker is not None:
            prior = None
            if previous is not None:
                wall_gap = (checked_at - previous[0]).total_seconds()
                elapsed = checked_monotonic - previous[1]
                if 0 <= elapsed <= POLL_CONTINUITY.total_seconds() and abs(wall_gap - elapsed) <= MAX_POLL_CLOCK_SKEW:
                    prior = previous[0]

            def check_window() -> None:
                wall_gap = (self.clock() - checked_at).total_seconds()
                elapsed = monotonic() - checked_monotonic
                if not 0 <= elapsed <= POLL_CONTINUITY.total_seconds() or abs(wall_gap - elapsed) > MAX_POLL_CLOCK_SKEW:
                    raise RunUnavailable("The poll that confirmed this window is stale")

            dispatch_brief(
                self.factory, self.journal, self.workspace_id, self.config, PollWindow(checked_at, prior),
                self.send_brief, require_worker=self.require_worker, clock=self.clock, check_window=check_window,
                comparison_origin=self.comparison_origin, local_comparison=self.local_comparison,
            )
            self.brief_poll = checked_at, checked_monotonic


@contextmanager
def locked_personal_poller(control: Connection, workspace_id: UUID, bot_id: int) -> Iterator[Callable[[], None]]:
    lock_key = {"key": f"second-brain:personal-bot-poller:{workspace_id}:{bot_id}"}
    if not control.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), lock_key):
        raise BotTransportError("A personal bot worker already holds the polling lock")
    backend = control.scalar(text("SELECT pg_backend_pid()"))
    control.commit()

    def verify() -> None:
        if control.scalar(text("SELECT pg_backend_pid()")) != backend:
            raise RuntimeError("The personal bot polling lock was lost")
        control.commit()

    try:
        yield verify
    finally:
        with suppress(SQLAlchemyError):
            control.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), lock_key).close()
            control.commit()


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    comparison_local_flag = os.environ.get("SECOND_BRAIN_COMPARISON_LOCAL", "")
    if comparison_local_flag not in ("", "0", "1"):
        raise SystemExit("The local comparison flag must be 0 or 1")
    local_comparison = comparison_local_flag == "1"
    try:
        comparison_origin = resolve_comparison_origin(
            os.environ.get("SECOND_BRAIN_COMPARISON_WEB_ORIGIN") or None, local_comparison,
        )
    except ValueError:
        raise SystemExit("Select one comparison delivery mode and use an HTTPS origin without a path for link delivery") from None
    settings = Settings.from_env()
    config = BotConfig.from_env()
    bot_credential = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_TOKEN", "")
    if config is None or not matches_bot_credential(config, bot_credential):
        raise SystemExit("Configure the personal bot identity and the worker token")
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    try:
        with engine.connect() as control:
            workspace_id = control.scalar(select(Owner.workspace_id))
            if workspace_id is None:
                raise SystemExit("Configure the Web owner before running the personal bot")
            with locked_personal_poller(control, workspace_id, config.bot_id) as verify, httpx.Client(
                base_url=f"https://api.telegram.org/bot{bot_credential}/", timeout=httpx.Timeout(32, connect=5),
                trust_env=False, follow_redirects=False,
            ) as client, asyncio.Runner() as runner:
                transport = TelegramBotAPI(client)
                transport.verify_identity(config)
                sender = httpx.AsyncClient(base_url=client.base_url, trust_env=False, follow_redirects=False)
                files = httpx.AsyncClient(
                    base_url=f"https://api.telegram.org/file/bot{bot_credential}/", trust_env=False, follow_redirects=False,
                )
                ocr = TesseractEngine(settings.ocr_executable) if settings.ocr_executable is not None else None
                try:
                    def send_card(chat_id: int, message: str, markup: Markup | None) -> int:
                        return runner.run(send_proposal_card(sender, chat_id, message, markup))

                    def send_brief(chat_id: int, message: str, before_body: Callable[[], None]) -> int:
                        return runner.run(send_proposal_card(sender, chat_id, message, before_body=before_body))

                    def download(photo: PhotoSize, allowed: Callable[[], bool]) -> bytearray:
                        return runner.run(download_photo(sender, files, photo, allowed))

                    def recognize(image: PreparedImage) -> Recognition:
                        assert ocr is not None
                        return runner.run(ocr.recognize_async(image))

                    poller = PersonalBotPoller(
                        sessionmaker(engine), workspace_id, config, transport,
                        journal=settings.revocations, send_card=send_card,
                        send_brief=send_brief, require_worker=verify,
                        comparison_origin=comparison_origin, local_comparison=local_comparison,
                        download=download if ocr is not None else None,
                        recognize=recognize if ocr is not None else None,
                    )
                    while True:
                        # A lost connection ends this worker along with its session lock.
                        verify()
                        try:
                            poller.poll_once()
                        except BotTransportError:
                            log.warning("Telegram Bot API poll unavailable")
                            sleep(5)
                finally:
                    runner.run(sender.aclose())
                    runner.run(files.aclose())
    except BotTransportError as error:
        raise SystemExit(str(error)) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
