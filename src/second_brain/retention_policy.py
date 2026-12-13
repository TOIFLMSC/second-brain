"""Owner-approved retention rules for stored material and its derivatives."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Duration = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
MaterialKind = Literal["telegram", "manual"]
RetentionUse = Literal["material", "media", "derived", "media_derived", "operations"]
RemovalKind = Literal["edition", "delivery", "album_part", "album_media", "observation", "album_observation"]


@dataclass(frozen=True)
class RemovalKey:
    source_id: UUID
    kind: RemovalKind
    digest: str
    position: int = 0

    def __post_init__(self) -> None:
        if (
            self.kind not in ("edition", "delivery", "album_part", "album_media", "observation", "album_observation")
            or not 0 <= self.position <= 2**63 - 1
            or len(self.digest) != 64 or any(char not in "0123456789abcdef" for char in self.digest)
        ):
            raise ValueError("Invalid retired resource key")

    @classmethod
    def for_value(cls, source_id: UUID, kind: RemovalKind, value: str, position: int = 0) -> "RemovalKey":
        return cls(source_id, kind, sha256(value.encode()).hexdigest(), position)


def rss_content_removal(source_id: UUID, external_key: str, content_digest: str) -> RemovalKey:
    """Keep a content fence that survives restoring a backup with an earlier sequence."""
    return RemovalKey.for_value(source_id, "delivery", f"rss-content:{external_key}:{content_digest}")


@dataclass(frozen=True)
class RemovalReceipt:
    key: RemovalKey
    receipt_id: UUID
    epoch: int
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.epoch < 1 or self.observed_at.utcoffset() is None:
            raise ValueError("Invalid retention removal receipt")


class RetentionRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    telegram_text_seconds: Duration
    manual_capture_seconds: Duration
    media_seconds: Duration
    derived_seconds: Duration
    operational_seconds: Duration

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    def duration(self, kind: MaterialKind, use: RetentionUse) -> int:
        original = self.telegram_text_seconds if kind == "telegram" else self.manual_capture_seconds
        if use == "media":
            return min(original, self.media_seconds)
        if use == "derived":
            return min(original, self.derived_seconds)
        if use == "media_derived":
            return min(original, self.media_seconds, self.derived_seconds)
        if use == "operations":
            return self.operational_seconds
        return original


class RetentionConflict(ValueError):
    """The supplied version is no longer the current retention version."""


@dataclass(frozen=True)
class RetentionApproval:
    receipt_id: UUID
    epoch: int
    version: int
    approved_at: datetime
    rules: RetentionRules

    def __post_init__(self) -> None:
        if self.epoch < 1 or self.version < 1 or self.approved_at.utcoffset() is None:
            raise ValueError("Invalid retention approval")


def deadline(
    approvals: tuple[RetentionApproval, ...], observed_at: datetime, kind: MaterialKind, use: RetentionUse,
) -> datetime | None:
    if not approvals:
        return None
    # Each policy governs observations from its lifetime and can shorten the
    # remaining lifetime of earlier observations. A later policy cannot extend them.
    applicable = [entry for entry, next_entry in pairwise(approvals) if observed_at < next_entry.approved_at]
    applicable.append(approvals[-1])
    seconds = min(entry.rules.duration(kind, use) for entry in applicable)
    return observed_at + timedelta(seconds=seconds)


def expired(
    approvals: tuple[RetentionApproval, ...], observed_at: datetime, kind: MaterialKind, use: RetentionUse,
    *, now: datetime,
) -> bool:
    until = deadline(approvals, observed_at, kind, use)
    return until is not None and until <= now
