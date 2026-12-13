import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
import test_pilot_grant
from sqlalchemy import select
from telethon import functions
from test_album_verification import AlbumRpc, channel_messages
from test_pilot_actions import CONDITION, REASON, PilotBotFixture, enter_review
from test_pilot_analysis import NOTE, QUOTE, configured, response_content
from test_pilot_analysis import directory_fixture as shared_directory
from test_pilot_analysis import pilot_setup as shared_pilot
from test_pilot_analysis import scoped_pilot as shared_scoped_pilot
from test_pilot_grant import point_messages
from test_pilot_probe import openai_reply
from test_retention import rules
from test_retention_sweep import run_sweep

from second_brain import (
    captures,
    decisions,
    ideas,
    pilot_actions,
    pilot_analysis,
    pilot_import,
    pilot_probe,
    preflight,
    retention_sweep,
)
from second_brain.analysis import revisit
from second_brain.backup import Manifest, seal
from second_brain.decision_models import Proposal, ProposalContent
from second_brain.pilot_endpoint_proof import EndpointCredentials, write_endpoint_proof
from second_brain.restore_proof import RestoreProof, write_restore_proof
from second_brain.revocation_models import RetentionMaintenancePass
from second_brain.telegram import delivery, pilot_intake

directory_fixture = shared_directory
pilot_setup = shared_pilot
scoped_pilot = shared_scoped_pilot


def recovery_fixture(path, local, now):
    path.mkdir()
    selection, approval, archive, proof, key = (
        path / name for name in ("selection.json", "approval.json", "backup.sbk", "restore.sbp", "backup.key")
    )
    selection.write_text(local.approval.selection.model_dump_json(), encoding="utf-8")
    approval.write_text(local.approval.model_dump_json(), encoding="utf-8")
    key.write_bytes(local.backup_key)
    identity = local.identity
    manifest = Manifest(identity.workspace_id, identity.journal_id, identity.epoch, identity.database, now)
    artifact = seal(local.backup_key, manifest, b"PGDMP synthetic rehearsal archive")
    archive.write_bytes(artifact)
    write_restore_proof(proof, local.backup_key, RestoreProof(
        workspace_id=identity.workspace_id, journal_id=identity.journal_id, epoch=identity.epoch,
        schema_revision=identity.schema_revision, archive_digest=sha256(artifact).hexdigest(), completed_at=now,
    ))
    return pilot_probe.ProbeInputs(selection, approval, archive, proof, key)


