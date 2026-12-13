import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_decisions import new_project
from test_personal_bot import BOT, CHAT
from test_pilot_grant import activate, point_observations
from test_pilot_grant import directory_fixture as shared_directory
from test_pilot_grant import pilot_setup as shared_pilot

from second_brain.analysis.budget import AnalysisBudget
from second_brain.analysis.extract import AnalysisInvalid
from second_brain.analysis.provider import (
    AnalysisRuntime,
    OpenAIProvider,
    ProviderUnavailable,
    SubmissionDenied,
)
from second_brain.analysis.redaction import redacted
from second_brain.decision_models import (
    Idea,
    PilotAnalysisAttempt,
    Proposal,
    ProposalContent,
    ProposalFragment,
)
from second_brain.pilot_analysis import analyze_approved_post
from second_brain.pilot_probe import ProbeUnavailable
from second_brain.preflight import DatabaseIdentity, LocalPilot, RecoveryEvidence
from second_brain.retention_policy import RemovalKey
from second_brain.telegram.bot_models import PersonalBotDelivery, PersonalBotLink
from second_brain.telegram.pilot_intake import store_approved_posts

directory_fixture = shared_directory
pilot_setup = shared_pilot
NOTE = "Synthetic second post contains https://example.invalid/shared. app.password=synthetic-secret"
QUOTE = "Synthetic second post contains"


@pytest.fixture
def scoped_pilot(capture_context, pilot_setup):
    client, _, engine, _ = capture_context
    selection, approval, config = pilot_setup
    assert activate(capture_context, pilot_setup)
    settings = replace(client.app.state.settings, personal_bot=BOT)
    client.app.state.settings = settings
    factory = sessionmaker(engine)
    with factory.begin() as db:
        db.add(PersonalBotLink(
            workspace_id=selection.workspace_id, bot_id=selection.bot_id, link_id=selection.link_id,
            expected_user_id=BOT.owner_user_id, user_id=BOT.owner_user_id, chat_id=CHAT,
        ))
    journal = config.open(selection.workspace_id)
    identity = DatabaseIdentity(selection.workspace_id, "synthetic", journal.journal_id, journal.snapshot().epoch, "027_pilot_analysis")
    runtime = AnalysisRuntime(OpenAIProvider("synthetic-value", "fixture-openai"), 30000, frozenset({selection.source_id}))
    local = LocalPilot(
        approval, identity, RecoveryEvidence("a" * 64, datetime.now(UTC)), settings, runtime,
        BOT, f"{BOT.bot_id}:" + "0" * 22, b"fixture-key".ljust(32, b"z"),
    )
    return local, factory, config


@pytest.fixture
def scoped_analysis(scoped_pilot):
    local, factory, config = scoped_pilot
    store_approved_posts(factory, config, local.approval, point_observations(local.approval, second_body=NOTE))
    return scoped_pilot


def configured(local, handler):
    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(handler))
    return replace(local, runtime=replace(local.runtime, provider=provider))


def response_content(approval, *, quote=QUOTE, proposals=True):
    drafted = [{
        "project_id": str(approval.project_id), "project_revision": approval.project_revision, "title": "Synthetic finding",
        "benefit": "May help with the trial", "counterargument": "Cost may offset benefit", "check": "Run a short trial",
        "uncertainty": "Outcome remains unknown", "missing_evidence": None,
        "evidence": [{"fragment": 1, "quote": quote}],
    }] if proposals else []
    return json.dumps({
        "status": "completed", "model": "fixture-openai", "usage": {"total_tokens": 30},
        "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [
            {"type": "output_text", "text": json.dumps({"proposals": drafted})},
        ]}],
    }).encode()


def test_pilot_analysis_grounds_one_project_and_keeps_generic_bot_out(capture_context, scoped_analysis):
    client, headers, _, _ = capture_context
    local, factory, _ = scoped_analysis
    calls = []

    def respond(request):
        body = json.loads(request.content)
        data = json.loads(body["input"])
        assert [row["id"] for row in data["projects"]] == [str(local.approval.project_id)]
        assert len(data["fragments"]) == 1 and QUOTE in data["fragments"][0]["text"]
        assert "example.invalid/shared" not in request.content.decode()
        assert "synthetic-secret" not in request.content.decode()
        calls.append(request)
        return httpx.Response(200, content=response_content(local.approval))

    local = configured(local, respond)
    first = analyze_approved_post(local, factory, 105, lambda: None)
    repeated = analyze_approved_post(local, factory, 105, lambda: None)
    assert first.state == "published" and first.proposal_id is not None
    assert repeated == replace(first, repeated=True) and len(calls) == 1
    with factory() as db:
        idea = db.scalars(select(Idea)).one()
        assert db.scalars(select(ProposalFragment.quote)).one() == QUOTE
        assert db.scalars(select(AnalysisBudget.total)).one() == 30
    visible = client.get(f"/ideas/{idea.id}")
    assert visible.status_code == 200 and visible.json()["title"] == "Synthetic finding"
    delivery = client.post("/owner/telegram/deliveries", headers=headers, json={
        "recipient_id": BOT.owner_user_id, "proposal_id": str(first.proposal_id), "version": 1,
    })
    assert delivery.status_code == 409
    with factory() as db:
        assert not db.scalars(select(PersonalBotDelivery.id)).all()


