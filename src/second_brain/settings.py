import os
import re
from dataclasses import dataclass

from sqlalchemy.engine import URL, make_url


def local_database_url(value: str) -> URL:
    url = make_url(value)
    if url.drivername != "postgresql+psycopg" or not url.database:
        raise ValueError("A PostgreSQL database URL using psycopg is required")
    if url.host not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("The local service requires loopback PostgreSQL")
    if set(url.query) - {"connect_timeout", "options"}:
        raise ValueError("Unexpected database connection options")
    options = url.query.get("options")
    if options is not None and (
        not isinstance(options, str) or not re.fullmatch(r"-csearch_path=test_[0-9a-f]{32}", options)
    ):
        raise ValueError("Unexpected database connection options")
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str
    bootstrap_token: str | None = None
    secure_cookies: bool = False

    def __post_init__(self) -> None:
        local_database_url(self.database_url)
        if self.bootstrap_token is not None and not 32 <= len(self.bootstrap_token) <= 256:
            raise ValueError("The optional bootstrap token must have 32 to 256 characters")

    @classmethod
    def from_env(cls) -> "Settings":
        database_url = os.environ.get("SECOND_BRAIN_DATABASE_URL")
        if not database_url:
            raise RuntimeError("SECOND_BRAIN_DATABASE_URL is required")
        setup_key = os.environ.get("SECOND_BRAIN_BOOTSTRAP_TOKEN") or None
        return cls(database_url, setup_key, os.environ.get("SECOND_BRAIN_SECURE_COOKIES") == "1")
