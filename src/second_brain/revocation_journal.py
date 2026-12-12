"""Local revocation receipts kept independently from the application database."""

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4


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
class JournalSnapshot:
    epoch: int
    entries: tuple[Tombstone, ...]
    scope_denials: frozenset[UUID] = frozenset()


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
        count, newest = conn.execute("SELECT COUNT(*), MAX(epoch) FROM tombstones").fetchone()
        if epoch != count or epoch != (newest or 0):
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
                return JournalSnapshot(epoch, tuple(self._entry(row) for row in rows))
        except (sqlite3.Error, ValueError):
            raise JournalUnavailable("Revocation journal could not be read") from None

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
    def _entry(row: tuple[int, str, str, str, str | None]) -> Tombstone:
        epoch, source, receipt, when, scope_id = row
        revoked_at = datetime.fromisoformat(when)
        if revoked_at.utcoffset() is None:
            raise ValueError("Invalid revocation timestamp")
        return Tombstone(UUID(source), UUID(receipt), epoch, revoked_at.astimezone(UTC), UUID(scope_id) if scope_id else None)
