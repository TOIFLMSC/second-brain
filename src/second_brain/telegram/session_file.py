"""Create a dedicated Telegram session without printing login secrets."""

import argparse
import asyncio
import os
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from getpass import getpass
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from telethon.sessions import StringSession

from second_brain.backup import read_key
from second_brain.telegram.scoped_client import ScopedTelegramClient

HEADER = b"second-brain/telegram-session/v1\0"


def telegram_api() -> tuple[int, str]:
    api_id = int(os.environ.get("SECOND_BRAIN_TELEGRAM_API_ID") or "0")
    api_hash = os.environ.get("SECOND_BRAIN_TELEGRAM_API_HASH", "")
    if api_id <= 0 or len(api_hash) != 32:
        raise ValueError("Telegram application credentials are required")
    return api_id, api_hash


@dataclass(frozen=True)
class SessionFile:
    path: Path
    key_path: Path

    @classmethod
    def from_env(cls) -> "SessionFile":
        path = Path(os.environ.get("SECOND_BRAIN_TELEGRAM_SESSION_FILE", ""))
        key_path = Path(os.environ.get("SECOND_BRAIN_TELEGRAM_SESSION_KEY_FILE", ""))
        if not path.is_absolute() or not key_path.is_absolute() or path.resolve() == key_path.resolve():
            raise ValueError("Separate absolute Telegram session and key paths are required")
        return cls(path, key_path)

    def read(self) -> str:
        with self.path.open("rb") as stream:
            data = stream.read(1025)
        if not data.startswith(HEADER) or not len(HEADER) + 28 < len(data) <= 1024:
            raise ValueError("Invalid encrypted Telegram session file")
        payload = data[len(HEADER):]
        nonce, encrypted = payload[:12], payload[12:]
        try:
            return AESGCM(read_key(self.key_path)).decrypt(nonce, encrypted, HEADER).decode("ascii")
        except (InvalidTag, UnicodeDecodeError):
            raise ValueError("Invalid encrypted Telegram session file or key") from None

    def write(self, session: str, *, publish: Callable[[Callable[[], None]], None] | None = None) -> None:
        nonce = os.urandom(12)
        data = HEADER + nonce + AESGCM(read_key(self.key_path)).encrypt(nonce, session.encode("ascii"), HEADER)
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.new")
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish the complete file without replacing a concurrent login.
            if publish is None:
                os.link(temporary, self.path)
            else:
                publish(lambda: os.link(temporary, self.path))
        finally:
            with suppress(OSError):
                temporary.unlink()


async def login() -> None:
    if not sys.stdin.isatty():
        raise RuntimeError("Telegram login requires an interactive terminal")
    target = SessionFile.from_env()
    if target.path.exists():
        raise FileExistsError("Telegram session file already exists")
    read_key(target.key_path)
    api_id, api_hash = telegram_api()
    session = StringSession()
    client = ScopedTelegramClient(session, api_id, api_hash, provisioning=True)
    try:
        prompt_phone = partial(getpass, "Telegram phone number: ")
        prompt_two_step = partial(getpass, "Telegram two-step verification password: ")
        await client.start(
            prompt_phone,
            prompt_two_step,
            code_callback=lambda: getpass("Telegram login code: "),
        )
        user = await client.get_me()
        if user is None or user.bot:
            raise RuntimeError("A Telegram user account is required")
        target.write(session.save())
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision an encrypted Telegram reader session")
    parser.add_argument("command", choices=["login"])
    parser.parse_args()
    asyncio.run(login())


if __name__ == "__main__":
    main()
