import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from conftest import native_backup_databases, seeded_capture
from sqlalchemy import select
from sqlalchemy.orm import Session
from telethon.crypto import AuthKey
from telethon.sessions import StringSession
from test_pilot_analysis import configured
from test_pilot_analysis import directory_fixture as shared_directory
from test_pilot_analysis import pilot_setup as shared_pilot
from test_pilot_analysis import scoped_pilot as shared_scoped_pilot
from test_retention_sweep import run_sweep
from test_telegram_batch_analysis import private_batch, result_bytes, run, scoped_batch
from test_telegram_batches import visible_batches

from second_brain import preflight
from second_brain.backup import create_key, read_key, restore_backup, write_backup
from second_brain.capture_models import Document
from second_brain.telegram.batch_analysis_models import BatchAnalysisInput, BatchAnalysisResult
from second_brain.telegram.scoped_client import ScopedTelegramClient
from second_brain.telegram.session_file import SessionFile

directory_fixture = shared_directory
pilot_setup = shared_pilot
scoped_pilot = shared_scoped_pilot
__all__ = ["private_batch", "scoped_batch"]


@pytest.fixture
def backup_databases():
    with native_backup_databases() as databases:
        yield databases


@pytest.fixture
def capture_context(backup_databases, tmp_path):
    _, _, _, runtime, _ = backup_databases
    with seeded_capture(runtime, tmp_path) as context:
        yield context


def test_native_pilot_preflight_requires_a_real_restore(
    backup_databases, capture_context, scoped_pilot, monkeypatch, tmp_path, capsys,
):
    _, source, target, runtime, bin_dir = backup_databases
    local, _, journal = scoped_pilot
    approval, bot = local.approval, local.bot
    assert run_sweep(capture_context)[1] == 0
    selection_file, approval_file, archive, proof, backup_key, session_key, bridge_key, session_file = (
        tmp_path / name for name in (
            "selection.json", "approval.json", "snapshot.sbk", "restore.sbp", "backup.key",
            "session.key", "bridge.key", "synthetic.session",
        )
    )
    selection_file.write_text(approval.selection.model_dump_json(), encoding="utf-8")
    approval_file.write_text(approval.model_dump_json(), encoding="utf-8")
    for path in (backup_key, session_key, bridge_key):
        create_key(path)

    session = StringSession()
    session.set_dc(2, "192.0.2.1", 443)
    session.auth_key = AuthKey(b"\x11" * 256)
    SessionFile(session_file, session_key).write(session.save())

    for name in tuple(os.environ):
        if name.startswith("SECOND_BRAIN_") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name)
    config = {
        "SECOND_BRAIN_DATABASE_URL": runtime,
        "SECOND_BRAIN_REVOCATION_JOURNAL": str(journal.path),
        "SECOND_BRAIN_REVOCATION_JOURNAL_ID": str(journal.journal_id),
        "SECOND_BRAIN_PERSONAL_BOT_ID": str(bot.bot_id),
        "SECOND_BRAIN_PERSONAL_BOT_USERNAME": bot.username,
        "SECOND_BRAIN_PERSONAL_BOT_OWNER_ID": str(bot.owner_user_id),
        "SECOND_BRAIN_PERSONAL_BOT_TOKEN": local.bot_credential,
        "SECOND_BRAIN_TELEGRAM_API_ID": "101",
        "SECOND_BRAIN_TELEGRAM_API_HASH": "a" * 32,
        "SECOND_BRAIN_TELEGRAM_SESSION_FILE": str(session_file),
        "SECOND_BRAIN_TELEGRAM_SESSION_KEY_FILE": str(session_key),
        "SECOND_BRAIN_TELEGRAM_BRIDGE_PORT": "8741",
        "SECOND_BRAIN_TELEGRAM_BRIDGE_KEY_FILE": str(bridge_key),
        "SECOND_BRAIN_ANALYSIS_PROVIDER": "openai",
        "SECOND_BRAIN_OPENAI_MODEL": approval.budget.model,
        "SECOND_BRAIN_ANALYSIS_DAILY_TOKEN_LIMIT": str(approval.budget.daily_token_limit),
        "SECOND_BRAIN_HOSTED_ANALYSIS_SOURCES": str(approval.selection.source_id),
        "OPENAI_API_KEY": "synthetic-preflight-key",
    }
    for name, value in config.items():
        monkeypatch.setenv(name, value)

    def deny_network(*_, **__):
        pytest.fail("Local preflight attempted an external request")

    monkeypatch.setattr(ScopedTelegramClient, "connect", deny_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny_network)

    def run_preflight(stage):
        monkeypatch.setattr(sys, "argv", [
            "preflight", "--profile", "pilot", "--stage", stage, "--selection", str(selection_file),
            "--approval", str(approval_file), "--backup", str(archive), "--restore-proof", str(proof),
            "--backup-key-file", str(backup_key),
        ])
        with pytest.raises(SystemExit) as stopped:
            preflight.main()
        output = capsys.readouterr().out
        assert local.bot_credential not in output and config["OPENAI_API_KEY"] not in output
        report = json.loads(output)
        return stopped.value.code, report, {row["name"]: row["state"] for row in report["checks"]}

    key = read_key(backup_key)
    manifest = write_backup(source.url.render_as_string(hide_password=False), archive, key, journal, bin_dir=bin_dir)
    code, report, gates = run_preflight("local")
    assert code == 1 and not report["local_ready"]
    assert {name: state for name, state in gates.items() if state != "pass"} == {
        "recent_isolated_restore": "blocked",
        "encrypted_storage_and_budget_approval": "blocked",
        "live_endpoint_verification": "pending",
    }
    assert restore_backup(
        target.url.render_as_string(hide_password=False), archive, key, journal,
        minimum_epoch=manifest.epoch, bin_dir=bin_dir, proof_file=proof,
    ) == manifest.epoch
    code, report, gates = run_preflight("local")
    assert code == 0 and report["local_ready"] and not report["ready"]
    assert {name: state for name, state in gates.items() if state != "pass"} == {
        "live_endpoint_verification": "pending",
    }
    code, report, _ = run_preflight("live")
    assert code == 1 and report["local_ready"] and not report["ready"]

    for privilege, table, needed in (
        ("UPDATE (body)", "telegram_batch_analysis_results", False),
        ("TRIGGER", "telegram_batch_analysis_results", False),
        ("UPDATE (project_revision)", "telegram_batch_analysis_attempts", False),
        ("INSERT", "telegram_batch_analysis_inputs", True),
        ("UPDATE (state)", "telegram_batch_analysis_attempts", True),
    ):
        apply, undo = ("REVOKE", "GRANT") if needed else ("GRANT", "REVOKE")
        direction = {"GRANT": "TO", "REVOKE": "FROM"}
        with source.begin() as conn:
            conn.exec_driver_sql(f"{apply} {privilege} ON public.{table} {direction[apply]} sb_runtime")
        try:
            code, report, gates = run_preflight("local")
            assert code == 1 and not report["local_ready"] and gates["runtime_database"] == "blocked"
        finally:
            with source.begin() as conn:
                conn.exec_driver_sql(f"{undo} {privilege} ON public.{table} {direction[undo]} sb_runtime")

    assert run_preflight("local")[1]["local_ready"]

    monkeypatch.setenv("SECOND_BRAIN_TELEGRAM_BRIDGE_KEY_FILE", str(session_key))
    code, report, gates = run_preflight("local")
    assert code == 1 and not report["local_ready"] and gates["separate_keys"] == "blocked"


