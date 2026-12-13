"""Read the owner's private approval for a single Telegram pilot scope."""

import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from second_brain.retention import unique_policy_fields
from second_brain.telegram.bot_config import MAX_TELEGRAM_ID
from second_brain.telegram.models import TelegramBinding

MAX_SELECTION_BYTES = 8192
MAX_APPROVAL_BYTES = 16384
PositiveInt = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
PeerId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
TelegramId = Annotated[int, Field(strict=True, gt=0, le=MAX_TELEGRAM_ID)]
LocalReference = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=400, pattern=r"^[^\x00-\x1f\x7f]+$",
)]


def iso_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise PydanticCustomError("pilot_timestamp", "An ISO 8601 timestamp with an offset is required")
    return datetime.fromisoformat(value)


PilotTimestamp = Annotated[AwareDatetime, BeforeValidator(iso_timestamp)]


class PilotAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workspace_id: UUID
    source_id: UUID
    policy_ref: UUID
    generation: PeerId
    peer_id: PeerId


class PilotSelection(PilotAddress):
    bot_id: TelegramId
    owner_user_id: TelegramId
    chat_id: TelegramId
    link_id: UUID


class WebPilotSelection(PilotAddress):
    mode: Literal["web"]


type PilotTarget = PilotSelection | WebPilotSelection


class PilotSourceScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    username: str = Field(pattern=r"^[a-z0-9_]{1,32}$")
    peer_kind: Literal["channel", "supergroup"]
    role: Literal["collection", "editorial", "feed"]
    topic_id: PeerId | None
    owner_id: PeerId | None
    allowed_authors: tuple[PeerId, ...]
    since: PilotTimestamp
    grant_starts_at: PilotTimestamp
    grant_expires_at: PilotTimestamp

    @field_validator("allowed_authors")
    @classmethod
    def sorted_authors(cls, authors: tuple[int, ...]) -> tuple[int, ...]:
        return tuple(sorted(set(authors)))


class PrivatePilotSourceScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    username: None
    peer_kind: Literal["supergroup"]
    role: Literal["collection"]
    topic_id: PositiveInt
    grant_starts_at: PilotTimestamp
    grant_expires_at: PilotTimestamp


class PilotBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Literal["openai"]
    model: str = Field(min_length=1, max_length=120)
    daily_token_limit: PositiveInt
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    daily_minor_units: PositiveInt
    accounting_reference: LocalReference


class PilotApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    selection: PilotTarget
    journal_id: UUID
    source_scope: PilotSourceScope | PrivatePilotSourceScope
    reader_user_id: TelegramId
    message_ids: tuple[PositiveInt, ...] = Field(min_length=1)
    consent_reference: LocalReference
    project_id: UUID
    project_revision: PositiveInt
    project_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    retention_version: PeerId
    retention_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    sweep_interval_seconds: int = Field(strict=True, gt=0, le=86400)
    encrypted_storage_reference: LocalReference | None = Field(default=None, exclude_if=lambda value: value is None)
    local_storage_reference: LocalReference | None = Field(default=None, exclude_if=lambda value: value is None)
    budget: PilotBudget | None = Field(default=None, exclude_if=lambda value: value is None)
    approved_at: PilotTimestamp
    expires_at: PilotTimestamp
    grouping_only: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)

    @field_validator("message_ids")
    @classmethod
    def unique_message_ids(cls, values: tuple[int, ...]) -> tuple[int, ...]:
        if len(set(values)) != len(values):
            raise ValueError("Duplicate approved message")
        return tuple(sorted(values))

    @model_validator(mode="after")
    def bound_private_batch(self) -> "PilotApproval":
        if isinstance(self.selection, WebPilotSelection) and not isinstance(self.source_scope, PrivatePilotSourceScope):
            raise PydanticCustomError("web_pilot_topic", "The Web-only pilot requires an exact private topic")
        if isinstance(self.source_scope, PrivatePilotSourceScope) and len(self.message_ids) > 100:
            raise ValueError("A private pilot can approve up to 100 exact messages")
        if self.local_storage_reference is not None:
            if self.encrypted_storage_reference is not None or not isinstance(self.selection, WebPilotSelection):
                raise ValueError("Use one documented storage location for the Web-only pilot")
        elif self.encrypted_storage_reference is None:
            raise ValueError("Record the approved pilot storage location")
        if self.grouping_only:
            if self.local_storage_reference is None or self.budget is not None:
                raise ValueError("Grouping-only approval requires local Web storage and no hosted budget")
        elif self.budget is None:
            raise ValueError("Record the approved hosted budget")
        return self

    @property
    def hosted_budget(self) -> PilotBudget:
        if self.grouping_only or self.budget is None:
            raise ValueError("This approval does not authorize hosted analysis")
        return self.budget

    def current(self, selection: PilotTarget, journal_id: UUID, now: datetime) -> bool:
        return (
            self.selection == selection and self.journal_id == journal_id
            and self.approved_at <= now < self.expires_at <= self.source_scope.grant_expires_at
        )

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


def read_selection(path: Path) -> PilotTarget:
    return TypeAdapter[PilotTarget](PilotTarget).validate_python(read_document(path, MAX_SELECTION_BYTES))


def read_approval(path: Path) -> PilotApproval:
    return PilotApproval.model_validate(read_document(path, MAX_APPROVAL_BYTES))


def source_scope(binding: TelegramBinding, starts_at: datetime, expires_at: datetime) -> PilotSourceScope:
    if binding.username is None:
        raise ValueError("This approval requires a public Telegram source")
    return PilotSourceScope.model_validate({
        "username": binding.username.lower(), "peer_kind": binding.peer_kind, "role": binding.role,
        "topic_id": binding.topic_id, "owner_id": binding.owner_id,
        "allowed_authors": tuple(binding.allowed_authors), "since": binding.since,
        "grant_starts_at": starts_at, "grant_expires_at": expires_at,
    })


def private_origin(peer_id: int, topic_id: int, message_id: int) -> str:
    return f"https://t.me/c/{peer_id}/{topic_id}/{message_id}"


def read_document(path: Path, limit: int) -> object:
    with path.open("rb") as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Oversized pilot configuration")
    try:
        return json.loads(body, object_pairs_hook=unique_policy_fields)
    except RecursionError:
        raise ValueError("Invalid pilot configuration structure") from None
