import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy.engine import URL, make_url

from second_brain.revocation_journal import JournalConfig
from second_brain.telegram.bot_config import BotConfig

if TYPE_CHECKING:
    from second_brain.codex_projects import CodexDiscovery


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
        not isinstance(options, str)
        or not re.fullmatch(r"-csearch_path=test_[0-9a-f]{32}", options)
    ):
        raise ValueError("Unexpected database connection options")
    return url


def configured_journal() -> JournalConfig | None:
    journal_path = os.environ.get("SECOND_BRAIN_REVOCATION_JOURNAL")
    journal_id = os.environ.get("SECOND_BRAIN_REVOCATION_JOURNAL_ID")
    epoch = int(os.environ.get("SECOND_BRAIN_REVOCATION_MINIMUM_EPOCH") or "0")
    if bool(journal_path) != bool(journal_id) or epoch < 0:
        raise ValueError("Invalid revocation journal configuration")
    return (
        JournalConfig(Path(journal_path), UUID(journal_id), epoch)
        if journal_path and journal_id
        else None
    )


@dataclass(frozen=True)
class Settings:
    database_url: str
    bootstrap_token: str | None = None
    secure_cookies: bool = False
    revocations: JournalConfig | None = None
    synthetic_proposals: bool = False
    ocr_executable: Path | None = None
    telegram_photo_sources: frozenset[UUID] = frozenset()
    telegram_pdf_sources: frozenset[UUID] = frozenset()
    telegram_pdf_ocr_sources: frozenset[UUID] = frozenset()
    personal_bot: BotConfig | None = None
    pilot_web_directory: Path | None = None
    pilot_web_backup_key: Path | None = None
    codex_discovery: "CodexDiscovery | None" = None
    dot_token_digest: str | None = None

    def __post_init__(self) -> None:
        local_database_url(self.database_url)
        if self.bootstrap_token is not None and not 32 <= len(self.bootstrap_token) <= 256:
            raise ValueError("The optional bootstrap token must have 32 to 256 characters")
        if self.dot_token_digest is not None and (len(self.dot_token_digest) != 64
                or any(c not in "0123456789abcdef" for c in self.dot_token_digest)):
            raise ValueError("Dot access requires a SHA-256 token digest")
        if not self.telegram_pdf_ocr_sources <= self.telegram_pdf_sources:
            raise ValueError("Native PDF OCR sources require local PDF access")
        if self.telegram_pdf_ocr_sources and self.ocr_executable is None:
            raise ValueError("Native PDF OCR requires the local OCR executable")

    @classmethod
    def from_env(cls) -> "Settings":
        database_url = os.environ.get("SECOND_BRAIN_DATABASE_URL")
        if not database_url:
            raise RuntimeError("SECOND_BRAIN_DATABASE_URL is required")
        setup_key = os.environ.get("SECOND_BRAIN_BOOTSTRAP_TOKEN") or None
        ocr_executable = os.environ.get("SECOND_BRAIN_OCR_EXECUTABLE") or None
        raw_photo_sources = os.environ.get("SECOND_BRAIN_TELEGRAM_PHOTO_SOURCES", "")
        raw_pdf_sources = os.environ.get("SECOND_BRAIN_TELEGRAM_PDF_SOURCES", "")
        raw_pdf_ocr_sources = os.environ.get("SECOND_BRAIN_TELEGRAM_PDF_OCR_SOURCES", "")
        pilot_directory = os.environ.get("SECOND_BRAIN_PILOT_WEB_DIRECTORY")
        pilot_backup_key = os.environ.get("SECOND_BRAIN_PILOT_WEB_BACKUP_KEY_FILE")
        return cls(
            database_url,
            setup_key,
            os.environ.get("SECOND_BRAIN_SECURE_COOKIES") == "1",
            configured_journal(),
            os.environ.get("SECOND_BRAIN_ENABLE_SYNTHETIC_PROPOSALS") == "1",
            Path(ocr_executable) if ocr_executable else None,
            frozenset(UUID(value.strip()) for value in raw_photo_sources.split(",") if value.strip()),
            frozenset(UUID(value.strip()) for value in raw_pdf_sources.split(",") if value.strip()),
            frozenset(UUID(value.strip()) for value in raw_pdf_ocr_sources.split(",") if value.strip()),
            pilot_web_directory=Path(pilot_directory) if pilot_directory else None,
            pilot_web_backup_key=Path(pilot_backup_key) if pilot_backup_key else None,
            dot_token_digest=os.environ.get("SECOND_BRAIN_DOT_TOKEN_DIGEST") or None,
        )
