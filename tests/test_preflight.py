import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest
from alembic.util.exc import CommandError
from sqlalchemy import select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session
from test_analysis import FixtureProvider, enqueue
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT
from test_personal_delivery import prepared
from test_retention import approved, rules
from test_retention_sweep import run_sweep
from test_revocation import stored_reference
from test_sources import grant, register, sources

from second_brain import preflight
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.backup import Manifest, seal
from second_brain.capture_models import Cursor, Grant
from second_brain.pilot_approval import PilotApproval, PilotSourceScope
from second_brain.preflight import (
    DatabaseIdentity,
    PilotSelection,
    approval_checks,
    main,
    provider_ready,
    recipient_ready,
    recovery_ready,
    source_ready,
)
from second_brain.restore_proof import (
    RestoreProof,
    RestoreProofError,
    read_restore_proof,
    write_restore_proof,
)
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revocation_models import RetentionMaintenancePass
from second_brain.source_access import lock_source
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.models import TelegramBinding

linked_scenario = prepared
source_directory = sources


def selection_for(workspace_id, **changes):
    return PilotSelection.model_validate({
        "workspace_id": workspace_id, "source_id": uuid4(), "policy_ref": uuid4(), "peer_id": 3210, "generation": 1,
        "bot_id": BOT.bot_id, "owner_user_id": BOT.owner_user_id, "chat_id": CHAT, "link_id": uuid4(), **changes,
    })


def test_missing_grant_wrong_generation_and_additional_source_block_pilot(capture_context, source_directory):
    selected = register(source_directory)
    _, _, engine, _ = capture_context
    with Session(engine) as db:
        binding = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == UUID(selected["id"]))).one()
        options = selection_for(
            binding.workspace_id, source_id=binding.source_id, policy_ref=binding.policy_ref,
            peer_id=binding.peer_id, generation=binding.generation,
        )
        snapshot, now = JournalSnapshot(0, ()), datetime.now(UTC)
        assert not source_ready(db, options, snapshot, now=now)
        assert not db.dirty
    grant(capture_context, selected["id"], "analyze")
    with Session(engine) as db:
        assert source_ready(db, options, snapshot, now=now)
        assert not source_ready(db, options.model_copy(update={"generation": options.generation + 1}), snapshot, now=now)
        assert not source_ready(db, options, replace(snapshot, scope_denials=frozenset({options.source_id})), now=now)
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Cursor).where(Cursor.source_id == options.source_id).values(generation=options.generation + 1))
        with Session(engine) as db:
            assert not source_ready(db, options, snapshot, now=now)
        with admin.begin() as conn:
            conn.execute(update(Cursor).where(Cursor.source_id == options.source_id).values(generation=options.generation))
    finally:
        admin.dispose()
    second = register(source_directory, topic_id="42")
    grant(capture_context, second["id"], "reference")
    with Session(engine) as db:
        assert not source_ready(db, options, snapshot, now=datetime.now(UTC))
    admin = fixture_admin(capture_context)
    try:
        future = datetime.now(UTC) + timedelta(minutes=5)
        with admin.begin() as conn:
            conn.execute(update(Grant).where(Grant.source_id == UUID(second["id"])).values(
                starts_at=future, expires_at=future + timedelta(days=1),
            ))
        with Session(engine) as db:
            assert not source_ready(db, options, snapshot, now=future - timedelta(minutes=5))
    finally:
        admin.dispose()


def test_expired_scope_is_rechecked_in_a_new_session(capture_context, source_directory):
    selected = register(source_directory)
    grant(capture_context, selected["id"], "analyze")
    _, _, engine, _ = capture_context
    now = datetime.now(UTC)
    with Session(engine) as db:
        binding = db.scalars(select(TelegramBinding).where(TelegramBinding.source_id == UUID(selected["id"]))).one()
        options = selection_for(
            binding.workspace_id, source_id=binding.source_id, policy_ref=binding.policy_ref,
            peer_id=binding.peer_id, generation=binding.generation,
        )
        stored = db.get(Grant, (options.workspace_id, options.source_id, options.policy_ref))
        assert stored is not None
        expires = stored.expires_at
        assert source_ready(db, options, JournalSnapshot(0, ()), now=now)
    with Session(engine) as restarted:
        assert not source_ready(restarted, options, JournalSnapshot(0, ()), now=expires)


