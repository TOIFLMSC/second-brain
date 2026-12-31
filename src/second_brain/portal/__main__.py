"""Local management and a single dedicated loopback listener."""

import argparse
import os
import secrets
import sys
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path

import pyotp
import segno
import uvicorn

from second_brain.settings import Settings, configured_journal
from second_brain.telegram.bot_config import BotConfig

from .protection import Credentials, Store
from .reader import Reader
from .server import Portal


def location(name: str) -> Path:
    path = Path(os.environ[name])
    if not path.is_absolute():
        raise ValueError("Absolute path required")
    resolved = path.resolve(strict=True)
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        raise ValueError("Private storage must be outside Git")
    return resolved


def storage(initialize: bool = False) -> Store:
    database = location("SB_PORTAL_DIRECTORY") / "trust.sqlite3"
    key = location("SB_PORTAL_KEY_DIRECTORY") / "totp.key"
    pepper = key.with_name("pin.key")
    if initialize:
        if any(path.exists() for path in (database, key, pepper)):
            raise ValueError("Existing trust storage")
        for path in (key, pepper):
            with path.open("xb") as stream:
                stream.write(secrets.token_bytes(32))
    store = Store(database, key.read_bytes(), pepper.read_bytes())
    if initialize:
        store.initialize()
    return store


def enroll(store: Store) -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Interactive terminal required")
    warnings.simplefilter("error", GetPassWarning)
    rotating = store.configured()
    if rotating:
        print("Смена защиты завершит все веб-сеансы.")
        previous_login = getpass("Текущий логин: ")
        previous_passphrase = getpass("Текущий пароль: ")
        previous_pin = getpass("Текущий PIN: ")
    login = getpass("Новый логин: ")
    passphrase = getpass("Пароль от 14 символов: ")
    pin = getpass("PIN из 6 цифр: ")
    if passphrase != getpass("Повторите пароль: ") or pin != getpass("Повторите PIN: "):
        raise ValueError("Confirmation mismatch")
    seed = pyotp.random_base32()
    uri = pyotp.TOTP(seed).provisioning_uri(name="Owner", issuer_name="Second Brain")
    expires = store.clock() + 600
    segno.make(uri, micro=False).terminal(compact=True)
    print("Отсканируйте QR в Google Authenticator и подтвердите за 10 минут.")
    old = None
    if rotating:
        old = Credentials(
            login=previous_login, password=previous_passphrase, pin=previous_pin,
            code=getpass("Прежний код приложения или резервный код: "),
        )
    data = Credentials(login=login, password=passphrase, pin=pin, code=getpass("Новый код: "))
    codes = store.enroll(seed, data, expires, old)
    print("Сохраните восемь одноразовых кодов. Повторный показ недоступен.")
    print("\n".join(codes))


def serve(store: Store) -> None:
    store.configured()
    journal = configured_journal()
    if journal is None:
        raise ValueError("Revocation journal required")
    dist = Path(__file__).parent / "dist"
    if dist.is_dir() or os.environ.get("SB_PORTAL_FULL") == "1":
        from second_brain.app import create_default_app

        from .full import FullClient

        full = FullClient(create_default_app(), dist)
        app = Portal(store, None, os.environ["SB_PORTAL_HOST"], os.environ["SB_PORTAL_SOURCE_HEADER"], full=full)
        return listen(app)
    url = location("SB_PORTAL_DATABASE_FILE").read_text(encoding="utf-8").strip()
    settings = Settings(url, revocations=journal, personal_bot=BotConfig.from_env())
    writer = None
    if os.environ.get("SB_PORTAL_ACTION_DATABASE_FILE"):
        action_url = location("SB_PORTAL_ACTION_DATABASE_FILE").read_text(encoding="utf-8").strip()
        writer = Reader(Settings(action_url, revocations=journal), read_only=False)
    app = Portal(
        store, Reader(settings),
        os.environ["SB_PORTAL_HOST"], os.environ["SB_PORTAL_SOURCE_HEADER"],
        assets=Path(__file__).parent / "web",
        writer=writer,
    )
    listen(app)


def listen(app: Portal) -> None:
    uvicorn.run(
        app, host="127.0.0.1", port=19456, workers=1, interface="asgi3",
        access_log=False, log_level="critical", proxy_headers=False,
        lifespan="off", ws="none", server_header=False, limit_concurrency=32,
        timeout_graceful_shutdown=5,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "enroll", "revoke-all", "serve"))
    action = parser.parse_args().action
    try:
        store = storage(initialize=action == "init")
        if action == "enroll":
            enroll(store)
        elif action == "revoke-all":
            store.revoke_all()
        elif action == "serve":
            serve(store)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - keep credentials out of tracebacks
        raise SystemExit("Операция не завершена. Проверьте настройки и введённые данные.") from None


if __name__ == "__main__":
    main()
