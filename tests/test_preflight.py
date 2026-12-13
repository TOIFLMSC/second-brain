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
from sqlalchemy.orm import Session
from test_analysis import FixtureProvider
from test_inbox import fixture_admin
from test_personal_bot import BOT, CHAT
from test_personal_delivery import prepared
from test_sources import grant, register, sources

from second_brain import preflight
from second_brain.analysis.provider import AnalysisRuntime, OpenAIProvider
from second_brain.backup import Manifest, seal
from second_brain.capture_models import Cursor, Grant
from second_brain.preflight import (
    DatabaseIdentity,
    PilotSelection,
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
