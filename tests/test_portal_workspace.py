import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text, update
from test_access import PROJECT
from test_brief_feedback import post
from test_brief_schedule import pair
from test_decisions import new_project, publish, refusal
from test_portal_access import HOST, IP, USER, client, unlock
from test_portal_reader import fixture_transaction, reader_for
from test_reader import FEED
from test_topic_watch import commit, notice, page, watch_target

from second_brain.capture_models import Revision
from second_brain.portal.actions import Action, execute
from second_brain.portal.reader import Reader
from second_brain.portal.server import Portal
from second_brain.telegram.bot_models import PersonalBotDelivery

pytest_plugins = ("test_portal_access", "test_topic_watch")


def restricted_roles(context, reader):
    if not os.getenv("SB_RETURN_ROLES"):
        return reader, Reader(reader.settings, read_only=False)
    with fixture_transaction(context) as conn:
        schema = conn.scalar(text("SELECT current_schema()"))
        role_passphrase = uuid4().hex
        assert schema.startswith("test_")
        assert conn.scalar(text("SELECT current_database()")) == "brain_test"
        suffix = uuid4().hex[:10]
        read_role, write_role = f"sb_workspace_reader_{suffix}", f"sb_workspace_action_{suffix}"
        for role in (read_role, write_role):
            conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN NOINHERIT PASSWORD '{role_passphrase}'")
        sql = Path(os.environ["SB_RETURN_ROLES"]).read_text().replace("<schema>", schema)
        conn.exec_driver_sql(sql.replace("sb_workspace_reader", read_role).replace("sb_workspace_action", write_role))
    def settings(role):
        url = context[2].url.set(username=role, password=role_passphrase)
        return replace(reader.settings, database_url=url.render_as_string(hide_password=False))
    return Reader(settings(read_role)), Reader(settings(write_role), read_only=False)


def test_private_topics_cannot_be_read(capture_context, watch_context, owner, tmp_path):
    _, _, factory, source, settings = watch_context
    with factory() as db:
        target = watch_target(db, settings, source)
    commit(factory, settings, target, None, page(notice(3)))
    store, clock, otp, _ = owner
    for name in ("workspace.css", "workspace.js"):
        (tmp_path / name).write_text("fixture")
    reader, writer = restricted_roles(capture_context, reader_for(capture_context))
    app = Portal(store, reader, HOST, IP, clock, assets=tmp_path, writer=writer)
    with client(app) as web:
        auth = unlock(web, otp.at(clock()), **USER)
        for path in ("/research?kanban=1", f"/sources/{source}", "/telegram-topic-watch/" + str(source)):
            result = web.post("/workspace", headers=auth, json={"path": path, "method": "GET"})
            assert result.status_code == 403
            assert str(source) not in result.text
        assert web.post("/workspace", headers=auth, json={"path": "/sources", "method": "GET"}).json() == []
        clock.now += 30
        result = web.post("/workspace", headers=auth, json={
            "path": f"/sources/{source}/pause", "method": "POST", "code": otp.at(clock()),
            "body": {"generation": 1, "paused": True},
        })
        assert result.status_code == 403


