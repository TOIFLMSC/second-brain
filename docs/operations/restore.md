# Restore and revocation

## Set up the journal

After the owner has been initialized, set `SECOND_BRAIN_MIGRATION_DATABASE_URL` using the local maintenance account. Run Alembic and the runtime grants from the [API setup](../../README.md).

Create `.local` first, for example with `New-Item -ItemType Directory -Force .local` in PowerShell. Clear any libpq connection overrides such as `PGHOSTADDR`, `PGPORT` and `PGPASSWORD`. Run `uv run --frozen python -m second_brain.restore init-journal .local/revocations.sqlite3`. Set `SECOND_BRAIN_REVOCATION_JOURNAL` to the absolute path and `SECOND_BRAIN_REVOCATION_JOURNAL_ID` to the printed ID in both the API and worker environment. The command creates a new file and refuses to overwrite an existing journal.

Keep the authoritative journal independently of PostgreSQL snapshots. Protect its location with Windows or Unix directory permissions. Keep a recoverable copy of the journal using the SQLite backup interface or while its writers are stopped. Keep an independent record of the highest confirmed revocation epoch. A copy of the journal can have the correct ID and still be out of date.

## Revoke a source

The authenticated owner submits `POST /sources/{source_id}/revoke` with the CSRF header. Second Brain records a receipt in SQLite before purging the source's PostgreSQL data. Repeating the request returns the same receipt and resumes cleanup. If PostgreSQL stops between those actions, the current journal already blocks ingest, preparation and historical reads. The receipt reports PostgreSQL cleanup and leaves external copies unknown.

The API database account can execute a source-scoped purge function. The application is the trusted coordinator that verifies SQLite before calling it. PostgreSQL does not independently authenticate the SQLite receipt. The account has no raw DELETE privilege on captures or revisions. Anyone with operating-system or database-administrator access is outside this application boundary.

## Apply a Telegram publication deletion

When the trusted Telegram reader observes a deletion, it writes the peer type, peer ID and message ID to SQLite before updating PostgreSQL. A verified link to an album is recorded in the same journal. If the reader learns the link after the original deletion, it appends a receipt with the updated group information. Both types of deletion and source revocations share one epoch sequence.

An album member deletion removes the stored album editions and their derived data. A standalone deletion targets the message across all configured scopes of its peer. If PostgreSQL becomes unavailable after the journal write, the API hides the affected material. The next batch for the peer or a restore reapplies outstanding cleanup. Independently authored comments and decision receipts can remain available according to their own evidence.

## Back up

Use the PostgreSQL 17 tools that match the running database. Either put them on PATH or pass their directory with `--pg-bin`. Use the maintenance account URL and clear libpq environment overrides such as `PGHOSTADDR`, `PGSERVICE` and `PGPORT`.

```text
uv run --frozen python -m second_brain.restore create-key .local/backup.key
uv run --frozen python -m second_brain.restore backup .local/snapshot.sbk --key-file .local/backup.key
```

Keep the 32-byte key apart from the archive and retain it securely between backups. The command encrypts and authenticates a PostgreSQL custom archive with AES-256-GCM. It holds the dump in memory on the local machine. The archive excludes the independent journal, secrets from environment files and external storage. The published project excludes keys, SQLite files and .sbk archives.

## Restore to an empty database

1. Stop API and workers before switching databases. Create a separate empty PostgreSQL database whose name ends with `_restore`. Use the local migration account as its owner. Revoke CONNECT from PUBLIC and application or other login roles on that staging database. PostgreSQL administrators retain their normal access.
2. Set `SECOND_BRAIN_RESTORE_DATABASE_URL` to the staged database. Point the journal settings at the authoritative current journal. Independently confirm the latest known epoch using the record kept outside the backup. Pass that number explicitly, including zero for an initialized journal with no revocations.
3. Run `uv run --frozen python -m second_brain.restore restore .local/snapshot.sbk --key-file .local/backup.key --minimum-epoch <confirmed-epoch>` from the checkout containing the current Alembic migrations. The utility authenticates the archive before passing it to pg_restore. It upgrades the isolated schema before replaying the journal. App roles stay without CONNECT throughout the restore. A missing, different or outdated journal stops recovery.
4. Verify the printed epoch, PostgreSQL receipts and expected rows. Old sessions are cleared. Review cleanup status from any external copy locations separately. After verification, set the migration URL to the recovered database and run `uv run --frozen python tools/grant_db_runtime.py` to restore object privileges. Grant `CONNECT` on that database to `sb_runtime`, then point the runtime URL at it and sign in again. If replay fails, keep the target isolated.

The isolated restore also applies the approved retention policy and retires expired evidence before the database opens to the runtime role. Keep the latest independent journal alongside the recovery process. Its opaque removal markers block replays of material that was received and retired after the archive was created. PostgreSQL cleanup applies to the restored database. Encrypted archives follow their own storage policy.

For the [pilot preflight](pilot.md), give the restore command `--proof-file .local/restore.sbp` in an existing directory. The command creates a new authenticated record after the isolated database commits. It binds the result to the archive bytes and the migration revision. If writing the proof fails, the restored database still stays isolated. This record, the archive and the key belong in local storage.

Use `SECOND_BRAIN_PG_BIN_DIR` with `uv run --frozen pytest tests/test_backup.py -q` to exercise a real backup and restore on two disposable databases. PostgreSQL documents the [single-transaction restore](https://www.postgresql.org/docs/17/app-pgrestore.html). The cryptography library documents [AES-GCM authentication](https://cryptography.io/en/latest/hazmat/primitives/aead/#cryptography.hazmat.primitives.ciphers.aead.AESGCM).
