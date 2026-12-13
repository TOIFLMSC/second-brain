"""Local revocation receipts kept independently from the application database."""

import os
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from hashlib import sha256
from itertools import pairwise
from json import dumps, loads
from pathlib import Path
from uuid import UUID, uuid4

from second_brain.retention_policy import (
    RemovalKey,
    RemovalReceipt,
    RetentionApproval,
    RetentionConflict,
    RetentionRules,
)


class JournalUnavailable(RuntimeError):
    """The configured journal cannot prove its identity or expected epoch."""


@dataclass(frozen=True)
class Tombstone:
    source_id: UUID
    receipt_id: UUID
    epoch: int
    revoked_at: datetime
    source_scope_id: UUID | None = None


@dataclass(frozen=True)
class PublicationDeletion:
    peer_kind: str
    peer_id: int
    message_id: int
    grouped_ids: tuple[int, ...]
    receipt_id: UUID
    epoch: int
    revoked_at: datetime
    standalone: bool = False

    def __post_init__(self) -> None:
        if (
            self.peer_kind not in ("channel", "supergroup")
            or not 1 <= self.peer_id <= 2**63 - 1
            or not 1 <= self.message_id <= 2**63 - 1
            or self.grouped_ids != tuple(sorted(set(self.grouped_ids)))
            or self.standalone and self.grouped_ids
            or any(type(group) is not int or not -(2**63) <= group <= 2**63 - 1 for group in self.grouped_ids)
            or self.revoked_at.utcoffset() is None
        ):
            raise ValueError("Invalid publication deletion")