def test_web_routes(decision_context, owner, tmp_path):
    local, headers, _, _ = decision_context
    project = new_project(decision_context)
    idea = publish(decision_context, project)
    decision = local.post("/decisions", headers=headers, json=refusal(idea)).json()
    evidence = f"/evidence/{idea['source_id']}/{idea['revision_id']}"
    store, clock, otp, _ = owner
    for name in ("workspace.css", "workspace.js"):
        (tmp_path / name).write_text("fixture")
    reader, _writer = restricted_roles(decision_context, reader_for(decision_context))
    app = Portal(store, reader, HOST, IP, clock, assets=tmp_path)
    with client(app) as web:
        assert web.get("/?view=projects").status_code == 200
        assert web.get("/ideas/" + idea["idea_id"]).status_code == 200
        assert web.get("/workspace.js?secret=1").status_code == 403
        assert web.get("/session").status_code == 404
        assert web.get("/projects").status_code == 404
        assert web.post("/workspace", json={"path": "/projects", "method": "GET"}).status_code == 403
        auth = unlock(web, otp.at(clock()), **USER)

        def read(path, method="GET"):
            return web.post("/workspace", headers=auth, json={"path": path, "method": method})

        for path in ("/projects", "/inbox", "/decisions", "/decisions/" + decision["id"], evidence,
                     "/api/ideas/" + idea["idea_id"], "/brief?day=2026-03-14&timezone=Europe%2FMoscow",
                     "/sources", "/rss/sources", "/research?kanban=1&page=1",
                     "/owner/telegram/connection", "/telegram-batches"):
            result = read(path)
            assert result.status_code == 200, path
            if path in ("/projects", "/inbox", "/decisions", "/decisions/" + decision["id"]):
                assert result.json() == local.get(path).json(), path
        for path in ("/session", "/owner", "/projects/codex", "/dot",
                     "/telegram-batches/1", "/sources/check", "/api/ideas/../projects",
                     "https://example.test", "/telegram-topic-watch", "/inbox?cursor=a&cursor=b"):
            assert read(path).status_code in (400, 403)
        assert read("/projects", "POST").status_code == 400
        with fixture_transaction(decision_context) as conn:
            conn.execute(update(Revision).values(local_only=True))
        assert read("/inbox").json()["items"] == []
        assert read("/decisions").json() == []
        assert read("/api/ideas/" + idea["idea_id"]).status_code == 403
        assert read("/decisions/" + decision["id"]).status_code == 403
        assert read(evidence).status_code == 403
        assert web.post("/access/sleep", headers=auth, json={}).status_code == 200
        assert read("/projects").status_code == 401
        assert web.post("/access/resume", headers=auth, json={}).status_code == 200
        assert read("/projects").status_code == 200
        assert web.post("/access/lock", headers=auth, json={}).status_code == 200
        assert read("/projects").status_code == 401


