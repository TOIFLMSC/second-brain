import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT
from test_pilot_analysis import configured, response_content
from test_retention import approved, rules
from test_telegram_batches import (
    address,
    directory_fixture,
    import_posts,
    pilot_setup,
    preview_command,
    private_batch,
    telegram_posts,
    visible_batches,
)

from second_brain.analysis.budget import AnalysisBudget
from second_brain.analysis.extract import AnalysisInvalid
from second_brain.analysis.provider import (
    AnalysisRuntime,
    OpenAIProvider,
    ProviderUnavailable,
    SubmissionDenied,
)
from second_brain.capture_models import Capture
from second_brain.decision_models import ProposalContent
from second_brain.pilot_approval import PilotSelection
from second_brain.pilot_probe import ProbeUnavailable
from second_brain.preflight import DatabaseIdentity, LocalPilot, RecoveryEvidence
from second_brain.retention_sweep import sweep_local_source
from second_brain.revoke import apply_publication_deletion
from second_brain.settings import Settings
from second_brain.telegram import batch_analysis, batch_web
from second_brain.telegram.batch_analysis import analyze_approved_batch
from second_brain.telegram.batch_analysis_models import (
    BatchAnalysisAttempt,
    BatchAnalysisInput,
    BatchAnalysisResult,
)
from second_brain.telegram.batch_web import WebBatchRunner
from second_brain.telegram.bot_models import PersonalBotLink

__all__ = ["directory_fixture", "pilot_setup", "private_batch"]


@pytest.fixture
def scoped_batch(private_batch):
    client, headers, engine, config, approval, at = private_batch
    selection = approval.selection
    rows = telegram_posts(approval, at)
    rows[0].message += "\napp.password=synthetic-secret https://example.invalid/synthetic-link"
    import_posts(engine, config, approval, rows)
    url = f"/telegram-batches/{selection.source_id}"
    view = visible_batches(client, headers, url)[(101, 102, 106, 108)]
    factory = sessionmaker(engine)
    if isinstance(selection, PilotSelection):
        with factory.begin() as db:
            db.add(PersonalBotLink(
                workspace_id=selection.workspace_id, bot_id=selection.bot_id, link_id=selection.link_id,
                expected_user_id=BOT.owner_user_id, user_id=BOT.owner_user_id, chat_id=CHAT,
            ))
    journal = config.open(selection.workspace_id)
    local = LocalPilot(
        approval=approval, identity=DatabaseIdentity(selection.workspace_id, "synthetic", journal.journal_id,
                                                     journal.snapshot().epoch, "041_telegram_batch_analysis"),
        recovery=RecoveryEvidence("a" * 64, datetime.now(UTC)), settings=client.app.state.settings,
        runtime=AnalysisRuntime(OpenAIProvider("synthetic-value", approval.budget.model), approval.budget.daily_token_limit,
                                frozenset({selection.source_id})),
        bot=BOT if isinstance(selection, PilotSelection) else None,
        bot_credential=f"{BOT.bot_id}:" + "0" * 22 if isinstance(selection, PilotSelection) else "",
        backup_key=b"synthetic-key".ljust(32, b"z"),
    )
    return client, headers, local, factory, url, view


def result_bytes(approval, evidence=None):
    envelope = json.loads(response_content(approval))
    entry = envelope["output"][0]["content"][0]
    result = json.loads(entry["text"])
    result["proposals"][0]["evidence"] = evidence if evidence is not None else [
        {"fragment": 1, "quote": "Synthetic note 101"}, {"fragment": 2, "quote": "Synthetic note 102"},
    ]
    entry["text"] = json.dumps(result)
    return json.dumps(envelope).encode()


def run(local, factory, view, require=lambda: None):
    return analyze_approved_batch(local, factory, UUID(view["batch_id"]), view["version"], require)