def test_offline_pilot_from_endpoint_proof_to_weekly_revisit(request, monkeypatch, tmp_path, capture_context):
    month = 30 * 24 * 3600
    monkeypatch.setattr(test_pilot_grant, "rules", lambda: rules(
        telegram_text_seconds=month, derived_seconds=month, operational_seconds=month,
    ))
    initial, factory, config = request.getfixturevalue("scoped_pilot")
    approval = initial.approval
    client, _, _, _ = capture_context

    class Clock(datetime):
        fixed_now = datetime.now(UTC) + timedelta(seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    for module in (
        captures, decisions, ideas, pilot_actions, pilot_analysis, pilot_import, pilot_probe,
        pilot_intake, preflight, retention_sweep, revisit, delivery,
    ):
        monkeypatch.setattr(module, "datetime", Clock)

    snapshot = config.open(initial.identity.workspace_id).snapshot()
    policy = snapshot.retention[-1]
    identity = replace(
        initial.identity, source_scope=approval.source_scope, pilot_grant_digest=approval.digest,
        hosted_projects=((approval.project_id, approval.project_revision, approval.project_digest),),
        retention=(policy.version, policy.rules.digest, policy.approved_at),
        pilot_grant_limits=(approval.message_ids, approval.project_id, approval.project_revision, approval.project_digest,
                            approval.expires_at, approval.retention_version, approval.retention_digest),
    )
    initial = replace(initial, identity=identity)
    credentials = EndpointCredentials(initial.bot, initial.bot_credential, 101, "synthetic-api-hash", "")

    def inspect_fixture_database(_settings, selection, bot, now):
        # The disposable per-test schema cannot satisfy production public-schema role checks.
        journal = config.open(identity.workspace_id).snapshot()
        with factory() as db:
            paired = preflight.recipient_ready(db, selection, bot)
            source_ready = preflight.source_ready(db, selection, journal, now=now)
            scope = preflight.bound_source_scope(db, selection) if source_ready else None
            sweep = db.get(RetentionMaintenancePass, identity.workspace_id)
        maintenance = (sweep.policy_version, sweep.started_at, sweep.completed_at) if sweep else None
        checks = [preflight.check("fixture_recipient", paired), preflight.check("fixture_source", source_ready)]
        return checks, replace(identity, epoch=journal.epoch, source_scope=scope, maintenance=maintenance)

    for module in (pilot_probe, preflight):
        monkeypatch.setattr(module, "inspect_database", inspect_fixture_database)
        monkeypatch.setattr(module, "telegram_files_ready", lambda _: [preflight.check("fixture_storage", True)])
    monkeypatch.setattr(pilot_probe.Settings, "from_env", classmethod(lambda cls: initial.settings))
    monkeypatch.setattr(pilot_probe.AnalysisRuntime, "from_env", classmethod(lambda cls: initial.runtime))
    monkeypatch.setattr(pilot_probe.BotConfig, "from_env", classmethod(lambda cls: initial.bot))
    monkeypatch.setattr(EndpointCredentials, "from_env", classmethod(lambda cls, *_: credentials))
    monkeypatch.setenv("SECOND_BRAIN_PERSONAL_BOT_TOKEN", initial.bot_credential)
    monkeypatch.delenv("SECOND_BRAIN_TELEGRAM_PASSIVE", raising=False)

    def deny_http(*_):
        pytest.fail("The rehearsal attempted a real HTTP request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny_http)

    calls = []
    messages = point_messages(approval, second_body=NOTE)

    class ReaderEmulator:
        def __init__(self, _session, _api_id, _api_hash, *, before_rpc, one_shot):
            assert one_shot
            self.before_rpc = before_rpc

        async def connect(self):
            calls.append("connect")

        async def disconnect(self):
            return None

        async def get_me(self):
            await self.before_rpc()
            return SimpleNamespace(id=approval.reader_user_id, bot=False)

        async def __call__(self, rpc):
            await self.before_rpc()
            if isinstance(rpc, functions.channels.GetMessagesRequest):
                calls.append(tuple(item.id for item in rpc.id))
            return await AlbumRpc(channel_messages(messages), ids=approval.message_ids)(rpc)

    def bot_identity(request):
        assert request.url.path.endswith("/getMe") and json.loads(request.content) == {}
        calls.append("getMe")
        bot = initial.bot
        return httpx.Response(200, json={"ok": True, "result": {
            "id": bot.bot_id, "username": bot.username, "is_bot": True,
        }})

    def model(request):
        body = json.loads(request.content)
        data = json.loads(body["input"])
        if not data["fragments"]:
            calls.append("probe")
            return openai_reply(request)
        calls.append("analyze")
        assert body["store"] is False
        assert [project["id"] for project in data["projects"]] == [str(approval.project_id)]
        assert len(data["fragments"]) == 1
        quote = CONDITION if CONDITION in data["fragments"][0]["text"] else QUOTE
        return httpx.Response(200, content=response_content(approval, quote=quote))

    monkeypatch.setattr(pilot_probe, "ScopedTelegramClient", ReaderEmulator)
    monkeypatch.setattr(pilot_probe, "httpx", SimpleNamespace(
        Client=partial(httpx.Client, transport=httpx.MockTransport(bot_identity)), Timeout=httpx.Timeout,
    ))
    def stage(name):
        assert run_sweep(capture_context)[1] == 0
        _, current = inspect_fixture_database(initial.settings, approval.selection, initial.bot, Clock.fixed_now)
        inputs = recovery_fixture(tmp_path / name, replace(initial, identity=current), Clock.fixed_now)
        checks, local = preflight.inspect_local_pilot(
            inputs.selection, inputs.backup, inputs.restore_proof, inputs.backup_key, inputs.approval,
        )
        assert all(check.state == "pass" for check in checks), checks
        assert local is not None
        return configured(local, model), inputs

    def verify(local, inputs, path):
        proof = asyncio.run(pilot_probe.probe_endpoints(
            local, credentials, factory, partial(pilot_probe.check_current, local, credentials, inputs),
        ))
        write_endpoint_proof(path, local.backup_key, proof)
        return partial(pilot_import.require_endpoint, local, credentials, inputs, path)

    first, first_inputs = stage("first")
    first_proof = tmp_path / "first.sbp"
    first_require = verify(first, first_inputs, first_proof)
    assert calls == ["connect", "getMe", "probe"]
    imported = asyncio.run(pilot_import.import_approved_posts(first, credentials, factory, first_require))
    assert len(imported) == 2 and all(receipt.capture_id and not repeat for receipt, repeat in imported)
    published = pilot_analysis.analyze_approved_post(first, factory, 105, first_require)
    assert published.state == "published" and published.proposal_id is not None

    def emulate_updates(request):
        return bot.service(request)

    with httpx.Client(
        base_url="https://api.telegram.org/synthetic/", transport=httpx.MockTransport(emulate_updates),
    ) as transport:
        bot = PilotBotFixture((first, factory, config, published.proposal_id), transport, readiness=first_require)
        enter_review(bot)
        bot.click("Сохранить отказ")
    lookup = client.get("/owner/telegram/card-code", params={"code": bot.outcome.code})
    assert lookup.status_code == 200 and lookup.json()["version"] == 1
    decision_id = lookup.json()["decision_id"]
    original = client.get(f"/decisions/{decision_id}")
    assert original.status_code == 200
    assert (original.json()["reason"], original.json()["return_condition"]) == (REASON, CONDITION)

    Clock.fixed_now += timedelta(days=7)
    messages = point_messages(approval, edit_at=Clock.fixed_now, second_body=CONDITION)
    old_calls = tuple(calls)
    with pytest.raises(pilot_probe.ProbeUnavailable, match="expired"):
        asyncio.run(pilot_import.import_approved_posts(first, credentials, factory, first_require))
    refreshed, new_inputs = stage("week")
    with pytest.raises(pilot_probe.ProbeUnavailable, match="proof is no longer current"):
        stale = partial(pilot_import.require_endpoint, refreshed, credentials, new_inputs, first_proof)
        asyncio.run(pilot_import.import_approved_posts(refreshed, credentials, factory, stale))
    assert tuple(calls) == old_calls

    refreshed_require = verify(refreshed, new_inputs, tmp_path / "week.sbp")
    replay, changed = asyncio.run(pilot_import.import_approved_posts(refreshed, credentials, factory, refreshed_require))
    assert replay == (imported[0][0], True)
    assert changed[0].capture_id is not None and changed[0] != imported[1][0] and not changed[1]
    newer = pilot_analysis.analyze_approved_post(refreshed, factory, 105, refreshed_require)
    assert newer.state == "published" and newer.proposal_id is not None
    with factory() as db:
        proposal = db.scalars(select(Proposal).where(Proposal.id == newer.proposal_id)).one()
        assert proposal.version == 2
        content = db.get(ProposalContent, (proposal.workspace_id, proposal.idea_id, proposal.version))
        assert content.revisit_state == "condition_observed" and str(content.previous_decision_id) == decision_id
    assert client.get("/owner/telegram/card-code", params={"code": bot.outcome.code}).json() == lookup.json()
    assert client.get(f"/decisions/{decision_id}").json() == original.json()
    assert [call for call in calls if isinstance(call, tuple)] == [approval.message_ids] * 2
    assert calls.count("probe") == calls.count("analyze") == 2