def test_action_requires_fresh_code_and_current_window(decision_context, owner, tmp_path):
    local, _, _, _ = decision_context
    store, clock, otp, codes = owner
    for name in ("workspace.css", "workspace.js"):
        (tmp_path / name).write_text("fixture")
    reader, writer = restricted_roles(decision_context, reader_for(decision_context))
    app = Portal(store, reader, HOST, IP, clock, assets=tmp_path, writer=writer)
    with client(app) as web:
        auth = unlock(web, otp.at(clock()), **USER)
        request = {"method": "POST", "path": "/projects", "body": PROJECT}
        assert web.post("/workspace", headers=auth, json=request).status_code == 400
        assert web.post("/workspace", headers=auth, json={**request, "code": codes[0]}).status_code == 400
        assert web.post("/workspace", headers=auth, json={**request, "code": otp.at(clock())}).status_code == 403
        assert local.get("/projects").json() == []
        clock.now += 30
        action = Action.model_validate({**request, "code": otp.at(clock())})
        with pytest.raises(HTTPException):
            execute(reader, writer, action, lambda: False)
        assert local.get("/projects").json() == []
        created = web.post("/workspace", headers=auth, json=action.model_dump())
        assert created.status_code == 200
        assert local.get("/projects").json() == [created.json()]
        assert web.post("/workspace", headers=auth, json=action.model_dump()).status_code == 403
        clock.now += 30
        project = created.json()["id"]
        confirm = {"method": "POST", "path": f"/projects/{project}/confirm", "code": otp.at(clock())}
        assert web.post("/workspace", headers=auth, json=confirm).status_code == 200
        assert local.get("/projects").json()[0]["confirmed_revision"] == 1
        clock.now += 30
        note = {"title": "Синтетическая заметка", "note": "Проверка", "origin": "https://example.test",
                "request_id": str(uuid4()), "project_id": project}
        capture = {"method": "POST", "path": "/inbox/captures", "body": note, "code": otp.at(clock())}
        assert web.post("/workspace", headers=auth, json=capture).status_code == 200
        assert local.get("/inbox").json()["items"][0]["title"] == note["title"]
        clock.now += 30
        settings = web.post("/workspace", headers=auth,
                            json={"path": "/research/settings", "method": "GET"}).json()
        settings["settings"]["batch_size"] = 7
        update_settings = {"method": "POST", "path": "/research/settings", "body": settings,
                           "code": otp.at(clock())}
        assert web.post("/workspace", headers=auth, json=update_settings).status_code == 200
        assert local.get("/research/settings").json()["settings"]["batch_size"] == 7
        clock.now += 30
        assert web.post("/workspace", headers=auth, json={**update_settings, "code": otp.at(clock()),
                        "body": {**settings, "settings": {**settings["settings"], "batch_size": 8}}}).status_code == 409
        pair(decision_context)
        reader.settings = replace(reader.settings, personal_bot=local.app.state.settings.personal_bot)
        schedule = web.post("/workspace", headers=auth, json={"path": "/brief/schedule", "method": "GET"}).json()
        clock.now += 30
        enable = {"id": str(uuid4()), "action": "enable", "local_time": "09:00", "expected_version": 0,
                  "expected_link_id": schedule["confirmed_link_id"]}
        change = {"method": "POST", "path": "/brief/schedule/actions", "body": enable, "code": otp.at(clock())}
        assert web.post("/workspace", headers=auth, json=change).status_code == 200
        assert local.get("/brief/schedule").json()["state"] == "active"
        registered, card = post(decision_context, FEED, "Открытая публикация")
        source = registered[1]
        with fixture_transaction(decision_context) as conn:
            conn.execute(PersonalBotDelivery.__table__.insert(), {
                "id": uuid4(), "workspace_id": registered[0], "bot_id": reader.settings.personal_bot.bot_id,
                "link_id": schedule["confirmed_link_id"], "idea_id": card["idea_id"], "version": card["version"],
                "state": "queued", "queued_at": datetime.now(UTC), "code": "SB-0123456789AB",
            })
        draft = {"action": "known", "idea_id": card["idea_id"], "version": card["version"]}

        def operation(path, body=None, write=False):
            argument = {"path": path, "method": "POST" if body else "GET", "body": body}
            if write:
                clock.now += 30
                assert web.post("/access/active", headers=auth, json={}).status_code == 200
                argument["code"] = otp.at(clock())
            return web.post("/workspace", headers=auth, json=argument)

        preview = operation("/brief/feedback/preview", draft)
        code_path = "/owner/telegram/card-code?code=SB-0123456789AB"
        assert operation(code_path).json()["title"] == card["title"]
        assert operation("/owner/telegram/delivery-status").json()["delivery"]["card"]["title"] == card["title"]
        assert preview.status_code == 200
        command = {"id": str(uuid4()), "draft": draft, "fingerprint": preview.json()["fingerprint"]}
        assert operation("/brief/feedback", command, True).status_code == 200
        assert operation("/brief/feedback").json()[0]["title"] == card["title"]
        assert operation("/brief/feedback/undo", {"id": str(uuid4()), "receipt_id": command["id"]}, True).status_code == 200
        url = f"/sources/{source}"
        item = operation(url).json()
        assert operation(url + "/preview").json()["items"][0]["body"] == "Открытая публикация"
        assert operation(url + "/pause", {"generation": item["generation"], "paused": True}, True).status_code == 200
        assert operation(url).json()["paused"]
        with fixture_transaction(decision_context) as conn:
            conn.execute(update(Revision).where(Revision.source_id == source).values(local_only=True))
        assert operation("/brief/feedback").json() == []
        assert operation(url + "/preview").json()["items"] == []
        assert operation(code_path).status_code == 403
        assert operation("/owner/telegram/delivery-status").json()["delivery"] is None
        assert operation("/brief/feedback/preview", draft).status_code == 403
        assert operation("/brief/feedback", command, True).status_code == 403
        assert operation("/brief/feedback/" + command["id"]).status_code == 403