def test_web_pilot_prepares_with_a_backup_key_outside_the_archive_location(tmp_path, monkeypatch):
    directory = tmp_path / "pilot"
    key = tmp_path / "keys" / "backup.key"
    settings = Settings("postgresql+psycopg://sb_runtime@127.0.0.1/second_brain_pilot", pilot_web_directory=directory)
    assert WebBatchRunner.from_settings(settings) is None
    assert WebBatchRunner.from_settings(replace(settings, pilot_web_backup_key=directory / "keys" / "backup.key")) is None
    assert WebBatchRunner.from_settings(replace(settings, pilot_web_backup_key=key.relative_to(tmp_path))) is None
    prepared = []

    def inspect(selection, backup, proof, key_file, approval):
        prepared.extend((selection, backup, proof, key_file, approval))
        return [], None

    monkeypatch.setattr(batch_web, "inspect_local_pilot", inspect)
    runner = WebBatchRunner.from_settings(replace(settings, pilot_web_backup_key=key))
    assert runner is not None
    with pytest.raises(ProbeUnavailable), runner.prepare(UUID(int=1), UUID(int=2)):
        pytest.fail("Absent local pilot should not open a connection")
    assert prepared == [directory / "pilot.json", directory / "snapshot.sbk", directory / "restore.sbp", key,
                        directory / "pilot-approval.json"]

    resolve = Path.resolve

    def redirect(path, strict=False):
        return key.parent / "snapshot.sbk" if path == directory / "snapshot.sbk" else resolve(path, strict=strict)

    prepared.clear()
    monkeypatch.setattr(Path, "resolve", redirect)
    assert not runner.configured(UUID(int=1), UUID(int=2))
    with pytest.raises(ProbeUnavailable, match="key must remain separate"), runner.prepare(UUID(int=1), UUID(int=2)):
        pytest.fail("A redirected archive should not share the key directory")
    assert not prepared


@pytest.mark.parametrize("private_batch", ["paired", "web"], indirect=True)
def test_web_analysis_starts_once_and_recovers_exact_status(scoped_batch):
    client, headers, local, factory, url, view = scoped_batch
    target = f"{url}/{view['batch_id']}/analysis"
    with factory() as db:
        assert bool(db.scalars(select(PersonalBotLink.bot_id)).all()) == (local.bot is not None)
    params = {"version": view["version"]}
    assert client.get(f"{target}/status", params=params, headers=headers).json() == {"state": "unconfigured", "result": None}
    released, started = Event(), Event()
    calls = []

    class HeldBody(httpx.SyncByteStream):
        def __iter__(self):
            started.set()
            assert released.wait(12)
            yield result_bytes(local.approval)

    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=HeldBody())

    @contextmanager
    def prepare(workspace, source):
        assert (workspace, source) == (local.approval.selection.workspace_id, local.approval.selection.source_id)
        yield configured(local, respond), lambda: None

    client.app.state.batch_runner = WebBatchRunner(prepare)
    assert client.post(target, json=params).status_code == 403
    with TestClient(client.app, base_url=str(client.base_url)) as other:
        assert other.get(f"{target}/status", params=params).status_code == 401
    assert client.get(f"{target}/status", params=params, headers=headers).json() == {"state": "not_started", "result": None}
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.post, target, json=params, headers=headers)
        try:
            assert started.wait(10)
            status = client.get(f"{target}/status", params=params, headers=headers)
            assert status.json() == {"state": "running", "result": None}
            assert status.headers["Cache-Control"] == "no-store" and status.headers["X-Second-Brain-Access-Until"]
            assert client.post(target, json=params, headers=headers).json() == {"state": "running"}
        finally:
            released.set()
        assert first.result().json() == {"state": "ready"}
    saved = client.get(f"{target}/status", params=params, headers=headers).json()
    assert saved["state"] == "ready" and saved["result"]["current"]
    assert [citation["message_id"] for citation in saved["result"]["finding"]["evidence"]] == [101, 102]
    assert client.post(target, json=params, headers=headers).json() == {"state": "ready"}
    assert len(calls) == 1


def test_web_analysis_rechecks_owner_session_after_preflight(scoped_batch):
    client, headers, local, _, url, view = scoped_batch

    @contextmanager
    def prepare(workspace, source):
        assert client.delete("/session", headers=headers).status_code == 204
        yield configured(local, lambda _: pytest.fail("Sent a batch after checkout session ended")), lambda: None

    client.app.state.batch_runner = WebBatchRunner(prepare)
    assert client.post(f"{url}/{view['batch_id']}/analysis", json={"version": view["version"]}, headers=headers).status_code == 401


