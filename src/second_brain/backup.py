"""Authenticated PostgreSQL backups for local, operator-controlled recovery."""

import json
import os
import re
import struct
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import URL, Connection
from sqlalchemy.orm import Session

from second_brain.db import Owner
from second_brain.restore_proof import RestoreProof, write_restore_proof
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.settings import local_database_url

MAGIC = b"second-brain-pg-1\0"
HEADER_LENGTH = struct.Struct(">I")
PG_OVERRIDES = frozenset(
    {
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGDATABASE",
        "PGUSER",
        "PGPASSWORD",
        "PGPASSFILE",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGOPTIONS",
        "PGCONNECT_TIMEOUT",
        "PGTARGETSESSIONATTRS",
    }
)
PROCESS_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "TEMP",
        "TMP",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
    }
)


class BackupError(RuntimeError):
    """A backup or its staging destination could not be validated."""


@dataclass(frozen=True)
class Manifest:
    workspace_id: UUID
    journal_id: UUID
    epoch: int
    database: str
    created_at: datetime | None = None


def create_key(path: Path) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(AESGCM.generate_key(bit_length=256))
        stream.flush()
        os.fsync(stream.fileno())


def read_key(path: Path) -> bytes:
    with path.open("rb") as stream:
        key = stream.read(33)
    if len(key) != 32:
        raise BackupError("Expected a 32-byte backup key")
    return key


