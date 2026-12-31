from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import InternalError
from sqlalchemy.orm import Session
from test_capture import send
from test_decisions import new_project, publish, refusal
from test_inbox import fixture_admin
from test_portal_access import HOST, IP, USER, client, unlock
from test_revocation import revoke

from second_brain.capture_models import Revision, Source
from second_brain.db import OwnerSession
from second_brain.portal.protection import Credentials, Store
from second_brain.portal.reader import Reader
from second_brain.portal.server import Portal
from second_brain.revocation_journal import JournalUnavailable
from second_brain.settings import Settings


@contextmanager
def fixture_transaction(context):
    admin = fixture_admin(context)
    try:
        with admin.begin() as conn:
            yield conn
    finally:
        admin.dispose()


def reader_for(context):
    client, _, engine, _ = context
    return Reader(Settings(
        engine.url.render_as_string(hide_password=False), revocations=client.app.state.settings.revocations,
    ))


def test_read_only_sections_and_policy(decision_context):
    client, headers, engine, _ = decision_context
    project = new_project(decision_context)
    first = publish(decision_context, project)
    assert client.post("/decisions", headers=headers, json=refusal(first)).status_code == 201
    second = publish(decision_context, project, idea_id=first["idea_id"], source_order=2)
    reader = reader_for(decision_context)
    with Session(engine) as db:
        sessions = db.scalars(select(OwnerSession.token_digest)).all()
    assert reader.read("projects").records[0]["title"] == "Reminders"
    assert reader.read("inbox").records[0]["title"] == second["title"]
    decision = reader.read("decisions").records[0]
    assert decision["summary"] == "Исходная зона не сохраняется."
    assert decision["title"] == first["title"]
    assert set(decision) == {"title", "summary", "detail", "date"}
    with reader.engine.connect() as conn:
        assert conn.scalar(text("SHOW transaction_read_only")) == "on"
        with pytest.raises(InternalError) as error:
            conn.execute(text("DELETE FROM owner_sessions WHERE false"))
        assert error.value.orig.sqlstate == "25006"
    with fixture_transaction(decision_context) as conn:
        conn.execute(update(Revision).where(Revision.source_order == 1).values(local_only=True))
    assert reader.read("decisions").records == []
    assert reader.read("inbox").records[0]["title"] == second["title"]
    with fixture_transaction(decision_context) as conn:
        conn.execute(update(Revision).where(Revision.source_order == 2).values(local_only=True))
    assert reader.read("inbox").records == []
    with Session(engine) as db:
        assert db.scalars(select(OwnerSession.token_digest)).all() == sessions


def test_inbox_skips_private_page_and_revoked_sources(capture_context):
    reader = reader_for(capture_context)
    assert send(capture_context).status_code == 201
    for index in range(40):
        assert send(
            capture_context, external_key=f"private-{index}", delivery_key=f"local-{index}",
            note="Local material", origin=f"https://example.test/private-{index}",
        ).status_code == 201
    with fixture_transaction(capture_context) as conn:
        conn.execute(update(Revision).where(Revision.body == "Local material").values(local_only=True))
    items = reader.read("inbox").records
    assert len(items) == 1
    assert items[0]["summary"] == "Allowed synthetic body"
    assert set(items[0]) == {"title", "summary", "date"}
    with fixture_transaction(capture_context) as conn:
        conn.execute(update(Source).values(is_public=False))
    assert reader.read("inbox").records == []
    with fixture_transaction(capture_context) as conn:
        conn.execute(update(Source).values(is_public=True))
    assert revoke(capture_context).status_code == 200
    assert reader.read("inbox").records == []


@pytest.mark.parametrize("section", ["projects", "inbox", "decisions"])
def test_incorrect_journal_closes_all_sections(capture_context, section):
    reader = reader_for(capture_context)
    journal = replace(reader.settings.revocations, journal_id=uuid4())
    reader.settings = replace(reader.settings, revocations=journal)
    with pytest.raises(JournalUnavailable):
        reader.read(section)


def test_revoke_between_read_and_delivery(capture_context, tmp_path):
    import pyotp

    assert send(capture_context).status_code == 201
    reader = reader_for(capture_context)
    ready, release = Event(), Event()

    class Paused:
        def read(self, section):
            page = reader.read(section)
            assert page.records[0]["summary"] == "Allowed synthetic body"
            ready.set()
            assert release.wait(8)
            return page

    store = Store(tmp_path / "trust.sqlite3", bytes(32), bytes(range(32)))
    store.initialize()
    otp = pyotp.TOTP(pyotp.random_base32())
    codes = store.enroll(otp.secret, Credentials(**USER, code=otp.now()), store.clock() + 600)
    with client(Portal(store, Paused(), HOST, IP)) as browser, ThreadPoolExecutor(1) as pool:
        auth = unlock(browser, codes[0], **USER)
        pending = pool.submit(browser.post, "/read/inbox", headers=auth, json={})
        try:
            assert ready.wait(5)
            assert revoke(capture_context).status_code == 200
        finally:
            release.set()
        response = pending.result(timeout=5)
        assert response.status_code == 503 and not response.content
