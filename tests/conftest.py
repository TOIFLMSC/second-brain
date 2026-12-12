import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from second_brain.db import grant_runtime_privileges
from second_brain.settings import local_database_url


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
