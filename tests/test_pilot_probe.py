import asyncio
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from telethon import errors, functions, types
from telethon.extensions import BinaryReader
from test_mtproto_adapter import resolved
from test_personal_bot import BOT
from test_pilot_intake import offline_approval as shared_approval
from test_pilot_intake import offline_recovery, point_approval, private_approval

from second_brain import pilot_import, pilot_probe, preflight
from second_brain.analysis.budget import AnalysisBudget
from second_brain.analysis.provider import OpenAIProvider, ProviderUnavailable, SubmissionDenied
from second_brain.db import Owner
from second_brain.pilot_approval import PilotApproval, WebPilotSelection
from second_brain.pilot_endpoint_proof import (
    EndpointCredentials,
    read_endpoint_proof,
    write_endpoint_proof,
)
from second_brain.pilot_probe import (
    ProbeInputs,
    ProbeUnavailable,
    check_current,
    probe_endpoints,
    verify_model,
)
from second_brain.preflight import LocalPilot, RecoveryEvidence
from second_brain.restore_proof import RestoreProof, write_restore_proof

recovery = offline_recovery
offline_approval = shared_approval
point_seed = point_approval


@pytest.fixture
def probe_fixture(capture_context, point_seed, offline_approval):
    client, _, engine, _ = capture_context
    _, _, identity, runtime, _ = offline_approval
    with Session(engine) as db:
        workspace = db.scalars(select(Owner.workspace_id)).one()
    settings = client.app.state.settings
    journal = settings.revocations.open(workspace)
    selection = point_seed.selection.model_copy(update={
        "workspace_id": workspace, "bot_id": BOT.bot_id, "owner_user_id": BOT.owner_user_id, "chat_id": BOT.owner_user_id,
    })
    approval = point_seed.model_copy(update={"selection": selection, "journal_id": journal.journal_id})
    identity = replace(
        identity, workspace_id=workspace, journal_id=journal.journal_id, epoch=journal.snapshot().epoch,
        source_scope=approval.source_scope, pilot_grant_digest=approval.digest,
        pilot_grant_limits=(approval.message_ids, approval.project_id, approval.project_revision, approval.project_digest,
                            approval.expires_at, approval.retention_version, approval.retention_digest),
    )
    credentials = EndpointCredentials(BOT, f"{BOT.bot_id}:" + "0" * 22, 101, "synthetic-api-hash", "")
    local = LocalPilot(
        approval, identity, RecoveryEvidence("a" * 64, datetime.now(UTC) - timedelta(minutes=5)), settings,
        runtime, BOT, credentials.bot_credential, b"fixture-probe-key".ljust(32, b"z"),
    )
    return local, credentials, sessionmaker(engine)


def openai_reply(request):
    assert request.method == "POST" and request.url.path == "/v1/responses"
    body = json.loads(request.content)
    assert body["model"] == "fixture-openai" and body["store"] is False and body["tools"] == []
    assert json.loads(body["input"]) == {"projects": [], "fragments": []}
    return httpx.Response(200, json={
        "status": "completed", "model": "fixture-openai-revision", "usage": {"total_tokens": 30},
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": '{"proposals":[]}'},
        ]}],
    })


def with_model_transport(local, handler):
    runtime = replace(local.runtime, provider=OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(handler)))
    return replace(local, runtime=runtime)


def model_total(factory):
    with factory() as db:
        return db.scalar(select(AnalysisBudget.total))


