import os
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from conftest import seeded_capture
from sqlalchemy import create_engine, text
from test_capture import send
from test_reader import FEED, apply, event, register

from second_brain.backup import (
    BackupError,
    Manifest,
    backup_url,
    create_key,
    pg_env,
    read_key,
    restore_backup,
    seal,
    unseal,
    write_backup,
)
from second_brain.db import grant_runtime_privileges
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.settings import local_database_url
from second_brain.telegram.coverage import VerifiedRange


def test_authenticated_backup_hides_manifest_and_payload(tmp_path):
    key_path = tmp_path / "key"
    create_key(key_path)
    with pytest.raises(FileExistsError):
        create_key(key_path)
    key = read_key(key_path)
    manifest = Manifest(uuid4(), uuid4(), 3, "synthetic_database")
    dump = b"PGDMP synthetic only evidence marker"
    artifact = seal(key, manifest, dump)
    assert dump not in artifact and b"synthetic_database" not in artifact
    assert unseal(key, artifact) == (manifest, dump)
    assert seal(key, manifest, dump) != artifact


def test_tampering_and_wrong_keys_fail_before_restore(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    create_key(first)
    create_key(second)
    key = read_key(first)
    artifact = seal(key, Manifest(uuid4(), uuid4(), 0, "source_db"), b"PGDMP synthetic")
    mutated = bytearray(artifact)
    mutated[-1] ^= 1
    for wrong_artifact, wrong_key in (
        (artifact, read_key(second)),
        (bytes(mutated), key),
        (artifact[:-8], key),
    ):
        with pytest.raises(BackupError, match="authentication"):
            unseal(wrong_key, wrong_artifact)


def test_database_name_cannot_be_a_pg_connection_string():
    with pytest.raises(BackupError, match="explicit local database"):
        backup_url("postgresql+psycopg://user@localhost/host=example.test")


def test_backup_tools_share_endpoint_and_inherit_no_app_secrets(monkeypatch):
    monkeypatch.setenv("PGPORT", "9876")
    url = "postgresql+psycopg://user@localhost/localdb"
    with pytest.raises(BackupError, match="libpq connection overrides"):
        backup_url(url)
    monkeypatch.delenv("PGPORT")
    monkeypatch.setenv("SECOND_BRAIN_BOOTSTRAP_TOKEN", "synthetic-token")
    resolved = backup_url(url)
    assert resolved.port == 5432
    environment = pg_env(resolved)
    assert environment["PGPORT"] == "5432" and environment["PGHOST"] == "localhost"
    assert "SECOND_BRAIN_BOOTSTRAP_TOKEN" not in environment


@pytest.mark.parametrize("telegram_album", [False, True])
def test_real_encrypted_restore_replays_later_revocations(tmp_path, telegram_album):
    pg_tools = os.environ.get("SECOND_BRAIN_PG_BIN_DIR")
    if not pg_tools:
        pytest.skip("Set SECOND_BRAIN_PG_BIN_DIR to run the native pg_dump/pg_restore check")
    bin_dir = Path(pg_tools)
    maintenance = local_database_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    assert maintenance.database and maintenance.database.endswith("_test")
    suffix = uuid4().hex[:12]
    source_name, target_name = f"sb_a5_{suffix}_source", f"sb_a5_{suffix}_restore"
    source_url, target_url = (
        maintenance.set(database=source_name),
        maintenance.set(database=target_name),
    )
    admin = create_engine(maintenance, hide_parameters=True, isolation_level="AUTOCOMMIT")
    source_engine = create_engine(source_url, hide_parameters=True)
    target_engine = create_engine(target_url, hide_parameters=True)
    created = []
    try:
        with admin.connect() as conn:
            for name in (source_name, target_name):
                conn.execute(text(f"CREATE DATABASE {name}"))
                created.append(name)
            conn.execute(text(f"REVOKE CONNECT ON DATABASE {target_name} FROM PUBLIC, sb_runtime"))
        with source_engine.begin() as conn:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            grant_runtime_privileges(conn, "sb_runtime")
        runtime = source_url.set(
            username="sb_runtime", password=os.environ["SECOND_BRAIN_TEST_RUNTIME_PASSWORD"]
        ).render_as_string(hide_password=False)
        source = source_url.render_as_string(hide_password=False)
        target = target_url.render_as_string(hide_password=False)
        artifact, key_path = tmp_path / "snapshot.sbk", tmp_path / "backup.key"
        create_key(key_path)
        key = read_key(key_path)
        with seeded_capture(runtime, tmp_path) as context:
            if telegram_album:
                album_source = register(context, FEED)
                result = apply(context, album_source, FEED, (
                    event(message=101, position=12, grouped_id=71, text="synthetic restore body"),
                    event(message=102, position=13, grouped_id=71, text=None),
                ), VerifiedRange(10, 13), closed_albums={71})
                assert result.accepted == 1
                source_id = album_source[1]
            else:
                assert send(context, note="synthetic restore body").status_code == 201
                source_id = context[3]["source_id"]
            journal = context[0].app.state.settings.revocations
            manifest = write_backup(source, artifact, key, journal, bin_dir=bin_dir)
            assert manifest.epoch == 0 and b"synthetic restore body" not in artifact.read_bytes()
            old_path = tmp_path / "old-journal.sqlite3"
            copyfile(journal.path, old_path)
            response = context[0].post(
                f"/sources/{source_id}/revoke",
                headers=context[1],
            )
            response.raise_for_status()
            assert response.json()["epoch"] == 1
            unavailable = JournalConfig(tmp_path / "missing.sqlite3", journal.journal_id)
            with pytest.raises(JournalUnavailable):
                restore_backup(target, artifact, key, unavailable, minimum_epoch=1, bin_dir=bin_dir)
            old = JournalConfig(old_path, journal.journal_id)
            with pytest.raises(JournalUnavailable):
                restore_backup(target, artifact, key, old, minimum_epoch=1, bin_dir=bin_dir)
            with admin.connect() as conn:
                conn.execute(text(f"GRANT CONNECT ON DATABASE {target_name} TO sb_runtime"))
            with pytest.raises(BackupError, match="isolated"):
                restore_backup(target, artifact, key, journal, minimum_epoch=1, bin_dir=bin_dir)
            with admin.connect() as conn:
                conn.execute(text(f"REVOKE CONNECT ON DATABASE {target_name} FROM sb_runtime"))
            with target_engine.connect() as conn:
                assert conn.scalar(text("SELECT to_regclass('public.owners')")) is None
            # Release the observer connection before the staging isolation check.
            target_engine.dispose()
            assert (
                restore_backup(target, artifact, key, journal, minimum_epoch=1, bin_dir=bin_dir)
                == 1
            )
            with target_engine.connect() as conn:
                for table in ("capture_revisions", "capture_jobs", "captures", "telegram_album_parts", "owner_sessions"):
                    assert conn.scalar(text(f"SELECT count(*) FROM public.{table}")) == 0
                assert conn.scalar(text("SELECT count(*) FROM public.owners")) == 1
                assert conn.scalar(text("SELECT epoch FROM public.revocation_receipts")) == 1
                assert not conn.scalar(
                    text(
                        "SELECT has_database_privilege('sb_runtime', current_database(), 'CONNECT')"
                    )
                )
                assert not conn.scalar(
                    text(
                        "SELECT has_function_privilege('sb_runtime', "
                        "'public.purge_capture_source(uuid,uuid,uuid,uuid,bigint,timestamptz)', "
                        "'EXECUTE')"
                    )
                )
    finally:
        source_engine.dispose()
        target_engine.dispose()
        try:
            with admin.connect() as conn:
                for name in reversed(created):
                    conn.execute(text(f"DROP DATABASE {name}"))
        finally:
            admin.dispose()
