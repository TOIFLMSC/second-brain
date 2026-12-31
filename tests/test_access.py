import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from second_brain.app import create_app, create_default_app
from second_brain.settings import Settings, local_database_url

FIXTURE_KEY = "private-local-fixture-" + "0" * 24
PASSPHRASE = "synthetic local owner phrase"
PROJECT = {
    "name": "Reminders",
    "question": "Can exported reminders be restored?",
    "constraints": ["Use synthetic schedules"],
}


def client_for(database_url, setup_key=FIXTURE_KEY):
    settings = Settings(database_url=database_url, bootstrap_token=setup_key)
    return TestClient(create_app(settings), base_url="http://localhost")


def bind(client):
    response = client.post(
        "/owner/bootstrap", json={"token": FIXTURE_KEY, "passphrase": PASSPHRASE}
    )
    assert response.status_code == 201
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def test_owner_only(database_url):
    with client_for(database_url) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/projects").status_code == 401
        assert client.post(
            "/owner/bootstrap", json={"token": "wrong", "passphrase": PASSPHRASE}
        ).status_code == 403
        headers = bind(client)
        assert client.post(
            "/owner/bootstrap", json={"token": FIXTURE_KEY, "passphrase": PASSPHRASE}
        ).status_code == 409
        assert client.post("/projects", json=PROJECT).status_code == 403
        assert client.post("/projects", json=PROJECT, headers=headers).status_code == 201
        assert len(client.get("/projects").json()) == 1
        assert client.delete("/session", headers=headers).status_code == 204
        assert client.get("/projects").status_code == 401
    with client_for(database_url, setup_key=None) as client:
        assert client.post("/session", json={"passphrase": "wrong phrase"}).status_code == 401
        assert client.post("/session", json={"passphrase": PASSPHRASE}).status_code == 201
        assert len(client.get("/projects").json()) == 1
        assert client.post("/projects", json=PROJECT, headers=headers).status_code == 403
        assert client.post("/owner/bootstrap", json={
            "token": FIXTURE_KEY, "passphrase": PASSPHRASE
        }).status_code == 403


def test_workspace_spoof(database_url):
    with client_for(database_url) as client:
        headers = bind(client)
        response = client.post(
            "/projects", json={**PROJECT, "workspace_id": "foreign"}, headers=headers
        )
        assert response.status_code == 422
        assert "foreign" not in response.text
        assert client.get("/projects").json() == []


def test_snapshot_requires_confirmation(database_url):
    with client_for(database_url) as client:
        headers = bind(client)
        project = client.post("/projects", json=PROJECT, headers=headers).json()
        assert project["confirmed_revision"] is None
        engine = create_engine(database_url, hide_parameters=True)
        try:
            with engine.connect() as conn:
                assert conn.scalar(text("SELECT count(*) FROM project_snapshots")) == 0
        finally:
            engine.dispose()
        path = f"/projects/{project['id']}/confirm"
        assert client.post(path).status_code == 403
        snapshot = client.post(path, headers=headers)
        assert snapshot.status_code == 201
        assert snapshot.json()["revision"] == 1
        assert snapshot.json()["question"] == PROJECT["question"]
        repeat = client.post(path, headers=headers)
        assert repeat.status_code == 200
        assert repeat.json() == snapshot.json()
        assert client.get("/projects").json()[0]["confirmed_revision"] == 1


def test_snapshot_is_immutable_to_api_database_role(database_url):
    with client_for(database_url) as client:
        headers = bind(client)
        project = client.post("/projects", json=PROJECT, headers=headers).json()
        assert client.post(f"/projects/{project['id']}/confirm", headers=headers).status_code == 201
    engine = create_engine(database_url, hide_parameters=True)
    try:
        for statement in (
            "UPDATE project_snapshots SET question = question",
            "DELETE FROM project_snapshots",
        ):
            with pytest.raises(ProgrammingError) as denied, engine.begin() as conn:
                conn.execute(text(statement))
            assert denied.value.orig.sqlstate == "42501"
    finally:
        engine.dispose()


def test_edit_goal_creates_a_new_confirmed_snapshot(database_url):
    with client_for(database_url) as client:
        headers = bind(client)
        project = client.post("/projects", json=PROJECT, headers=headers).json()
        path = f"/projects/{project['id']}"
        initial = client.post(f"{path}/confirm", headers=headers).json()
        assert initial["revision"] == 1 and initial["goal"] is None
        edited = {**PROJECT, "goal": "Preserve the reminder time in the owner's time zone."}
        assert client.put(path, json=edited).status_code == 403
        draft = client.put(path, json=edited, headers=headers)
        assert draft.status_code == 200 and draft.json()["draft_dirty"]
        second = client.post(f"{path}/confirm", headers=headers)
        assert second.status_code == 201 and second.json()["revision"] == 2
        assert second.json()["goal"] == edited["goal"]
        assert client.post(f"{path}/confirm", headers=headers).json() == second.json()
        assert client.get("/projects").json()[0]["draft_dirty"] is False
        assert client.put(path, json=edited, headers=headers).json()["draft_dirty"] is False
        engine = create_engine(database_url, hide_parameters=True)
        try:
            with engine.connect() as conn:
                snapshots = conn.execute(
                    text("SELECT revision, goal FROM project_snapshots ORDER BY revision")
                ).all()
                assert snapshots == [(1, None), (2, edited["goal"])]
        finally:
            engine.dispose()


@pytest.mark.parametrize("query", ["host=remote.invalid", "hostaddr=198.51.100.1", "dbname=other"])
def test_database_address_cannot_be_overridden(query):
    with pytest.raises(ValueError, match="Unexpected database connection options"):
        local_database_url(f"postgresql+psycopg://user@localhost/second_brain_test?{query}")


def test_default_app_refuses_missing_configuration(monkeypatch):
    monkeypatch.delenv("SECOND_BRAIN_DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="SECOND_BRAIN_DATABASE_URL"):
        create_default_app()