def test_web_only_probe_verifies_reader_and_provider_without_a_bot(probe_fixture, monkeypatch):
    paired, credentials, factory = probe_fixture
    original = paired.approval.selection
    selection = WebPilotSelection(**original.model_dump(exclude={"bot_id", "owner_user_id", "chat_id", "link_id"}), mode="web")
    web_approval = private_approval(paired.approval).model_copy(update={
        "selection": selection, "encrypted_storage_reference": None, "local_storage_reference": "synthetic private runtime directory",
    })
    web_approval = PilotApproval.model_validate_json(web_approval.model_dump_json())
    web = replace(paired, approval=web_approval, recovery=None, bot=None, bot_credential="")
    web_credentials = replace(credentials, bot=None, bot_credential="", private_invite="https://t.me/+synthetic_invite")
    calls = []

    async def verify_reader(local, supplied, require):
        assert local.approval.selection == selection and supplied == web_credentials
        require()
        calls.append("reader")

    def model_response(request):
        calls.append("model")
        return openai_reply(request)

    def reject_bot(*_):
        pytest.fail("The Web-only approval contacted Bot API")

    monkeypatch.setattr(pilot_probe, "verify_reader", verify_reader)
    monkeypatch.setattr(pilot_probe, "verify_bot", reject_bot)
    web = with_model_transport(web, model_response)
    receipt = asyncio.run(probe_endpoints(web, web_credentials, factory, lambda: None))
    assert calls == ["reader", "model"] and receipt.probe_tokens == 30 and receipt.archive_digest is None
    assert web.proof_matches(receipt, web_credentials, now=receipt.completed_at)
    assert not web.proof_matches(receipt, web_credentials, now=web_approval.expires_at)
    assert not web.proof_matches(receipt, credentials, now=receipt.completed_at)
    assert not paired.proof_matches(receipt, web_credentials, now=receipt.completed_at)
    assert "local_storage_reference" not in paired.approval.model_dump_json()
    assert "encrypted_storage_reference" not in web_approval.model_dump_json()
    with pytest.raises(ValueError, match="requires an exact private topic"):
        PilotApproval.model_validate({**paired.approval.model_dump(), "selection": selection})