def test_wrong_recipient_or_old_pairing_blocks_pilot(linked_scenario):
    _, _, engine, workspace, link, *_ = linked_scenario
    options = selection_for(workspace, link_id=UUID(link["link_id"]))
    with Session(engine) as db:
        assert recipient_ready(db, options, BOT)
        for edits in (
            {"chat_id": CHAT + 1}, {"link_id": uuid4()},
            {"owner_user_id": BOT.owner_user_id + 1}, {"bot_id": BOT.bot_id + 1},
        ):
            assert not recipient_ready(db, options.model_copy(update=edits), BOT)
        assert not recipient_ready(db, options, None)


def test_fake_provider_and_multiple_hosted_sources_do_not_pass():
    selected = uuid4()
    options = {"daily_token_limit": 30_000, "hosted_sources": frozenset({selected})}
    assert not provider_ready(AnalysisRuntime(FixtureProvider(), **options), selected)
    emulated = OpenAIProvider("synthetic-value", "fixture-model", transport=httpx.MockTransport(
        lambda _: pytest.fail("Preflight made an unexpected provider request"),
    ))
    assert not provider_ready(AnalysisRuntime(emulated, **options), selected)
    live = replace(AnalysisRuntime(emulated, **options), provider=OpenAIProvider("synthetic-value", "fixture-model"))
    assert provider_ready(live, selected)
    assert not provider_ready(replace(live, daily_token_limit=123), selected)
    assert not provider_ready(replace(live, hosted_sources=frozenset({selected, uuid4()})), selected)