def test_web_analysis_distinguishes_preflight_denial_from_uncertain_submission(scoped_batch):
    client, headers, local, factory, url, view = scoped_batch
    target = f"{url}/{view['batch_id']}/analysis"
    params = {"version": view["version"]}
    sent = []

    def offline(request):
        sent.append(request)
        raise httpx.ReadTimeout("Synthetic uncertain model attempt")

    def reject():
        raise ProbeUnavailable("Synthetic local proof expired")

    @contextmanager
    def prepare_denied(workspace, source):
        yield configured(local, offline), reject

    client.app.state.batch_runner = WebBatchRunner(prepare_denied)
    denied = client.post(target, json=params, headers=headers)
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "analysis_not_started"
    assert client.get(f"{target}/status", params=params, headers=headers).json()["state"] == "not_started"
    with factory() as db:
        assert not db.scalars(select(AnalysisBudget.total)).all()
    assert len(sent) == 0

    @contextmanager
    def prepare(workspace, source):
        yield configured(local, offline), lambda: None

    client.app.state.batch_runner = WebBatchRunner(prepare)
    assert client.post(target, json=params, headers=headers).json() == {"state": "unknown"}
    assert client.get(f"{target}/status", params=params, headers=headers).json() == {"state": "unknown", "result": None}
    assert client.post(target, json=params, headers=headers).json() == {"state": "unknown"}
    assert len(sent) == 1


def test_web_analysis_discards_response_if_owner_logs_out_during_body(scoped_batch):
    client, headers, local, factory, url, view = scoped_batch
    began, released = Event(), Event()

    class HeldBody(httpx.SyncByteStream):
        def __iter__(self):
            began.set()
            assert released.wait(12)
            yield result_bytes(local.approval)

    @contextmanager
    def prepare(workspace, source):
        yield configured(local, lambda _: httpx.Response(200, stream=HeldBody())), lambda: None

    client.app.state.batch_runner = WebBatchRunner(prepare)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.post, f"{url}/{view['batch_id']}/analysis", json={"version": view["version"]}, headers=headers)
        try:
            assert began.wait(10)
            assert client.delete("/session", headers=headers).status_code == 204
        finally:
            released.set()
        assert first.result().status_code == 401
    with factory() as db:
        assert db.scalars(select(BatchAnalysisAttempt.state)).one() == "discarded"
        assert db.scalars(select(AnalysisBudget.total)).one() == 30
        assert not db.scalars(select(BatchAnalysisResult.id)).all()


@pytest.mark.parametrize("change", ["batch", "project", "uncited_input"])
def test_batch_handoff_is_pinned_to_the_preview_and_its_inputs(scoped_batch, change):
    client, headers, local, factory, url, view = scoped_batch
    ready = run(configured(local, lambda _: httpx.Response(200, content=result_bytes(local.approval))), factory, view)
    assert ready.state == "ready" and ready.result_id is not None
    target = f"{url}/{view['batch_id']}/handoff"
    payload = {
        "version": view["version"], "result_id": str(ready.result_id),
        "snapshot_id": f"{local.approval.project_id}:{local.approval.project_revision}", "mode": "draft",
    }
    with TestClient(client.app, base_url=str(client.base_url)) as other:
        assert other.post(target, json=payload).status_code == 401
    assert client.post(target, json=payload).status_code == 403
    prepared = client.post(target, json=payload, headers=headers)
    assert prepared.status_code == 200 and prepared.headers["Cache-Control"] == "no-store"
    assert prepared.headers["X-Second-Brain-Access-Until"]
    draft = prepared.json()
    assert [section["title"] for section in draft["sections"]] == ["Цель", "Что сверить", "Критерий проверки", "Границы"]
    assert "## Критерий проверки" in draft["markdown"]
    assert not any(item in draft["markdown"] for item in ("https://", "Synthetic note 101", view["batch_id"], view["source_id"]))
    copy = {**payload, "expected_hash": draft["hash"]}
    assert client.post(target, json=copy, headers=headers).json() == draft
    assert client.post(target, json={**copy, "expected_hash": "0" * 64}, headers=headers).status_code == 409

    if change == "batch":
        _, command = preview_command(client, headers, url, {"action": "split", "batch": address(view), "before_message_id": 102})
        assert client.post(f"{url}/operations", headers=headers, json=command).status_code == 201
    elif change == "project":
        assert client.put(f"/projects/{local.approval.project_id}", headers=headers, json={
            "name": "Changed synthetic project", "question": "Can another example be evaluated?",
        }).status_code == 200
    else:
        selection = local.approval.selection
        journal = local.settings.revocations.open(selection.workspace_id)
        journal.record_publication("supergroup", selection.peer_id, 106, (), now=datetime.now(UTC))

    rejected = client.post(target, json=copy, headers=headers)
    assert rejected.status_code == (404 if change == "uncited_input" else 409)
    assert "markdown" not in rejected.json()
    with factory() as db:
        assert db.scalars(select(AnalysisBudget.total)).one() == 30
        assert not db.scalars(select(ProposalContent.revision_id)).all()


