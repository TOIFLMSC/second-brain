import os
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from test_access import bind, client_for

from second_brain.capture_models import Grant, Source
from second_brain.db import Owner, grant_runtime_privileges
from second_brain.revocation_journal import Journal, JournalConfig
from second_brain.settings import local_database_url


@pytest.fixture
def codex_memory(tmp_path, monkeypatch):
    home = tmp_path / ".codex"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    state = home / "state_5.sqlite"
    with sqlite3.connect(state) as db:
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT, memory_mode TEXT)")

    def register(thread, root, project="bound", mode="enabled"):
        with sqlite3.connect(state) as db:
            db.execute("INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?)", (thread, str(root), project, mode))

    return register


@pytest.fixture
def database_url():
    url = os.environ.get("SECOND_BRAIN_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set SECOND_BRAIN_TEST_DATABASE_URL to a disposable PostgreSQL test database")
    parsed = local_database_url(url)
    if not parsed.database or not parsed.database.endswith("_test"):
        pytest.fail("Test database name must end with _test")
    runtime_key = os.environ.get("SECOND_BRAIN_TEST_RUNTIME_PASSWORD")
    if not runtime_key:
        pytest.fail("Set SECOND_BRAIN_TEST_RUNTIME_PASSWORD for the restricted sb_runtime role")

    schema = f"test_{uuid4().hex}"
    admin = create_engine(parsed, hide_parameters=True)
    test_url = parsed.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(test_url, hide_parameters=True)
    try:
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        with engine.begin() as conn:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            grant_runtime_privileges(conn, "sb_runtime", schema)
        runtime = test_url.set(username="sb_runtime", password=runtime_key)
        yield runtime.render_as_string(hide_password=False)
    finally:
        engine.dispose()
        try:
            with admin.begin() as conn:
                conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        finally:
            admin.dispose()


@pytest.fixture
def capture_context(database_url, tmp_path):
    with seeded_capture(database_url, tmp_path) as context:
        yield context


@contextmanager
def native_backup_databases():
    pg_tools = os.environ.get("SECOND_BRAIN_PG_BIN_DIR")
    if not pg_tools:
        pytest.skip("Set SECOND_BRAIN_PG_BIN_DIR to run the native pg_dump/pg_restore check")
    maintenance = local_database_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    assert maintenance.database and maintenance.database.endswith("_test")
    suffix = uuid4().hex[:12]
    source_name, target_name = f"sb_backup_{suffix}_source", f"sb_backup_{suffix}_restore"
    source_url, target_url = maintenance.set(database=source_name), maintenance.set(database=target_name)
    admin = create_engine(maintenance, hide_parameters=True, isolation_level="AUTOCOMMIT")
    source = create_engine(source_url, hide_parameters=True)
    target = create_engine(target_url, hide_parameters=True)
    created = []
    try:
        with admin.connect() as conn:
            for name in (source_name, target_name):
                conn.execute(text(f"CREATE DATABASE {name}"))
                created.append(name)
            conn.execute(text(f"REVOKE CONNECT ON DATABASE {target_name} FROM PUBLIC, sb_runtime"))
        with source.begin() as conn:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            grant_runtime_privileges(conn, "sb_runtime")
        runtime = source_url.set(username="sb_runtime", password=os.environ["SECOND_BRAIN_TEST_RUNTIME_PASSWORD"])
        yield admin, source, target, runtime.render_as_string(hide_password=False), Path(pg_tools)
    finally:
        source.dispose()
        target.dispose()
        try:
            with admin.connect() as conn:
                for name in reversed(created):
                    conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        finally:
            admin.dispose()


@pytest.fixture
def decision_context(capture_context):
    client = capture_context[0]
    client.app.state.settings = replace(client.app.state.settings, synthetic_proposals=True)
    return capture_context


@contextmanager
def seeded_capture(database_url, tmp_path):
    source_id, grant_id = uuid4(), uuid4()
    runtime = create_engine(database_url, hide_parameters=True)
    admin_url = make_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    admin = create_engine(
        make_url(database_url).set(username=admin_url.username, password=admin_url.password),
        hide_parameters=True,
    )
    try:
        with client_for(database_url) as client:
            headers = bind(client)
            with Session(admin) as db, db.begin():
                workspace_id = db.scalars(select(Owner.workspace_id)).one()
                db.add(
                    Source(
                        workspace_id=workspace_id,
                        id=source_id,
                        kind="manual",
                        is_public=True,
                        enabled=True,
                    )
                )
                db.flush()
                db.add(
                    Grant(
                        workspace_id=workspace_id,
                        source_id=source_id,
                        id=grant_id,
                        mode="analyze",
                        starts_at=datetime.now(UTC) - timedelta(days=1),
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                    )
                )
            journal = Journal.initialize(tmp_path / "revocations.sqlite3", workspace_id)
            client.app.state.settings = replace(
                client.app.state.settings,
                revocations=JournalConfig(journal.path, journal.journal_id),
            )
            yield (
                client,
                headers,
                runtime,
                {
                    "source_id": str(source_id),
                    "policy_ref": str(grant_id),
                    "external_key": "item-1",
                    "delivery_key": "delivery-1",
                    "source_order": 1,
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "origin": "https://example.test/item-1",
                    "owner_selected": True,
                    "operation": "analyze",
                    "note": "Allowed synthetic body",
                },
            )
    finally:
        runtime.dispose()
        admin.dispose()