@pytest.mark.parametrize("variable", ["OPENAI_API_KEY", "SECOND_BRAIN_OPENAI_MODEL"])
def test_whitespace_provider_settings_do_not_pass(variable, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_ANALYSIS_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-value")
    monkeypatch.setenv("SECOND_BRAIN_OPENAI_MODEL", "fixture-model")
    monkeypatch.setenv("SECOND_BRAIN_ANALYSIS_DAILY_TOKEN_LIMIT", "30000")
    monkeypatch.setenv("SECOND_BRAIN_HOSTED_ANALYSIS_SOURCES", str(uuid4()))
    monkeypatch.setenv(variable, "   ")
    with pytest.raises(ValueError, match="Hosted analysis requires"):
        AnalysisRuntime.from_env()


@pytest.fixture
def recovery(tmp_path):
    now = datetime.now(UTC)
    database = DatabaseIdentity(uuid4(), "synthetic_database", uuid4(), 42, "021_personal_history")
    key = b"fixture-backup-key".ljust(32, b"z")
    backup = tmp_path / "synthetic.sbk"
    proof_file = tmp_path / "synthetic.sbp"
    manifest = Manifest(database.workspace_id, database.journal_id, 41, database.database, now)
    artifact = seal(key, manifest, b"PGDMP synthetic only")
    backup.write_bytes(artifact)
    proof = RestoreProof(
        workspace_id=database.workspace_id, journal_id=database.journal_id, archive_digest=sha256(artifact).hexdigest(),
        epoch=database.epoch, schema_revision=database.schema_revision, completed_at=now,
    )
    return backup, proof_file, key, database, proof, manifest, now


def test_no_restore_drill_and_tampered_proof_fail(recovery):
    backup, proof_file, key, database, proof, _, now = recovery
    with pytest.raises(RestoreProofError):
        recovery_ready(backup, proof_file, key, database, now=now)
    write_restore_proof(proof_file, key, proof)
    with pytest.raises(FileExistsError):
        write_restore_proof(proof_file, key, proof)
    assert read_restore_proof(proof_file, key) == proof
    assert recovery_ready(backup, proof_file, key, database, now=now)
    body = proof_file.read_bytes()
    proof_file.write_bytes(body[:-1] + bytes([body[-1] ^ 1]))
    with pytest.raises(RestoreProofError):
        recovery_ready(backup, proof_file, key, database, now=now)


def test_unapproved_or_incomplete_sweep_leaves_no_maintenance_pass(capture_context):
    _, _, engine, _ = capture_context
    enqueue(capture_context)
    scope = stored_reference(capture_context).scope
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db:
        assert db.get(RetentionMaintenancePass, scope.workspace_id) is None
    approved(capture_context, rules())
    with Session(engine) as db, db.begin():
        lock_source(db, scope.workspace_id, scope.source_id)
        assert run_sweep(capture_context) == (0, 1)
        assert db.get(RetentionMaintenancePass, scope.workspace_id) is None
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db:
        passed = db.get(RetentionMaintenancePass, scope.workspace_id)
        assert passed is not None and passed.policy_version == 1 and passed.started_at <= passed.completed_at
        with pytest.raises(ProgrammingError):
            db.execute(update(RetentionMaintenancePass).values(policy_version=2))


@pytest.fixture
def local_approval(tmp_path, recovery):
    _, _, _, database, _, _, now = recovery
    selection = selection_for(database.workspace_id)
    project_id = uuid4()
    scope = PilotSourceScope.model_validate({
        "username": "synthetic_source", "peer_kind": "channel", "role": "collection",
        "topic_id": None, "owner_id": 821154, "allowed_authors": (), "since": now - timedelta(days=1),
        "grant_starts_at": now - timedelta(days=1), "grant_expires_at": now + timedelta(days=1),
    })
    policy_digest = rules().digest
    approval = PilotApproval.model_validate({
        "selection": selection, "journal_id": database.journal_id, "source_scope": scope,
        "reader_user_id": 821154, "message_ids": [123, 124], "consent_reference": "synthetic-consent-record",
        "project_id": project_id, "project_revision": 2, "project_digest": "b" * 64,
        "retention_version": 3, "retention_digest": policy_digest,
        "sweep_interval_seconds": 600, "encrypted_storage_reference": "synthetic-storage-record",
        "budget": {"provider": "openai", "model": "fixture-openai", "daily_token_limit": 30000, "currency": "USD",
                   "daily_minor_units": 100, "accounting_reference": "synthetic-billing-record"},
        "approved_at": now - timedelta(minutes=10), "expires_at": now + timedelta(days=1),
    })
    database = replace(
        database, source_scope=scope, hosted_projects=((project_id, 2, "b" * 64),),
        retention=(3, policy_digest, now - timedelta(minutes=5)),
        maintenance=(3, now - timedelta(minutes=1), now),
        pilot_grant_digest=approval.digest,
        pilot_grant_limits=(approval.message_ids, project_id, 2, approval.project_digest, approval.expires_at,
                            approval.retention_version, approval.retention_digest),
    )
    runtime = AnalysisRuntime(OpenAIProvider("synthetic-value", "fixture-openai"), 30000, frozenset({selection.source_id}))
    path = tmp_path / "owner-approval.json"
    path.write_text(approval.model_dump_json(), encoding="utf-8")
    return selection, path, database, runtime, now


@pytest.mark.parametrize("drift", [
    "none", "old_sweep", "policy_digest", "additional_project", "project_revision", "source_scope", "selection",
    "approval_expired", "reader_features", "provider_model", "budget", "storage", "missing", "malformed",
    "rewritten_project", "deleted_message", "reader_identity", "nested_document", "unset_provider", "empty_reference",
    "numeric_time", "numeric_time_string", "unissued_grant", "stored_messages_changed",
])
def test_local_checks_require_the_exact_current_approval(local_approval, drift):
    selection, path, database, runtime, now = local_approval
    text_only, storage_checked = True, True
    if drift == "old_sweep":
        database = replace(database, maintenance=(3, now - timedelta(minutes=15), now))
    elif drift == "policy_digest":
        database = replace(database, retention=(3, "0" * 64, now - timedelta(minutes=5)))
    elif drift == "additional_project":
        database = replace(database, hosted_projects=(*database.hosted_projects, (uuid4(), 1, "b" * 64)))
    elif drift == "project_revision":
        database = replace(database, hosted_projects=((database.hosted_projects[0][0], 3, "b" * 64),))
    elif drift == "rewritten_project":
        database = replace(database, hosted_projects=((database.hosted_projects[0][0], 2, "f" * 64),))
    elif drift == "deleted_message":
        database = replace(database, deleted_message_ids=frozenset({123}))
    elif drift == "unissued_grant":
        database = replace(database, pilot_grant_digest=None)
    elif drift == "stored_messages_changed":
        database = replace(database, pilot_grant_limits=((124, 125), *database.pilot_grant_limits[1:]))
    elif drift == "source_scope":
        database = replace(database, source_scope=database.source_scope.model_copy(update={"topic_id": 12}))
    elif drift == "selection":
        selection = selection.model_copy(update={"link_id": uuid4()})
    elif drift == "approval_expired":
        now += timedelta(days=1)
    elif drift == "reader_features":
        text_only = False
    elif drift == "provider_model":
        runtime = replace(runtime, provider=OpenAIProvider("synthetic-value", "other-model"))
    elif drift == "budget":
        runtime = replace(runtime, daily_token_limit=30001)
    elif drift == "storage":
        storage_checked = False
    elif drift == "missing":
        path = None
    elif drift == "malformed":
        path.write_text('{"reader_user_id":1,"reader_user_id":2}', encoding="utf-8")
    elif drift == "nested_document":
        path.write_text("[" * 3100 + "]" * 3100, encoding="utf-8")
    elif drift in ("reader_identity", "unset_provider", "empty_reference", "numeric_time", "numeric_time_string"):
        document = json.loads(path.read_text(encoding="utf-8"))
        if drift == "reader_identity":
            document["reader_user_id"] += 1
        elif drift == "unset_provider":
            document["budget"].pop("provider")
        elif drift == "empty_reference":
            document["consent_reference"] = "\0"
        elif drift == "numeric_time":
            document["approved_at"] = int(now.timestamp())
        else:
            document["approved_at"] = str(int(now.timestamp()))
        path.write_text(json.dumps(document), encoding="utf-8")
    states = {item.state for item in approval_checks(
        path, selection, database, runtime, now=now, storage_checked=storage_checked, text_only=text_only,
    )}
    if drift == "none":
        assert states == {"pass"}
    elif drift == "missing":
        assert states == {"pending"}
    else:
        assert "blocked" in states


@pytest.mark.parametrize("expires_during_recovery, stage, expected_exit, local_ready", [
    (False, ["--stage", "local"], 0, True), (True, ["--stage", "local"], 1, False), (False, [], 1, True),
])
def test_local_preflight_has_no_external_calls_and_keeps_live_check_pending(
    local_approval, recovery, tmp_path, monkeypatch, capsys, expires_during_recovery, stage, expected_exit, local_ready,
):
    selection, approval_path, database, runtime, now = local_approval
    backup, proof_file, key, _, restore_proof, _, _ = recovery
    write_restore_proof(proof_file, key, restore_proof)
    key_path = tmp_path / "backup.key"
    key_path.write_bytes(key)
    path = tmp_path / "selection.json"
    path.write_text(selection.model_dump_json(), encoding="utf-8")
    for name in tuple(os.environ):
        if name.startswith("SECOND_BRAIN_") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name)
    monkeypatch.setenv("SECOND_BRAIN_DATABASE_URL", "postgresql+psycopg://sb_runtime@127.0.0.1/synthetic")
    monkeypatch.setenv("SECOND_BRAIN_PERSONAL_BOT_TOKEN", f"{BOT.bot_id}:" + "0" * 22)
    monkeypatch.setattr(BotConfig, "from_env", classmethod(lambda cls: BOT))
    monkeypatch.setattr(preflight, "inspect_database", lambda *a: ([preflight.check("runtime_database", True)], database))
    monkeypatch.setattr(preflight, "telegram_files_ready", lambda _: [preflight.check("separate_keys", True)])
    monkeypatch.setattr(AnalysisRuntime, "from_env", classmethod(lambda cls: runtime))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("Preflight attempted an external request"))
    if expires_during_recovery:
        restore_evidence = preflight.verified_restore

        class AfterExpiry(datetime):
            @classmethod
            def now(cls, tz=None):
                return (now + timedelta(days=1, seconds=1)).astimezone(tz)

        def finish_after_expiry(*args):
            restored = restore_evidence(*args)
            monkeypatch.setattr(preflight, "datetime", AfterExpiry)
            return restored

        monkeypatch.setattr(preflight, "verified_restore", finish_after_expiry)
    monkeypatch.setattr(sys, "argv", [
        "preflight", "--profile", "pilot", *stage, "--selection", str(path),
        "--approval", str(approval_path), "--backup", str(backup), "--restore-proof", str(proof_file),
        "--backup-key-file", str(key_path),
    ])
    with pytest.raises(SystemExit) as stopped:
        main()
    report = json.loads(capsys.readouterr().out)
    assert stopped.value.code == expected_exit
    assert report["local_ready"] is local_ready and not report["ready"]
    assert {"name": "live_endpoint_verification", "state": "pending"} in report["checks"]