@pytest.mark.parametrize("private_batch", ["paired", "web"], indirect=True)
def test_native_restore_cannot_return_private_analysis_after_losing_an_input(backup_databases, scoped_batch, tmp_path):
    _, source, target, _, bin_dir = backup_databases
    client, headers, local, factory, url, view = scoped_batch
    approval = local.approval
    selection = approval.selection
    settings = replace(local.settings, bootstrap_token=None)
    checks, identity = preflight.inspect_database(settings, selection, local.bot, datetime.now(UTC))
    assert identity is not None and all(check.state == "pass" for check in checks)
    assert any(check.name == "personal_recipient" for check in checks) == (local.bot is not None)
    evaluated = configured(local, lambda _: httpx.Response(200, content=result_bytes(approval)))
    assert run(evaluated, factory, view).state == "ready"
    neighbor = visible_batches(client, headers, url)[(103, 104)]
    quote = [{"fragment": 1, "quote": "Synthetic note 103"}]
    evaluated = configured(local, lambda _: httpx.Response(200, content=result_bytes(approval, evidence=quote)))
    surviving_result = run(evaluated, factory, neighbor).result_id
    assert surviving_result is not None
    with Session(source) as db:
        assert len(db.scalars(select(BatchAnalysisResult.id)).all()) == 2
        assert len(db.scalars(select(BatchAnalysisInput.capture_id)).all()) == 6

    key_path, archive = tmp_path / "backup.key", tmp_path / "snapshot.sbk"
    create_key(key_path)
    key = read_key(key_path)
    journal = local.settings.revocations.open(selection.workspace_id)
    write_backup(source.url.render_as_string(hide_password=False), archive, key, local.settings.revocations, bin_dir=bin_dir)
    # This late reply influenced the result even though neither quote came from it.
    deletion = journal.record_publication("supergroup", selection.peer_id, 106, (), now=datetime.now(UTC))
    assert restore_backup(target.url.render_as_string(hide_password=False), archive, key, local.settings.revocations,
                          minimum_epoch=deletion.epoch, bin_dir=bin_dir) == deletion.epoch
    with Session(target) as db:
        assert db.scalars(select(BatchAnalysisResult.id)).all() == [surviving_result]
        assert db.scalars(select(BatchAnalysisInput.result_id)).all() == [surviving_result, surviving_result]
        surviving = set(db.scalars(select(Document.external_key).where(Document.source_id == selection.source_id)))
        assert "telegram:106" not in surviving and "telegram:101" in surviving