@pytest.mark.parametrize("stop_after", ["start", "mtproto", "bot_identity", "success"])
def test_probe_verifies_only_selected_endpoints(probe_fixture, monkeypatch, tmp_path, stop_after):
    local, credentials, factory = probe_fixture
    calls = []

    class FakeReader:
        def __init__(self, _session, _api_id, _api_hash, *, before_rpc, one_shot):
            assert one_shot
            self.before_rpc = before_rpc

        async def connect(self):
            calls.append("connect")

        async def get_me(self):
            await self.before_rpc()
            calls.append("mtproto")
            return SimpleNamespace(id=local.approval.reader_user_id, bot=False)

        async def __call__(self, request):
            await self.before_rpc()
            assert isinstance(request, functions.contacts.ResolveUsernameRequest)
            assert request.username == local.approval.source_scope.username
            calls.append("peer")
            return resolved(creator=True)

        async def disconnect(self):
            return None

    def bot_response(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        assert method == "getMe" and json.loads(request.content) == {}
        result = {"id": BOT.bot_id, "is_bot": True, "username": BOT.username}
        return httpx.Response(200, json={"ok": True, "result": result})

    client_type = httpx.Client

    def mock_client(*args, **kwargs):
        if kwargs.get("base_url", "").startswith("https://api.telegram.org/"):
            kwargs["transport"] = httpx.MockTransport(bot_response)
        return client_type(*args, **kwargs)

    def model_response(request):
        calls.append("model")
        return openai_reply(request)

    def require():
        if stop_after == "start" or stop_after == "mtproto" and "mtproto" in calls or (
            stop_after == "bot_identity" and "getMe" in calls
        ):
            raise ProbeUnavailable("Approval was changed")

    monkeypatch.setattr(pilot_probe, "ScopedTelegramClient", FakeReader)
    monkeypatch.setattr(pilot_probe.httpx, "Client", mock_client)
    local = with_model_transport(local, model_response)
    if stop_after != "success":
        with pytest.raises(ProbeUnavailable):
            asyncio.run(probe_endpoints(local, credentials, factory, require))
        assert calls == {
            "start": [], "mtproto": ["connect", "mtproto"], "bot_identity": ["connect", "mtproto", "peer", "getMe"],
        }[stop_after]
        assert model_total(factory) is None
        return

    proof = asyncio.run(probe_endpoints(local, credentials, factory, require))
    assert calls == ["connect", "mtproto", "peer", "getMe", "model"]
    assert model_total(factory) == proof.probe_tokens == 30
    assert proof.response_model == "fixture-openai-revision"
    file = tmp_path / "probe.sbp"
    write_endpoint_proof(file, local.backup_key, proof)
    assert read_endpoint_proof(file, local.backup_key) == proof
    assert local.proof_matches(proof, credentials, now=proof.completed_at)
    with pytest.raises(FileExistsError):
        write_endpoint_proof(file, local.backup_key, proof)


@pytest.mark.parametrize("failure", ["connect", "unknown", "revoked_before_wire", "lost_during_guard", "day_rollover"])
def test_probe_accounts_for_model_attempts(probe_fixture, monkeypatch, failure):
    local, _, factory = probe_fixture
    submissions = []
    timepoint = datetime.now(UTC)
    checks = 0

    class ProbeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return timepoint.astimezone(tz)

    def mock(request):
        submissions.append(request)
        if failure == "connect":
            raise httpx.ConnectError("Synthetic connect failure")
        if failure == "unknown":
            raise httpx.ReadTimeout("Synthetic timeout")
        pytest.fail("The rejected synthetic request reached the provider")

    def require():
        nonlocal checks, timepoint
        checks += 1
        if checks == 2 and failure == "revoked_before_wire":
            raise ProbeUnavailable("Approval changed")
        if checks == 3 and failure == "lost_during_guard":
            raise ProbeUnavailable("Approval expired during guard acquisition")
        if checks == 2 and failure == "day_rollover":
            timepoint += timedelta(days=1)

    monkeypatch.setattr(pilot_probe, "datetime", ProbeClock)
    local = with_model_transport(local, mock)
    expected_error = ProviderUnavailable if failure == "unknown" else SubmissionDenied
    with pytest.raises(expected_error):
        verify_model(local, factory, require)
    assert len(submissions) == int(failure in ("connect", "unknown"))
    assert model_total(factory) == (
        local.provider.estimate(pilot_probe.AnalysisInput("https://example.invalid", (), ())) if failure == "unknown" else 0
    )


def test_preflight_validates_endpoint_proof_without_network(probe_fixture, monkeypatch, tmp_path):
    local, credentials, _ = probe_fixture
    now = datetime.now(UTC)
    proof = pilot_probe.EndpointProof(
        approval_digest=local.approval.digest, credential_digest=local.credential_digest(credentials),
        archive_digest=local.recovery.archive_digest, journal_id=local.identity.journal_id,
        epoch=local.identity.epoch, schema_revision=local.identity.schema_revision,
        response_model="fixture-openai-revision", probe_tokens=30, completed_at=now,
    )
    path = tmp_path / "endpoints.sbp"
    write_endpoint_proof(path, local.backup_key, proof)
    current = local
    monkeypatch.setattr(preflight, "inspect_local_pilot", lambda *a: ([preflight.check("local", True)], current))
    monkeypatch.setattr(EndpointCredentials, "from_env", classmethod(lambda cls, *_: credentials))
    monkeypatch.setattr(httpx.Client, "send", lambda *_: pytest.fail("Preflight performed a network request"))
    dummy = (path,) * 5
    assert preflight.run_checks(*dummy)[-1].state == "pending"
    assert preflight.run_checks(*dummy, endpoint_file=path)[-1].state == "pass"
    monkeypatch.setattr(pilot_import, "check_current", lambda *_: None)
    assert pilot_import.require_endpoint(local, credentials, ProbeInputs(*dummy), path) is None
    assert not local.proof_matches(proof, replace(credentials, reader_session="rotated"), now=now)
    assert not local.proof_matches(proof, credentials, now=now + preflight.BACKUP_MAX_AGE)
    current = replace(local, identity=replace(local.identity, epoch=local.identity.epoch + 1))
    assert preflight.run_checks(*dummy, endpoint_file=path)[-1].state == "blocked"
    current = local
    original = path.read_bytes()
    path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    assert preflight.run_checks(*dummy, endpoint_file=path)[-1].state == "blocked"
    with pytest.raises(ValueError, match="proof"):
        pilot_import.require_endpoint(local, credentials, ProbeInputs(*dummy), path)


def test_exhausted_budget_stops_before_telegram(probe_fixture, monkeypatch):
    local, credentials, factory = probe_fixture
    with factory.begin() as db:
        db.add(AnalysisBudget(workspace_id=local.identity.workspace_id, day=datetime.now(UTC).date(),
                              total=local.approval.budget.daily_token_limit, background=0))

    async def forbidden(*_):
        pytest.fail("Telegram got a probe without available budget")

    monkeypatch.setattr(pilot_probe, "verify_reader", forbidden)
    with pytest.raises(ProbeUnavailable, match="budget"):
        asyncio.run(probe_endpoints(local, credentials, factory, lambda: None))


@pytest.mark.parametrize("change", [
    "backup", "restore", "recovery_key", "model_key", "passive", "link", "approval", "approval_during_database",
])
def test_probe_rechecks_mutable_local_inputs(probe_fixture, monkeypatch, tmp_path, change):
    local, credentials, _ = probe_fixture
    selection, approval, backup, restore, key_path = (
        tmp_path / name for name in ("selection.json", "approval.json", "backup.sbk", "restore.sbp", "backup.key")
    )
    selection.write_text(local.approval.selection.model_dump_json(), encoding="utf-8")
    approval.write_text(local.approval.model_dump_json(), encoding="utf-8")
    backup.write_bytes(b"synthetic recovery artifact")
    local = replace(local, recovery=replace(local.recovery, archive_digest=sha256(backup.read_bytes()).hexdigest()))
    key_path.write_bytes(local.backup_key)
    write_restore_proof(restore, local.backup_key, RestoreProof(
        workspace_id=local.identity.workspace_id, journal_id=local.identity.journal_id, epoch=local.identity.epoch,
        schema_revision=local.identity.schema_revision, archive_digest=local.recovery.archive_digest, completed_at=datetime.now(UTC),
    ))
    inputs = ProbeInputs(selection, approval, backup, restore, key_path)
    allowed = True
    runtime = local.runtime
    monkeypatch.setattr(pilot_probe, "inspect_database", lambda *a: ([preflight.check("paired", allowed)], local.identity))
    monkeypatch.setattr(pilot_probe, "telegram_files_ready", lambda _: [preflight.check("separate_keys", True)])
    monkeypatch.setattr(pilot_probe.Settings, "from_env", classmethod(lambda cls: local.settings))
    monkeypatch.setattr(pilot_probe.AnalysisRuntime, "from_env", classmethod(lambda cls: runtime))
    monkeypatch.setattr(pilot_probe.BotConfig, "from_env", classmethod(lambda cls: local.bot))
    monkeypatch.setattr(EndpointCredentials, "from_env", classmethod(lambda cls, *_: credentials))
    monkeypatch.delenv("SECOND_BRAIN_TELEGRAM_PASSIVE", raising=False)
    check_current(local, credentials, inputs)
    if change == "backup":
        stat = backup.stat()
        artifact = backup.read_bytes()
        backup.write_bytes(artifact[:-1] + bytes([artifact[-1] ^ 1]))
        os.utime(backup, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "restore":
        restore.unlink()
    elif change == "recovery_key":
        key_path.write_bytes(b"k" * 32)
    elif change == "model_key":
        runtime = replace(runtime, provider=OpenAIProvider("synthetic-rotated-key", "fixture-openai"))
    elif change == "passive":
        monkeypatch.setenv("SECOND_BRAIN_TELEGRAM_PASSIVE", "1")
    elif change == "link":
        allowed = False
    elif change == "approval_during_database":
        def drop_approval(*_):
            approval.unlink()
            return [preflight.check("paired", True)], local.identity

        monkeypatch.setattr(pilot_probe, "inspect_database", drop_approval)
    else:
        approval.write_text(local.approval.model_copy(update={"consent_reference": "synthetic-change"}).model_dump_json(),
                            encoding="utf-8")
    with pytest.raises((ProbeUnavailable, ValueError, OSError)):
        check_current(local, credentials, inputs)


@pytest.mark.parametrize("flags", [[], ["--c"]])
def test_probe_cli_requires_explicit_activation(monkeypatch, capsys, flags):
    monkeypatch.setattr(sys, "argv", [
        "pilot_probe", *flags, "--selection", "example.json", "--approval", "approval.json", "--backup", "backup.sbk",
        "--restore-proof", "restore.sbp", "--backup-key-file", "backup.key", "--endpoint-proof", "endpoint.sbp",
    ])
    monkeypatch.setattr(pilot_probe, "inspect_local_pilot", lambda *a: pytest.fail("Probe began without explicit activation"))
    with pytest.raises(SystemExit) as stopped:
        pilot_probe.main()
    assert stopped.value.code == 2 and "--confirm-network-check" in capsys.readouterr().err


def test_probe_cli_drops_raw_transport_errors(monkeypatch, capsys, tmp_path):
    archive = tmp_path / "synthetic.sbk"
    archive.touch()
    monkeypatch.setattr(sys, "argv", [
        "pilot_probe", "--confirm-network-check", "--selection", "example.json", "--approval", "approval.json",
        "--backup", str(archive), "--restore-proof", "restore.sbp", "--backup-key-file", "backup.key",
        "--endpoint-proof", "endpoint.sbp",
    ])

    def failed(*_):
        raise errors.TypeNotFoundError(123, b"synthetic-marker-in-transport-bytes")

    monkeypatch.setattr(pilot_probe, "inspect_local_pilot", failed)
    with pytest.raises(SystemExit) as stopped:
        pilot_probe.main()
    report = capsys.readouterr()
    assert stopped.value.code == 1 and "synthetic-marker" not in report.err and not report.out


def test_import_cli_requires_explicit_activation(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [
        "pilot_import", "--c", "--selection", "example.json", "--approval", "approval.json", "--backup", "backup.sbk",
        "--restore-proof", "restore.sbp", "--backup-key-file", "backup.key", "--endpoint-proof", "endpoint.sbp",
    ])
    monkeypatch.setattr(pilot_import, "inspect_local_pilot", lambda *a: pytest.fail("Import began without explicit activation"))
    with pytest.raises(SystemExit) as stopped:
        pilot_import.main()
    assert stopped.value.code == 2 and "--confirm-network-read" in capsys.readouterr().err


def test_import_cli_drops_raw_tl_buffer_errors(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [
        "pilot_import", "--confirm-network-read", "--selection", "example.json", "--approval", "approval.json",
        "--backup", "backup.sbk", "--restore-proof", "restore.sbp", "--backup-key-file", "backup.key",
        "--endpoint-proof", "endpoint.sbp",
    ])

    def failed(*_):
        BinaryReader(b"\x63SYNTHETIC_PROTECTED_FRAME").tgread_string()

    monkeypatch.setattr(pilot_import, "inspect_local_pilot", failed)
    with pytest.raises(SystemExit) as stopped:
        pilot_import.main()
    report = capsys.readouterr()
    assert stopped.value.code == 1 and "SYNTHETIC_PROTECTED_FRAME" not in report.err and not report.out


@pytest.mark.parametrize("scope", ["revoked", "permitted", "probe_only"])
def test_reader_wraps_content_rpc_in_journal_permit(probe_fixture, monkeypatch, scope):
    local, credentials, _ = probe_fixture
    requests = []
    guard_active = False

    class Reader:
        def __init__(self, *_args, **_kwargs):
            pass

        async def connect(self):
            pass

        async def get_me(self):
            return SimpleNamespace(id=local.approval.reader_user_id, bot=False)

        async def __call__(self, request):
            assert guard_active
            requests.append(request)

        async def disconnect(self):
            pass

    @contextmanager
    def permit():
        nonlocal guard_active
        if scope == "revoked":
            raise ProbeUnavailable("Pilot approval revoked")
        guard_active = True
        try:
            yield
        finally:
            guard_active = False

    async def read():
        async with pilot_probe.open_reader(
            local, credentials, lambda: None, permit_reads=None if scope == "probe_only" else permit,
        ) as directory:
            request = functions.channels.GetMessagesRequest(types.InputChannel(410, 31), [types.InputMessageID(55)])
            await directory.call(request)

    monkeypatch.setattr(pilot_probe, "ScopedTelegramClient", Reader)
    if scope == "permitted":
        asyncio.run(read())
        assert len(requests) == 1 and not guard_active
    else:
        with pytest.raises(ProbeUnavailable):
            asyncio.run(read())
        assert not requests


def test_probe_and_import_share_exclusive_workspace_lock(probe_fixture):
    local, _, factory = probe_fixture
    engine, workspace = factory.kw["bind"], local.identity.workspace_id
    with pilot_probe.locked_pilot_connection(engine, workspace) as confirm:
        confirm()
        with pytest.raises(ProbeUnavailable, match="already running"), pilot_probe.locked_pilot_connection(engine, workspace):
            pytest.fail("The competing pilot operation acquired the lock")
    with pilot_probe.locked_pilot_connection(engine, workspace) as confirm:
        confirm()
