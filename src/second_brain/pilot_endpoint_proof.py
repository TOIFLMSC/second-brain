"""Bind endpoint verification to the exact approved local configuration."""

import hmac
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from telethon.sessions import StringSession

from second_brain.analysis.provider import OpenAIProvider
from second_brain.pilot_approval import PilotApproval, PrivatePilotSourceScope
from second_brain.telegram.bot_config import BotConfig, matches_bot_credential
from second_brain.telegram.session_file import SessionFile, telegram_api

HEADER = b"second-brain/pilot-endpoint-proof/v1\0"
MAX_BYTES = 4096


@dataclass(frozen=True)
class EndpointCredentials:
    bot: BotConfig
    bot_credential: str = field(repr=False)
    reader_api_id: int
    reader_api_hash: str = field(repr=False)
    reader_session: str = field(repr=False)
    private_invite: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, bot: BotConfig, bot_credential: str, approval: PilotApproval | None = None) -> "EndpointCredentials":
        if not matches_bot_credential(bot, bot_credential):
            raise ValueError("Invalid pilot bot credential")
        session = SessionFile.from_env().read()
        if StringSession(session).auth_key is None:
            raise ValueError("The pilot requires an authorized Telegram session")
        api_id, api_hash = telegram_api()
        private_invite = None
        if approval is not None and isinstance(approval.source_scope, PrivatePilotSourceScope):
            path = Path(os.environ.get("SECOND_BRAIN_PILOT_PRIVATE_LOCATOR_FILE", ""))
            if not path.is_absolute():
                raise ValueError("An absolute private pilot locator path is required")
            with path.open("rb") as locator:
                value = locator.read(257)
            if not value or len(value) > 256 or not value.isascii():
                raise ValueError("Invalid private pilot locator")
            private_invite = value.decode("ascii").strip()
        return cls(bot, bot_credential, api_id, api_hash, session, private_invite)

    def digest(self, key: bytes, provider: OpenAIProvider, database_url: str) -> str:
        settings = [
            database_url, self.bot.bot_id, self.bot.username.lower(), self.bot.owner_user_id, self.bot_credential,
            self.reader_api_id, self.reader_api_hash, self.reader_session, provider.model, provider.credential_tag(key),
        ]
        if self.private_invite is not None:
            settings.append(self.private_invite)
        payload = json.dumps(settings, separators=(",", ":")).encode()
        return hmac.digest(key, HEADER + b"credentials\0" + payload, "sha256").hex()


class EndpointProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    credential_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    archive_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    journal_id: UUID
    epoch: int = Field(strict=True, ge=0)
    schema_revision: str = Field(pattern=r"^[a-zA-Z0-9_]{1,32}$")
    response_model: str = Field(min_length=1, max_length=120)
    probe_tokens: int = Field(strict=True, gt=0, le=2**31 - 1)
    completed_at: AwareDatetime

    def matches(
        self, approval: PilotApproval, credential_digest: str, *, archive_digest: str,
        archive_created_at: datetime, epoch: int, schema_revision: str, now: datetime, max_age: timedelta,
    ) -> bool:
        return (
            self.approval_digest == approval.digest and hmac.compare_digest(self.credential_digest, credential_digest)
            and self.archive_digest == archive_digest and self.journal_id == approval.journal_id
            and (self.epoch, self.schema_revision) == (epoch, schema_revision)
            and max(archive_created_at, approval.approved_at) <= self.completed_at <= now < approval.expires_at
            and now < archive_created_at + max_age
        )


def write_endpoint_proof(path: Path, key: bytes, proof: EndpointProof) -> None:
    nonce = os.urandom(12)
    cipher = AESGCM(hmac.digest(key, HEADER + b"proof\0", "sha256"))
    artifact = HEADER + nonce + cipher.encrypt(nonce, proof.model_dump_json().encode(), HEADER)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(artifact)
        stream.flush()
        os.fsync(stream.fileno())


def read_endpoint_proof(path: Path, key: bytes) -> EndpointProof:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        pos = len(HEADER)
        if not data.startswith(HEADER) or not pos + 28 < len(data) <= MAX_BYTES:
            raise ValueError("Invalid endpoint proof format")
        cipher = AESGCM(hmac.digest(key, HEADER + b"proof\0", "sha256"))
        return EndpointProof.model_validate_json(cipher.decrypt(data[pos:pos + 12], data[pos + 12:], HEADER))
    except (OSError, InvalidTag, ValueError):
        raise ValueError("Endpoint proof could not be authenticated") from None