def seal(key: bytes, manifest: Manifest, dump: bytes) -> bytes:
    if manifest.created_at is not None and manifest.created_at.utcoffset() is None:
        raise BackupError("Backup creation time must have a time zone")
    header = json.dumps(
        {
            "workspace_id": manifest.workspace_id.hex,
            "journal_id": manifest.journal_id.hex,
            "epoch": manifest.epoch,
            "database": manifest.database,
            "created_at": manifest.created_at.astimezone(UTC).isoformat() if manifest.created_at is not None else None,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    nonce = os.urandom(12)
    return (
        MAGIC
        + nonce
        + AESGCM(key).encrypt(nonce, HEADER_LENGTH.pack(len(header)) + header + dump, MAGIC)
    )


def unseal(key: bytes, artifact: bytes) -> tuple[Manifest, bytes]:
    offset = len(MAGIC)
    if not artifact.startswith(MAGIC) or len(artifact) <= offset + 12:
        raise BackupError("Unrecognized backup format")
    nonce = artifact[offset : offset + 12]
    try:
        payload = AESGCM(key).decrypt(nonce, artifact[offset + 12 :], MAGIC)
        length = HEADER_LENGTH.unpack_from(payload)[0]
        start = HEADER_LENGTH.size
        end = start + length
        if not (0 < length <= 4096 and end < len(payload)):
            raise ValueError("Invalid manifest length")
        header = json.loads(payload[start:end])
        epoch = header["epoch"]
        database = header["database"]
        if type(epoch) is not int or epoch < 0 or not isinstance(database, str) or not database:
            raise ValueError("Invalid manifest")
        timestamp = header.get("created_at")
        created_at = datetime.fromisoformat(timestamp) if timestamp is not None else None
        if created_at is not None and created_at.utcoffset() is None:
            raise ValueError("Invalid backup creation time")
        manifest = Manifest(UUID(hex=header["workspace_id"]), UUID(hex=header["journal_id"]), epoch, database, created_at)
    except (InvalidTag, TypeError, ValueError, KeyError, AttributeError, RecursionError, struct.error):
        raise BackupError("Backup authentication or metadata validation failed") from None
    return manifest, payload[end:]


def backup_url(value: str) -> URL:
    url = local_database_url(value)
    if (
        url.query.get("options") is not None
        or not url.username
        or not url.database
        or not re.fullmatch(r"[a-zA-Z0-9_]+", url.database)
    ):
        raise BackupError("Backup and restore require an explicit local database and user")
    if any(key.upper() in PG_OVERRIDES for key in os.environ):
        raise BackupError("Unset libpq connection overrides before backup or restore")
    return url.set(port=url.port or 5432)


def pg_env(url: URL) -> dict[str, str]:
    result = {key: value for key, value in os.environ.items() if key.upper() in PROCESS_ENV}
    result.update(
        {
            "PGHOST": url.host or "",
            "PGPORT": str(url.port or 5432),
            "PGUSER": url.username or "",
            "PGDATABASE": url.database or "",
            "PGCONNECT_TIMEOUT": "5",
            "PGCLIENTENCODING": "UTF8",
            "PGPASSFILE": os.devnull,
        }
    )
    if url.password is not None:
        result["PGPASSWORD"] = str(url.password)
    return result


def pg_execute(
    url: URL,
    tool: str,
    args: list[str],
    *,
    bin_dir: Path | None,
    archive: bytes | None = None,
) -> bytes:
    executable = str(bin_dir / tool) if bin_dir is not None else tool
    try:
        result = subprocess.run(
            [executable, "--no-password", *args],
            env=pg_env(url),
            input=archive,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        raise BackupError(f"{tool} did not complete successfully") from None
    return result.stdout


def write_backup(
    source: str, output: Path, key: bytes, config: JournalConfig, *, bin_dir: Path | None = None
) -> Manifest:
    url = backup_url(source)
    engine = create_engine(url, hide_parameters=True, connect_args={"passfile": os.devnull})
    try:
        with Session(engine) as db:
            workspace_id = db.scalar(select(Owner.workspace_id))
            if workspace_id is None:
                raise BackupError("Configure the local owner before backing up")
            journal, snapshot = checked_journal(db, config, workspace_id)
        created_at = datetime.now(UTC)
        dump = pg_execute(
            url,
            "pg_dump",
            [
                "--format=custom",
                "--no-owner",
                "--no-acl",
                "--schema=public",
            ],
            bin_dir=bin_dir,
        )
        if not dump.startswith(b"PGDMP"):
            raise BackupError("Unexpected PostgreSQL backup format")
        manifest = Manifest(workspace_id, journal.journal_id, snapshot.epoch, url.database or "", created_at)
        artifact = seal(key, manifest, dump)
        with os.fdopen(
            os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as stream:
            stream.write(artifact)
            stream.flush()
            os.fsync(stream.fileno())
        return manifest
    finally:
        engine.dispose()


def require_isolated(connection: Connection, *, empty: bool) -> None:
    valid = connection.scalar(
        text("""
        SELECT current_user <> 'sb_runtime' AND NOT EXISTS (
            SELECT 1 FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid()
        ) AND NOT EXISTS (
            SELECT 1 FROM pg_roles WHERE rolcanlogin AND NOT rolsuper
            AND rolname <> current_user
            AND has_database_privilege(oid, current_database(), 'CONNECT')
        )
    """)
    )
    if not valid:
        raise BackupError("Restore requires a database isolated from other login roles")
    if empty and connection.scalar(
        text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_namespace n
            LEFT JOIN pg_class c ON c.relnamespace = n.oid
            LEFT JOIN pg_proc p ON p.pronamespace = n.oid
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
            AND n.nspname !~ '^pg_'
            AND (n.nspname <> 'public' OR c.oid IS NOT NULL OR p.oid IS NOT NULL)
        )
    """)
    ):
        raise BackupError("Restore requires an empty staging database")


def restore_backup(
    target: str,
    source: Path,
    key: bytes,
    config: JournalConfig,
    *,
    minimum_epoch: int,
    bin_dir: Path | None = None,
    proof_file: Path | None = None,
) -> int:
    from second_brain.restore import replay

    url = backup_url(target)
    if proof_file is not None and (proof_file.exists() or proof_file.is_symlink() or not proof_file.parent.is_dir()):
        raise BackupError("Choose a new proof file in an existing directory")
    artifact = source.read_bytes()
    archive_digest = sha256(artifact).hexdigest() if proof_file is not None else None
    manifest, dump = unseal(key, artifact)
    del artifact
    if (
        not url.database
        or not url.database.endswith("_restore")
        or url.database == manifest.database
    ):
        raise BackupError("Choose a separate staging database with a name ending in _restore")
    if config.journal_id != manifest.journal_id:
        raise JournalUnavailable("Backup and revocation journal identities differ")
    journal = config.open(manifest.workspace_id)
    if minimum_epoch < 0:
        raise BackupError("An independently confirmed non-negative journal epoch is required")
    expected = max(manifest.epoch, config.minimum_epoch, minimum_epoch)
    journal.snapshot(minimum_epoch=expected)
    engine = create_engine(url, hide_parameters=True, connect_args={"passfile": os.devnull})
    try:
        with engine.connect() as control:
            locked = control.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended('second-brain:restore', 0))")
            )
            if not locked:
                raise BackupError("Another restore holds the staging database lock")
            require_isolated(control, empty=True)
            # pg_restore uses the same role without restoring archive ACLs.
            control.execute(
                text("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
            )
            # The archive recreates public. RESTRICT also refuses any concurrent objects.
            control.execute(text("DROP SCHEMA IF EXISTS public RESTRICT"))
            control.commit()
            pg_execute(
                url,
                "pg_restore",
                [
                    "--single-transaction",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-acl",
                    "--dbname",
                    url.database,
                ],
                bin_dir=bin_dir,
                archive=dump,
            )
            require_isolated(control, empty=False)
            migration = Config()
            migration.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
            migration.attributes["connection"] = control
            command.upgrade(migration, "head")
            control.execute(
                text(
                    "REVOKE ALL ON FUNCTION public.purge_capture_source("
                    "uuid, uuid, uuid, uuid, bigint, timestamptz) FROM PUBLIC"
                )
            )
            with Session(bind=control) as db:
                epoch = replay(db, journal, minimum_epoch=expected)
                db.flush()
            heads = MigrationContext.configure(control).get_current_heads() if proof_file is not None else ()
            control.commit()
            if proof_file is not None and archive_digest is not None:
                if len(heads) != 1:
                    raise BackupError("The restored database has no unique migration head")
                write_restore_proof(proof_file, key, RestoreProof(
                    workspace_id=manifest.workspace_id, journal_id=manifest.journal_id, archive_digest=archive_digest,
                    epoch=epoch, schema_revision=heads[0], completed_at=datetime.now(UTC),
                ))
            return epoch
    finally:
        engine.dispose()