def test_preflight_validates_archive_identity_freshness_and_journal_epoch(recovery):
    backup, proof_file, key, identity, proof, manifest, now = recovery
    write_restore_proof(proof_file, key, proof)
    assert recovery_ready(backup, proof_file, key, identity, now=now)
    assert not recovery_ready(backup, proof_file, key, replace(identity, epoch=identity.epoch + 1), now=now)
    assert not recovery_ready(backup, proof_file, key, replace(identity, schema_revision="001_owner"), now=now)
    assert not recovery_ready(backup, proof_file, key, identity, now=now + timedelta(days=1, seconds=1))
    backup.write_bytes(seal(key, manifest, b"PGDMP different synthetic payload"))
    assert not recovery_ready(backup, proof_file, key, identity, now=now)


def test_preflight_cli_does_not_expose_values_and_never_uses_synthetic_settings(tmp_path, monkeypatch, capsys):
    for name in tuple(os.environ):
        if name.startswith("SECOND_BRAIN_") or name == "OPENAI_API_KEY":
            monkeypatch.delenv(name)
    path = tmp_path / "selection.json"
    path.write_text(selection_for(uuid4()).model_dump_json(), encoding="utf-8")
    runtime_url = "postgresql+psycopg://sb_runtime:fixture-private-text@127.0.0.1:19876/fixture_source_test"
    monkeypatch.setenv("SECOND_BRAIN_DATABASE_URL", runtime_url)
    monkeypatch.setenv("SECOND_BRAIN_ENABLE_SYNTHETIC_PROPOSALS", "1")
    monkeypatch.setattr(sys, "argv", [
        "preflight", "--profile", "pilot", "--selection", str(path),
        "--backup", str(tmp_path / "backup.sbk"), "--restore-proof", str(tmp_path / "proof.sbp"),
        "--backup-key-file", str(tmp_path / "backup.key"),
    ])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "fixture-private-text" not in captured.out and str(path) not in captured.out and not captured.err
    report = json.loads(captured.out)
    checks = {item["name"]: item["state"] for item in report["checks"]}
    assert report["ready"] is False
    assert checks["runtime_database"] == "blocked"
    assert checks["recent_isolated_restore"] == "blocked"
    assert checks["retention_approval_and_enforcement"] == "pending"

    def missing_revision(*_):
        raise CommandError("Unexpected local fixture path")

    monkeypatch.setattr(preflight, "inspect_database", missing_revision)
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "Unexpected local fixture path" not in captured.out and not captured.err
    assert {"name": "runtime_database", "state": "blocked"} in json.loads(captured.out)["checks"]
