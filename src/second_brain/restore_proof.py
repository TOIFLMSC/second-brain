"""Authenticate the evidence produced by a successful isolated restore."""

import hmac
import os
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

HEADER = b"second-brain/restore-proof/v1\0"
MAX_BYTES = 4096


class RestoreProofError(ValueError):
    """The isolated-restore record cannot be trusted."""


class RestoreProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: UUID
    journal_id: UUID
    archive_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    epoch: int = Field(strict=True, ge=0)
    schema_revision: str = Field(pattern=r"^[a-zA-Z0-9_]{1,32}$")
    completed_at: AwareDatetime


def proof_cipher(key: bytes) -> AESGCM:
    return AESGCM(hmac.digest(key, HEADER, "sha256"))


def write_restore_proof(path: Path, key: bytes, proof: RestoreProof) -> None:
    nonce = os.urandom(12)
    data = HEADER + nonce + proof_cipher(key).encrypt(nonce, proof.model_dump_json().encode(), HEADER)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def read_restore_proof(path: Path, key: bytes) -> RestoreProof:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        pos = len(HEADER)
        if not data.startswith(HEADER) or not pos + 12 < len(data) <= MAX_BYTES:
            raise RestoreProofError("Unknown restore proof format")
        payload = proof_cipher(key).decrypt(data[pos : pos + 12], data[pos + 12 :], HEADER)
        return RestoreProof.model_validate_json(payload)
    except (OSError, InvalidTag, ValueError):
        raise RestoreProofError("Isolated restore proof could not be authenticated") from None