def test_joint_analysis_reads_every_message_and_keeps_versioned_citations(scoped_batch, capture_context):
    client, headers, local, factory, url, view = scoped_batch
    calls = []

    def respond(request):
        calls.append(request)
        body = json.loads(request.content)
        data = json.loads(body["input"])
        assert body["store"] is False and body["tools"] == []
        assert [row["id"] for row in data["projects"]] == [str(local.approval.project_id)]
        assert [(row["number"], row["message"]) for row in data["fragments"]] == [(1, 1), (2, 2), (3, 3), (4, 4)]
        assert [row["text"].splitlines()[0] for row in data["fragments"]] == [
            f"Synthetic note {message}" for message in (101, 102, 106, 108)
        ]
        assert all(value not in request.content for value in (
            b"synthetic-secret", b"example.invalid/synthetic-link", b"https://t.me/",
            view["source_id"].encode(), view["batch_id"].encode(),
        ))
        return httpx.Response(200, content=result_bytes(local.approval))

    local = configured(local, respond)
    first = run(local, factory, view)
    assert first.state == "ready" and first.result_id is not None
    assert run(local, factory, view) == replace(first, repeated=True)
    assert len(calls) == 1
    read_url = f"{url}/{view['batch_id']}/analysis"
    params = {"version": view["version"]}
    with TestClient(client.app, base_url=str(client.base_url)) as anonymous:
        assert anonymous.get(read_url, params=params).status_code == 401
    read = client.get(read_url, headers=headers, params=params)
    assert read.status_code == 200 and read.headers["Cache-Control"] == "no-store"
    assert read.json()["id"] == str(first.result_id) and read.json()["current"]
    evidence = read.json()["finding"]["evidence"]
    for quote, message in zip(evidence, view["messages"][:2], strict=True):
        assert (quote["message_id"], quote["revision_id"], quote["origin"]) == (
            message["message_id"], message["revision_id"], message["origin"],
        )
        assert quote["quote"] == message["text"][quote["start"]:quote["end"]]
    with factory() as db:
        assert len(db.scalars(select(BatchAnalysisInput.capture_id)).all()) == 4
        assert db.scalars(select(AnalysisBudget.total)).one() == 30
        stored = db.scalars(select(BatchAnalysisResult.body)).one()
        assert all(set(span) == {"member", "start", "end"} for span in stored["evidence"])
        assert not db.scalars(select(ProposalContent.revision_id)).all()

    _, command = preview_command(client, headers, url, {"action": "split", "batch": address(view), "before_message_id": 102})
    changed = client.post(f"{url}/operations", headers=headers, json=command)
    assert changed.status_code == 201
    older = client.get(read_url, headers=headers, params=params)
    assert older.status_code == 200 and older.json()["current"] is False
    assert older.json()["finding"]["evidence"] == evidence
    assert client.get(read_url, headers=headers, params={"version": changed.json()["first"]["version"]}).status_code == 404

    # An uncited message is still an input. A deletion cuts access before physical cleanup.
    selection = local.approval.selection
    journal = local.settings.revocations.open(selection.workspace_id)
    entry = journal.record_publication("supergroup", selection.peer_id, 106, (), now=datetime.now(UTC))
    assert client.get(read_url, headers=headers, params=params).status_code == 404
    admin = fixture_admin(capture_context)
    try:
        with sessionmaker(admin).begin() as db:
            apply_publication_deletion(db, journal, entry)
    finally:
        admin.dispose()
    with factory() as db:
        assert not db.scalars(select(BatchAnalysisResult.id)).all()
        assert not db.scalars(select(BatchAnalysisInput.capture_id)).all()


