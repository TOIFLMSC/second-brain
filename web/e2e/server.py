"""Start the Web acceptance API against an isolated synthetic PostgreSQL schema."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import uvicorn
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from second_brain import captures, decisions, ideas, inbox, projects, revoke
from second_brain.app import create_app
from second_brain.auth import MutationIdentity
from second_brain.capture_models import Grant, Source
from second_brain.db import Owner, grant_runtime_privileges
from second_brain.revocation_journal import Journal, JournalConfig
from second_brain.settings import Settings, local_database_url

SOURCE = UUID("81a8b326-2d60-477d-9998-1c9a8d7fbe01")
GRANT = UUID("38c4e493-d1be-42a4-9cb6-7a54187fe002")
PASSPHRASE = "synthetic browser fixture phrase"


class FixtureClock(datetime):
    offset = timedelta()

    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) + cls.offset


def main() -> None:
    database = local_database_url(os.environ["SECOND_BRAIN_TEST_DATABASE_URL"])
    if not database.database or not database.database.endswith("_test"):
        raise ValueError("The browser test requires a disposable database ending in _test")

    schema = f"test_{uuid4().hex}"
    admin = create_engine(database, hide_parameters=True)
    test_url = database.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(test_url, hide_parameters=True)
    runtime = test_url.set(username="sb_runtime", password=os.environ["SECOND_BRAIN_TEST_RUNTIME_PASSWORD"])
    root = Path(__file__).resolve().parents[2]
    with TemporaryDirectory(prefix="browser-", dir=os.environ.get("SECOND_BRAIN_E2E_TEMP")) as run:
        try:
            with admin.begin() as conn:
                conn.execute(text(f"CREATE SCHEMA {schema}"))
            with engine.begin() as conn:
                config = Config(str(root / "alembic.ini"))
                config.set_main_option("script_location", str(root / "migrations"))
                config.attributes["connection"] = conn
                command.upgrade(config, "head")
                grant_runtime_privileges(conn, "sb_runtime", schema)

            bootstrap = uuid4().hex
            with TestClient(create_app(Settings(
                runtime.render_as_string(hide_password=False), bootstrap_token=bootstrap,
            )), base_url="http://localhost") as client:
                response = client.post(
                    "/owner/bootstrap", json={"token": bootstrap, "passphrase": PASSPHRASE}
                )
                response.raise_for_status()
            with Session(engine) as db, db.begin():
                workspace_id = db.scalars(select(Owner.workspace_id)).one()
                db.add(Source(
                    workspace_id=workspace_id, id=SOURCE, kind="manual", enabled=True, is_public=True,
                ))
                db.flush()
                now = datetime.now(UTC)
                db.add(Grant(
                    workspace_id=workspace_id, source_id=SOURCE, id=GRANT, mode="analyze",
                    starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=30),
                ))
            journal = Journal.initialize(Path(run) / "revocations.sqlite3", workspace_id)
            settings = Settings(
                runtime.render_as_string(hide_password=False),
                revocations=JournalConfig(journal.path, journal.journal_id),
                synthetic_proposals=True,
            )
            for module in (captures, decisions, ideas, inbox, projects, revoke):
                module.datetime = FixtureClock
            app = create_app(settings)

            @app.post("/testing/advance-week", include_in_schema=False)
            def advance_week(_: MutationIdentity) -> dict[str, str]:
                if FixtureClock.offset:
                    raise HTTPException(409, "The fixture clock already advanced")
                FixtureClock.offset = timedelta(days=7)
                return {"now": FixtureClock.now(UTC).isoformat()}

            uvicorn.run(app, host="127.0.0.1", port=8737, access_log=False)
        finally:
            engine.dispose()
            try:
                with admin.begin() as conn:
                    conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
            finally:
                admin.dispose()


if __name__ == "__main__":
    main()