@pytest.mark.parametrize("failure", ["unknown", "connect", "masked_quote", "empty", "revoked_before_wire"])
def test_pilot_attempts_keep_or_reclaim_reservations(scoped_analysis, failure):
    local, factory, _ = scoped_analysis
    calls = []
    gates = 0

    def gate():
        nonlocal gates
        gates += 1
        if failure == "revoked_before_wire" and gates == 3:
            raise ProbeUnavailable("Approval was revoked")

    def respond(request):
        calls.append(request)
        if failure == "unknown":
            raise httpx.ReadTimeout("Synthetic uncertain model attempt")
        if failure == "connect":
            raise httpx.ConnectError("Synthetic unsent attempt")
        quote = "https://example.invalid/shared" if failure == "masked_quote" else QUOTE
        return httpx.Response(200, content=response_content(local.approval, quote=quote, proposals=failure != "empty"))

    local = configured(local, respond)
    states = {
        "unknown": (ProviderUnavailable, "unknown"), "connect": (SubmissionDenied, "retryable"),
        "masked_quote": (AnalysisInvalid, "discarded"), "revoked_before_wire": (SubmissionDenied, "retryable"),
    }
    if failure == "empty":
        assert analyze_approved_post(local, factory, 105, gate).state == "empty"
        expected = "empty"
    else:
        error, expected = states[failure]
        with pytest.raises(error):
            analyze_approved_post(local, factory, 105, gate)
    with factory() as db:
        assert db.scalars(select(PilotAnalysisAttempt.state)).one() == expected
        total = db.scalars(select(AnalysisBudget.total)).one()
        assert (total > 30 if failure == "unknown" else total == (0 if expected == "retryable" else 30))
        assert not db.scalars(select(Proposal.id)).all()
    if expected != "retryable":
        repeated = analyze_approved_post(local, factory, 105, lambda: None)
        assert repeated.state == expected and repeated.repeated and len(calls) == 1
    else:
        retried = analyze_approved_post(configured(local, lambda _: httpx.Response(
            200, content=response_content(local.approval),
        )), factory, 105, lambda: None)
        assert retried.state == "published"


def test_same_text_new_edit_invalidates_pending_output(scoped_analysis):
    local, factory, config = scoped_analysis

    class EditAfterHeaders(httpx.SyncByteStream):
        def __iter__(self):
            edit = local.approval.approved_at + timedelta(days=7)
            points = point_observations(local.approval, edit_at=edit, second_body=NOTE)
            store_approved_posts(factory, config, local.approval, points)
            yield response_content(local.approval)

    local = configured(local, lambda _: httpx.Response(200, stream=EditAfterHeaders()))
    with pytest.raises(ProbeUnavailable, match="selected analysis attempt"):
        analyze_approved_post(local, factory, 105, lambda: None)
    with factory() as db:
        assert db.scalars(select(AnalysisBudget.total)).one() == 30
        assert db.scalars(select(PilotAnalysisAttempt.state)).one() == "unknown"
        assert not db.scalars(select(ProposalContent.revision_id)).all()


def test_same_text_new_edit_returns_capture_to_inbox(capture_context, scoped_analysis):
    client, _, _, _ = capture_context
    local, factory, config = scoped_analysis
    local = configured(local, lambda _: httpx.Response(200, content=response_content(local.approval)))
    assert analyze_approved_post(local, factory, 105, lambda: None).state == "published"
    assert any(item["kind"] == "idea" for item in client.get("/inbox").json()["items"])

    edit = local.approval.approved_at + timedelta(days=7)
    points = point_observations(local.approval, edit_at=edit, second_body=NOTE)
    updated = store_approved_posts(factory, config, local.approval, points)
    items = client.get("/inbox").json()["items"]
    assert not any(item["kind"] == "idea" for item in items)
    assert any(item["kind"] == "capture" and item["id"] == str(updated[1][0].capture_id) for item in items)


def test_pilot_rechecks_derived_retention_before_wire(scoped_analysis, monkeypatch):
    local, factory, _ = scoped_analysis
    test_time = datetime.now(UTC)

    class Clock(datetime):
        fixed_now = test_time

        @classmethod
        def now(cls, tz=None):
            return cls.fixed_now.astimezone(tz)

    monkeypatch.setattr("second_brain.pilot_analysis.datetime", Clock)
    gates = 0

    def gate():
        nonlocal gates
        gates += 1
        if gates == 3:
            Clock.fixed_now += timedelta(minutes=2)

    local = configured(local, lambda _: pytest.fail("Expired evidence reached the provider"))
    with pytest.raises(SubmissionDenied):
        analyze_approved_post(local, factory, 105, gate)
    with factory() as db:
        assert db.scalars(select(AnalysisBudget.total)).one() == 0
        assert db.scalars(select(PilotAnalysisAttempt.state)).one() == "retryable"


def test_redaction_combines_link_and_secret_spans():
    line = "app.password=synthetic-secret bot.token: synthetic-token https://host.invalid/file"
    assert redacted(f"{line}\nplain") == f"{'~' * 29} {'~' * 26} {'~' * 25}\nplain"


def test_newer_retired_order_prevents_analyzing_older_body(scoped_analysis):
    local, factory, config = scoped_analysis
    selection = local.approval.selection
    journal = config.open(selection.workspace_id)
    journal.record_removals(
        {RemovalKey.for_value(selection.source_id, "edition", "telegram:105", 2): datetime.now(UTC)},
        minimum_epoch=local.identity.epoch,
    )
    local = replace(local, identity=replace(local.identity, epoch=journal.snapshot().epoch))
    local = configured(local, lambda _: pytest.fail("Outdated evidence reached the provider"))
    with pytest.raises(ProbeUnavailable, match="no longer available"):
        analyze_approved_post(local, factory, 105, lambda: None)


def test_pilot_has_no_multi_project_fallback(capture_context, scoped_analysis):
    local, factory, _ = scoped_analysis
    assert UUID(new_project(capture_context)) != local.approval.project_id
    local = configured(local, lambda _: pytest.fail("Unexpected project data reached the provider"))
    with pytest.raises(ProbeUnavailable, match="project snapshot changed"):
        analyze_approved_post(local, factory, 105, lambda: None)