@dataclass(frozen=True)
class JournalSnapshot:
    epoch: int
    entries: tuple[Tombstone, ...]
    scope_denials: frozenset[UUID] = frozenset()
    deletions: tuple[PublicationDeletion, ...] = ()
    document_denials: frozenset[tuple[UUID, UUID]] = frozenset()
    album_denials: frozenset[tuple[str, int, int]] = frozenset()
    retention: tuple[RetentionApproval, ...] = ()
    removals: tuple[RemovalReceipt, ...] = ()

    @cached_property
    def removed(self) -> frozenset[RemovalKey]:
        return frozenset(receipt.key for receipt in self.removals)

    @cached_property
    def observation_ages(self) -> dict[RemovalKey, datetime]:
        return {
            entry.key: entry.observed_at for entry in self.removals
            if entry.key.kind in ("observation", "album_observation")
        }

    @cached_property
    def removal_bounds(self) -> dict[tuple[UUID, str, str], int]:
        bounds: dict[tuple[UUID, str, str], int] = {}
        for receipt in self.removals:
            key = receipt.key
            identity = key.source_id, key.kind, key.digest
            bounds[identity] = max(bounds.get(identity, 0), key.position)
        return bounds

    def removals_digest(self, epoch: int) -> str:
        rows = [
            (entry.epoch, entry.receipt_id.hex, entry.key.source_id.hex, entry.key.kind, entry.key.digest,
             entry.key.position, entry.observed_at.isoformat())
            for entry in self.removals if entry.epoch <= epoch
        ]
        return sha256(dumps(rows, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class JournalConfig:
    path: Path
    journal_id: UUID
    minimum_epoch: int = 0

    def open(self, workspace_id: UUID) -> "Journal":
        return Journal(self.path, workspace_id, self.journal_id)


@dataclass(frozen=True)
class Journal:
    path: Path
    workspace_id: UUID
    journal_id: UUID

    @classmethod
    def initialize(cls, path: Path, workspace_id: UUID) -> "Journal":
        """Create a journal explicitly, without replacing an existing file."""
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        journal = cls(path.resolve(), workspace_id, uuid4())
        try:
            with closing(journal._connect(writable=True)) as conn, conn:
                conn.executescript(
                    """
                    BEGIN IMMEDIATE;
                    CREATE TABLE identity (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        workspace_id TEXT NOT NULL,
                        journal_id TEXT NOT NULL,
                        epoch INTEGER NOT NULL CHECK (epoch >= 0)
                    );
                    CREATE TABLE tombstones (
                        epoch INTEGER PRIMARY KEY CHECK (epoch > 0),
                        source_id TEXT NOT NULL UNIQUE,
                        receipt_id TEXT NOT NULL UNIQUE,
                        revoked_at TEXT NOT NULL,
                        source_scope_id TEXT
                    );
                    CREATE TRIGGER tombstones_no_update BEFORE UPDATE ON tombstones
                    BEGIN SELECT RAISE(ABORT, 'revocation entries are immutable'); END;
                    CREATE TRIGGER tombstones_no_delete BEFORE DELETE ON tombstones
                    BEGIN SELECT RAISE(ABORT, 'revocation entries are immutable'); END;
                    """
                )
                conn.execute(
                    "INSERT INTO identity VALUES (1, ?, ?, 0)",
                    (workspace_id.hex, journal.journal_id.hex),
                )
        except sqlite3.Error:
            raise JournalUnavailable("Could not initialize the revocation journal") from None
        return journal

    def _connect(self, *, writable: bool) -> sqlite3.Connection:
        mode = "rw" if writable else "ro"
        conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=5)
        if writable:
            try:
                conn.execute("PRAGMA synchronous=FULL")
            except BaseException:
                conn.close()
                raise
        return conn

    def _epoch(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT workspace_id, journal_id, epoch FROM identity WHERE singleton = 1"
        ).fetchone()
        if row is None or row[:2] != (self.workspace_id.hex, self.journal_id.hex):
            raise JournalUnavailable("Revocation journal identity does not match")
        epoch = row[2]
        entries = "SELECT epoch, receipt_id FROM tombstones"
        if self._has_deletions(conn):
            entries += " UNION ALL SELECT epoch, receipt_id FROM publication_deletions"
        if self._has_retention(conn):
            entries += " UNION ALL SELECT epoch, receipt_id FROM retention_approvals"
        if self._has_removals(conn):
            entries += " UNION ALL SELECT epoch, receipt_id FROM retention_removals"
        count, epochs, receipts, newest = conn.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT epoch), COUNT(DISTINCT receipt_id), MAX(epoch) FROM ({entries})"
        ).fetchone()
        if epoch != count or count != epochs or count != receipts or epoch != (newest or 0):
            raise JournalUnavailable("Revocation journal has an incomplete history")
        return int(epoch)

    def snapshot(self, *, minimum_epoch: int = 0) -> JournalSnapshot:
        try:
            with closing(self._connect(writable=False)) as conn, conn:
                conn.execute("BEGIN")
                epoch = self._epoch(conn)
                if epoch < minimum_epoch:
                    raise JournalUnavailable("Revocation journal is older than the expected epoch")
                scope = "source_scope_id" if self._has_scope_ids(conn) else "NULL"
                rows = conn.execute(f"SELECT epoch, source_id, receipt_id, revoked_at, {scope} "
                                    "FROM tombstones ORDER BY epoch")
                entries = tuple(self._entry(row) for row in rows)
                deletions = tuple(self._deletion(row) for row in conn.execute(
                    "SELECT peer_kind, peer_id, message_id, grouped_ids, receipt_id, epoch, revoked_at, standalone "
                    "FROM publication_deletions ORDER BY epoch"
                )) if self._has_deletions(conn) else ()
                retention = self._retention_approvals(conn)
                removals = self._retention_removals(conn)
                return JournalSnapshot(epoch, entries, deletions=deletions, retention=retention, removals=removals)
        except (sqlite3.Error, ValueError, TypeError):
            raise JournalUnavailable("Revocation journal could not be read") from None

    @contextmanager
    def guard_epoch(self, expected: int) -> Iterator[None]:
        """Prevent an independent deletion from crossing a bounded outbound operation."""
        try:
            conn = self._connect(writable=True)
        except sqlite3.Error:
            raise JournalUnavailable("Revocation journal could not be locked") from None
        with closing(conn):
            try:
                conn.execute("BEGIN IMMEDIATE")
                if self._epoch(conn) != expected:
                    raise JournalUnavailable("Revocation journal advanced before delivery")
            except sqlite3.Error:
                raise JournalUnavailable("Revocation journal could not be locked") from None
            yield

    def record(
        self, source_id: UUID, *, now: datetime, source_scope_id: UUID | None = None,
    ) -> Tombstone:
        if now.utcoffset() is None:
            raise ValueError("A timezone-aware revocation time is required")
        try:
            with closing(self._connect(writable=True)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                epoch = self._epoch(conn)
                has_scope_ids = self._has_scope_ids(conn)
                if source_scope_id is not None and not has_scope_ids:
                    conn.execute("ALTER TABLE tombstones ADD COLUMN source_scope_id TEXT")
                    has_scope_ids = True
                scope = "source_scope_id" if has_scope_ids else "NULL"
                current = conn.execute(
                    f"SELECT epoch, source_id, receipt_id, revoked_at, {scope} FROM tombstones WHERE source_id = ?",
                    (source_id.hex,),
                ).fetchone()
                if current is not None:
                    return self._entry(current)
                entry = Tombstone(source_id, uuid4(), epoch + 1, now.astimezone(UTC), source_scope_id)
                values = (entry.epoch, entry.source_id.hex, entry.receipt_id.hex, entry.revoked_at.isoformat())
                columns, placeholders = "epoch, source_id, receipt_id, revoked_at", "?, ?, ?, ?"
                if source_scope_id is not None:
                    columns += ", source_scope_id"
                    placeholders += ", ?"
                conn.execute(
                    f"INSERT INTO tombstones ({columns}) VALUES ({placeholders})",
                    (*values, source_scope_id.hex) if source_scope_id else values,
                )
                conn.execute("UPDATE identity SET epoch = ? WHERE singleton = 1", (entry.epoch,))
                return entry
        except (sqlite3.Error, ValueError):
            raise JournalUnavailable("Revocation journal could not record the receipt") from None

    @staticmethod
    def _has_scope_ids(conn: sqlite3.Connection) -> bool:
        return any(column[1] == "source_scope_id" for column in conn.execute("PRAGMA table_info(tombstones)"))

    @staticmethod
    def _has_deletions(conn: sqlite3.Connection) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'publication_deletions'").fetchone() is not None

    @staticmethod
    def _has_retention(conn: sqlite3.Connection) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'retention_approvals'").fetchone() is not None

    @classmethod
    def _retention_approvals(cls, conn: sqlite3.Connection) -> tuple[RetentionApproval, ...]:
        if not cls._has_retention(conn):
            return ()
        approvals = tuple(
            RetentionApproval(UUID(receipt), epoch, version, datetime.fromisoformat(when), RetentionRules.model_validate_json(rules))
            for receipt, epoch, version, when, rules in conn.execute(
                "SELECT receipt_id, epoch, version, approved_at, rules FROM retention_approvals ORDER BY epoch",
            )
        )
        if any(entry.version != index for index, entry in enumerate(approvals, 1)) or any(
            current.approved_at > next_entry.approved_at for current, next_entry in pairwise(approvals)
        ):
            raise JournalUnavailable("Retention approvals are out of sequence")
        return approvals

    def approve_retention(
        self, rules: RetentionRules, *, expected_version: int, now: datetime | None = None,
    ) -> RetentionApproval:
        if expected_version < 0 or (now is not None and now.utcoffset() is None):
            raise ValueError("A version and a timezone-aware approval time are required")
        try:
            with closing(self._connect(writable=True)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                now = datetime.now(UTC) if now is None else now
                epoch = self._epoch(conn)
                if not self._has_retention(conn):
                    conn.execute("""
                        CREATE TABLE retention_approvals (
                            epoch INTEGER PRIMARY KEY CHECK (epoch > 0),
                            receipt_id TEXT NOT NULL UNIQUE,
                            version INTEGER NOT NULL UNIQUE CHECK (version > 0),
                            approved_at TEXT NOT NULL,
                            rules TEXT NOT NULL
                        )
                    """)
                    conn.execute("""
                        CREATE TRIGGER retention_no_update BEFORE UPDATE ON retention_approvals
                        BEGIN SELECT RAISE(ABORT, 'retention approvals are immutable'); END
                    """)
                    conn.execute("""
                        CREATE TRIGGER retention_no_delete BEFORE DELETE ON retention_approvals
                        BEGIN SELECT RAISE(ABORT, 'retention approvals are immutable'); END
                    """)
                approvals = self._retention_approvals(conn)
                latest = approvals[-1] if approvals else None
                version = latest.version if latest is not None else 0
                if latest is not None and rules == latest.rules and expected_version in (version, version - 1):
                    return latest
                if expected_version != version or (latest is not None and now < latest.approved_at):
                    raise RetentionConflict("Retention approval requires the current version and time")
                entry = RetentionApproval(uuid4(), epoch + 1, version + 1, now.astimezone(UTC), rules)
                conn.execute(
                    "INSERT INTO retention_approvals VALUES (?, ?, ?, ?, ?)",
                    (entry.epoch, entry.receipt_id.hex, entry.version, entry.approved_at.isoformat(), rules.model_dump_json()),
                )
                conn.execute("UPDATE identity SET epoch = ? WHERE singleton = 1", (entry.epoch,))
                return entry
        except RetentionConflict:
            raise
        except (sqlite3.Error, ValueError, TypeError):
            raise JournalUnavailable("Revocation journal could not record the retention approval") from None

    @staticmethod
    def _has_removals(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'retention_removals'",
        ).fetchone() is not None

    @classmethod
    def _retention_removals(cls, conn: sqlite3.Connection) -> tuple[RemovalReceipt, ...]:
        if not cls._has_removals(conn):
            return ()
        return tuple(
            RemovalReceipt(
                RemovalKey(UUID(source), kind, digest, position), UUID(receipt), epoch, datetime.fromisoformat(observed),
            )
            for epoch, receipt, source, kind, digest, position, observed in conn.execute(
                "SELECT epoch, receipt_id, source_id, kind, resource_digest, position, observed_at "
                "FROM retention_removals ORDER BY epoch",
            )
        )

    def record_removals(self, removals: Mapping[RemovalKey, datetime], *, minimum_epoch: int) -> None:
        if not removals:
            return
        try:
            with closing(self._connect(writable=True)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                epoch = self._epoch(conn)
                if epoch < minimum_epoch:
                    raise JournalUnavailable("Revocation journal is older than the expected epoch")
                if not self._has_removals(conn):
                    conn.execute("""
                        CREATE TABLE retention_removals (
                            epoch INTEGER PRIMARY KEY CHECK (epoch > 0),
                            receipt_id TEXT NOT NULL UNIQUE,
                            source_id TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            resource_digest TEXT NOT NULL,
                            position INTEGER NOT NULL,
                            observed_at TEXT NOT NULL,
                            UNIQUE (source_id, kind, resource_digest, position)
                        )
                    """)
                    conn.execute("""
                        CREATE TRIGGER removal_no_update BEFORE UPDATE ON retention_removals
                        BEGIN SELECT RAISE(ABORT, 'retention removals are immutable'); END
                    """)
                    conn.execute("""
                        CREATE TRIGGER removal_no_delete BEFORE DELETE ON retention_removals
                        BEGIN SELECT RAISE(ABORT, 'retention removals are immutable'); END
                    """)
                for key, observed in removals.items():
                    if observed.utcoffset() is None:
                        raise ValueError("A timezone-aware observation time is required")
                    result = conn.execute(
                        "INSERT INTO retention_removals VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (source_id, kind, resource_digest, position) DO NOTHING",
                        (epoch + 1, uuid4().hex, key.source_id.hex, key.kind, key.digest,
                         key.position, observed.astimezone(UTC).isoformat()),
                    )
                    epoch += result.rowcount
                conn.execute("UPDATE identity SET epoch = ? WHERE singleton = 1", (epoch,))
        except (sqlite3.Error, ValueError, TypeError):
            raise JournalUnavailable("Revocation journal could not record retention removals") from None

    def record_publication(
        self, peer_kind: str, peer_id: int, message_id: int, grouped_ids: tuple[int, ...], *,
        now: datetime, standalone: bool = False,
    ) -> PublicationDeletion:
        try:
            with closing(self._connect(writable=True)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                epoch = self._epoch(conn)
                if not self._has_deletions(conn):
                    conn.execute("""
                        CREATE TABLE publication_deletions (
                            epoch INTEGER PRIMARY KEY CHECK (epoch > 0), receipt_id TEXT NOT NULL UNIQUE,
                            peer_kind TEXT NOT NULL CHECK (peer_kind IN ('channel', 'supergroup')),
                            peer_id INTEGER NOT NULL CHECK (peer_id > 0),
                            message_id INTEGER NOT NULL CHECK (message_id > 0),
                            grouped_ids TEXT NOT NULL, revoked_at TEXT NOT NULL,
                            standalone INTEGER NOT NULL CHECK (standalone IN (0, 1))
                        )
                    """)
                    conn.execute("""
                        CREATE TRIGGER publication_deletions_no_update BEFORE UPDATE ON publication_deletions
                        BEGIN SELECT RAISE(ABORT, 'revocation entries are immutable'); END
                    """)
                    conn.execute("""
                        CREATE TRIGGER publication_deletions_no_delete BEFORE DELETE ON publication_deletions
                        BEGIN SELECT RAISE(ABORT, 'revocation entries are immutable'); END
                    """)
                    conn.execute("""
                        CREATE INDEX publication_deletions_identity
                        ON publication_deletions(peer_kind, peer_id, message_id, epoch)
                    """)
                current = conn.execute(
                    "SELECT peer_kind, peer_id, message_id, grouped_ids, receipt_id, epoch, revoked_at, standalone "
                    "FROM publication_deletions WHERE peer_kind = ? AND peer_id = ? AND message_id = ? "
                    "ORDER BY epoch DESC LIMIT 1",
                    (peer_kind, peer_id, message_id),
                ).fetchone()
                previous = self._deletion(current) if current is not None else None
                if previous is not None:
                    grouped_ids = () if previous.standalone else tuple(sorted(set(previous.grouped_ids) | set(grouped_ids)))
                    standalone = not grouped_ids and (previous.standalone or standalone)
                    if previous.grouped_ids == grouped_ids and previous.standalone == standalone:
                        return previous
                standalone = standalone and not grouped_ids
                entry = PublicationDeletion(peer_kind, peer_id, message_id, grouped_ids, uuid4(), epoch + 1, now, standalone)
                conn.execute("""
                    INSERT INTO publication_deletions
                    (peer_kind, peer_id, message_id, grouped_ids, receipt_id, epoch, revoked_at, standalone)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (peer_kind, peer_id, message_id, dumps(grouped_ids), entry.receipt_id.hex,
                       entry.epoch, now.astimezone(UTC).isoformat(), standalone))
                conn.execute("UPDATE identity SET epoch = ? WHERE singleton = 1", (entry.epoch,))
                return entry
        except (sqlite3.Error, ValueError, TypeError):
            raise JournalUnavailable("Revocation journal could not record the publication deletion") from None

    @staticmethod
    def _deletion(row: tuple[str, int, int, str, str, int, str, int]) -> PublicationDeletion:
        kind, peer, message, groups, receipt, epoch, when, standalone = row
        grouped_ids = loads(groups)
        if not isinstance(grouped_ids, list):
            raise TypeError("Invalid publication group list")
        return PublicationDeletion(
            kind, peer, message, tuple(grouped_ids), UUID(receipt), epoch, datetime.fromisoformat(when), bool(standalone),
        )

    @staticmethod
    def _entry(row: tuple[int, str, str, str, str | None]) -> Tombstone:
        epoch, source, receipt, when, scope_id = row
        revoked_at = datetime.fromisoformat(when)
        if revoked_at.utcoffset() is None:
            raise ValueError("Invalid revocation timestamp")
        return Tombstone(UUID(source), UUID(receipt), epoch, revoked_at.astimezone(UTC), UUID(scope_id) if scope_id else None)
