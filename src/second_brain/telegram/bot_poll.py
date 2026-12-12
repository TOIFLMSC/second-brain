"""Poll a dedicated Bot API account for personal-chat events."""

import logging
import os
import re
from datetime import UTC, datetime
from time import monotonic, sleep
from typing import Protocol
from uuid import UUID

import httpx
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from second_brain.db import Owner
from second_brain.settings import Settings
from second_brain.telegram.bot import BotUpdate, receive_start
from second_brain.telegram.bot_config import BotConfig

OFFSET_WINDOW_SECONDS = 24 * 60 * 60
UPDATES = TypeAdapter(list[BotUpdate])
CONFIRM_IN_WEB = "Подтвердите привязку в разделе «Telegram» в Second Brain."
log = logging.getLogger(__name__)


class BotTransportError(RuntimeError):
    pass


class BotTransport(Protocol):
    def updates(self, offset: int | None) -> list[BotUpdate]: ...

    def pairing_received(self, chat_id: int) -> None: ...


class TelegramBotAPI:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def call(self, method: str, payload: dict[str, object]) -> object:
        try:
            response = self.client.post(method, json=payload)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise BotTransportError("Telegram Bot API unavailable") from None
        if not response.is_success or not isinstance(data, dict) or data.get("ok") is not True:
            raise BotTransportError("Telegram Bot API rejected the request")
        return data.get("result")

    def verify_identity(self, config: BotConfig) -> None:
        result = self.call("getMe", {})
        if (
            not isinstance(result, dict) or result.get("id") != config.bot_id or result.get("is_bot") is not True
            or str(result.get("username", "")).casefold() != config.username.casefold()
        ):
            raise BotTransportError("Telegram Bot API account differs from configuration")

    def updates(self, offset: int | None) -> list[BotUpdate]:
        payload: dict[str, object] = {"timeout": 25, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            return UPDATES.validate_python(self.call("getUpdates", payload))
        except ValidationError:
            raise BotTransportError("Invalid Telegram Bot API update response") from None

    def pairing_received(self, chat_id: int) -> None:
        self.call("sendMessage", {"chat_id": chat_id, "text": CONFIRM_IN_WEB, "protect_content": True})


class PersonalBotPoller:
    def __init__(
        self, factory: sessionmaker[Session], workspace_id: UUID, config: BotConfig, transport: BotTransport,
    ) -> None:
        self.factory = factory
        self.workspace_id = workspace_id
        self.config = config
        self.transport = transport
        self.offset: int | None = None
        self.offset_until = 0.0

    def poll_once(self) -> None:
        # A previously confirmed ID can be larger than the first ID after idle reset.
        batch = self.transport.updates(self.offset if monotonic() < self.offset_until else None)
        self.offset = None
        offset_until = monotonic() + OFFSET_WINDOW_SECONDS
        for update in sorted(batch, key=lambda event: event.update_id):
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


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    config = BotConfig.from_env()
    bot_credential = os.environ.get("SECOND_BRAIN_PERSONAL_BOT_TOKEN", "")
    if config is None or not re.fullmatch(r"[0-9]{1,16}:[A-Za-z0-9_-]{20,128}", bot_credential):
        raise SystemExit("Configure the personal bot identity and the worker token")
    engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    try:
        with engine.connect() as control:
            workspace_id = control.scalar(select(Owner.workspace_id))
            if workspace_id is None:
                raise SystemExit("Configure the Web owner before running the personal bot")
            lock_key = f"second-brain:personal-bot-poller:{workspace_id}:{config.bot_id}"
            if not control.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), {"key": lock_key}):
                raise SystemExit("A personal bot worker already holds the polling lock")
            control.commit()
            with httpx.Client(
                base_url=f"https://api.telegram.org/bot{bot_credential}/", timeout=httpx.Timeout(32, connect=5),
                trust_env=False, follow_redirects=False,
            ) as client:
                transport = TelegramBotAPI(client)
                transport.verify_identity(config)
                poller = PersonalBotPoller(sessionmaker(engine), workspace_id, config, transport)
                while True:
                    # Check the lock connection before allowing a network poll. Explicit invalidation ends this worker.
                    control.execute(text("SELECT 1")).close()
                    control.commit()
                    try:
                        poller.poll_once()
                    except BotTransportError:
                        log.warning("Telegram Bot API poll unavailable")
                        sleep(5)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
