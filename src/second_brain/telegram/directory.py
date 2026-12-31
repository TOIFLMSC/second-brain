"""Trusted metadata and range evidence supplied by the Telegram adapter."""

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from second_brain.policy import AccessMode
from second_brain.telegram.album import AlbumProbe
from second_brain.telegram.normalize import Peer, Role, SourceRule, Update, peer_stop_reason
from second_brain.telegram.reader import ReadBatch

MAX_TOPIC_ID = 2**31 - 1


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
    start_after: int | None = None


def access_reason(rule: SourceRule, kind: str, found: ResolvedSource) -> str | None:
    reason = peer_stop_reason(rule, found.peer)
    if reason not in (None, "paused"):
        return reason
    if found.peer.kind != kind:
        return "peer_mismatch"
    if rule.topic_id is not None and rule.topic_id not in {topic.id for topic in found.topics}:
        return "topic_unavailable"
    if rule.role not in found.roles or rule.role is Role.COLLECTION and (
        rule.owner_id != found.owner_id or rule.allowed_authors - {item.id for item in found.authors}
    ):
        return "scope_unavailable"
    return None


class DirectoryError(Exception):
    def __init__(
        self, reason: Literal[
            "not_public", "session_expired", "rate_limited", "unavailable", "scope_unavailable", "address_reassigned",
            "copy_restricted", "message_copy_restricted", "topic_unavailable",
        ], *, deletions: tuple[Update, ...] = (),
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.deletions = deletions


class SourceDirectory(Protocol):
    def resolve(self, username: str, *, topic_id: int | None = None) -> ResolvedSource:
        """Resolve public metadata without joining, downloading, or reading posts."""

    def reconcile(
        self, rule: SourceRule, peer: Peer, generation: int, after: int | None, *,
        mode: AccessMode = AccessMode.REFERENCE,
    ) -> ReadBatch:
        """Return updates and a verified range, with a starting position for a new scope."""


@runtime_checkable
class AlbumDirectory(Protocol):
    def confirm_album(
        self, rule: SourceRule, peer: Peer, probe: AlbumProbe, *, mode: AccessMode,
    ) -> tuple[Update, ...] | None:
        """Rehydrate a proven roster at the saved transport position."""


@runtime_checkable
class RegisteredDirectory(Protocol):
    def resolve(self, username: str, *, topic_id: int | None = None) -> ResolvedSource:
        """Resolve public metadata in the dedicated reader process."""

    def reconcile_registered(self, workspace_id: UUID, source_id: UUID, generation: int) -> dict:
        """Load the authorized scope in the dedicated reader and reconcile it there."""
