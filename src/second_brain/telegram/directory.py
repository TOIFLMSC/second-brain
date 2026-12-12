"""Trusted metadata and range evidence supplied by the Telegram adapter."""

from dataclasses import dataclass
from typing import Literal, Protocol

from second_brain.telegram.normalize import Peer, Role, SourceRule
from second_brain.telegram.reader import ReadBatch


@dataclass(frozen=True)
class Choice:
    id: int
    name: str


@dataclass(frozen=True)
class ResolvedSource:
    peer: Peer
    name: str
    roles: tuple[Role, ...]
    owner_id: int | None = None
    topics: tuple[Choice, ...] = ()
    authors: tuple[Choice, ...] = ()


class DirectoryError(Exception):
    def __init__(
        self, reason: Literal["not_public", "session_expired", "rate_limited", "unavailable"]
    ) -> None:
        super().__init__(reason)
        self.reason = reason


class SourceDirectory(Protocol):
    def resolve(self, username: str) -> ResolvedSource:
        """Resolve public metadata without joining, downloading, or reading posts."""

    def reconcile(
        self, rule: SourceRule, peer: Peer, generation: int, after: int | None,
    ) -> ReadBatch:
        """Return updates and a verified range, with a starting position for a new scope."""