@pytest.mark.parametrize("failure", ["uncertain", "unsent", "invalid_quote", "revised"])
def test_attempt_never_repeats_ambiguous_submission_or_saves_stale_result(scoped_batch, private_batch, failure):
    client, headers, local, factory, url, view = scoped_batch
    _, _, engine, config, approval, at = private_batch
    calls = []

    class EditAfterHeaders(httpx.SyncByteStream):
        def __iter__(self):
            import_posts(engine, config, approval, telegram_posts(approval, at, edit_at=at + timedelta(hours=5)))
            yield result_bytes(approval)

    def respond(request):
        calls.append(request)
        if failure == "uncertain":
            raise httpx.ReadTimeout("synthetic unknown transport state")
        if failure == "unsent":
            raise httpx.ConnectError("synthetic no connection")
        if failure == "invalid_quote":
            quote = [{"fragment": 1, "quote": "Synthetic note 101 Synthetic note 102"}]
            return httpx.Response(200, content=result_bytes(approval, evidence=quote))
        return httpx.Response(200, stream=EditAfterHeaders())

    local = configured(local, respond)
    error, state = {
        "uncertain": (ProviderUnavailable, "unknown"), "unsent": (SubmissionDenied, "retryable"),
        "invalid_quote": (AnalysisInvalid, "discarded"), "revised": (ProbeUnavailable, "discarded"),
    }[failure]
    with pytest.raises(error):
        run(local, factory, view)
    with factory() as db:
        assert db.scalars(select(BatchAnalysisAttempt.state)).one() == state
        total = db.scalars(select(AnalysisBudget.total)).one()
        assert (total > 30 if failure == "uncertain" else total == (0 if failure == "unsent" else 30))
        assert not db.scalars(select(BatchAnalysisResult.id)).all()
    assert client.get(f"{url}/{view['batch_id']}/analysis", headers=headers, params={"version": view["version"]}).status_code == 404
    if failure == "revised":
        with pytest.raises(ProbeUnavailable):
            run(local, factory, view)
    elif failure == "unsent":
        retried = configured(local, lambda _: httpx.Response(200, content=result_bytes(approval)))
        assert run(retried, factory, view).state == "ready"
    else:
        assert run(local, factory, view).state == state
    assert len(calls) == 1


def test_revised_retention_removes_result_while_material_is_available(scoped_batch, capture_context, monkeypatch):
    client, headers, local, factory, url, view = scoped_batch
    approval = local.approval
    local = configured(local, lambda _: httpx.Response(200, content=result_bytes(approval)))
    assert run(local, factory, view).state == "ready"
    approved(capture_context, rules(derived_seconds=1), version=approval.retention_version)
    observed = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (observed + timedelta(seconds=2)).astimezone(tz)

    read_url = f"{url}/{view['batch_id']}"
    with monkeypatch.context() as patch:
        patch.setattr("second_brain.telegram.batch_store.datetime", Clock)
        patch.setattr("second_brain.retention_sweep.datetime", Clock)
        assert client.get(read_url, headers=headers).status_code == 200
        assert client.get(f"{read_url}/analysis", headers=headers, params={"version": view["version"]}).status_code == 404
        admin = fixture_admin(capture_context)
        try:
            selection = approval.selection
            assert sweep_local_source(sessionmaker(admin), local.settings.revocations, selection.workspace_id,
                                      selection.source_id) == 0
        finally:
            admin.dispose()
    with factory() as db:
        assert db.scalars(select(Capture.id).where(Capture.source_id == approval.selection.source_id)).all()
        assert not db.scalars(select(BatchAnalysisResult.id)).all()


@pytest.mark.parametrize("boundary", ["submission", "commit"])
def test_deadline_is_checked_at_boundary_after_loading_target(scoped_batch, monkeypatch, boundary):
    _, _, local, factory, _, view = scoped_batch
    observed = datetime.now(UTC)
    calls = []
    checks = 0

    class Clock(datetime):
        instant = observed

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    real_load = batch_analysis.load_target

    def advance_after_loading(*args):
        nonlocal checks
        loaded = real_load(*args)
        checks += 1
        if checks == (3 if boundary == "submission" else 5):
            Clock.instant = loaded.scope.read_until
        return loaded

    def respond(request):
        calls.append(request)
        return httpx.Response(200, content=result_bytes(local.approval))

    monkeypatch.setattr(batch_analysis, "datetime", Clock)
    monkeypatch.setattr(batch_analysis, "load_target", advance_after_loading)
    local = configured(local, respond)
    with pytest.raises(SubmissionDenied if boundary == "submission" else ProbeUnavailable):
        run(local, factory, view)
    with factory() as db:
        assert not db.scalars(select(BatchAnalysisResult.id)).all()
        assert db.scalars(select(AnalysisBudget.total)).one() == (0 if boundary == "submission" else 30)
        assert db.scalars(select(BatchAnalysisAttempt.state)).one() == ("retryable" if boundary == "submission" else "discarded")
    assert len(calls) == (0 if boundary == "submission" else 1)
