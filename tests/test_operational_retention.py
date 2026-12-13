import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from test_analysis import BODY, FixtureProvider, enqueue, process, seed_projects
from test_inbox import fixture_admin
from test_personal_actions import BotEmulator
from test_personal_bot import BOT
from test_personal_delivery import drain, prepared, queue
from test_retention import approved, rules
from test_retention_sweep import run_sweep
from test_revocation import stored_reference

from second_brain.analysis import processor
from second_brain.analysis.budget import AnalysisBudget
from second_brain.analysis.provider import OpenAIProvider
from second_brain.capture_models import Job, RetiredJobStage, Revision
from second_brain.captures import enqueue_preparation
from second_brain.decision_models import LinkedRecheck, ProposalContent
from second_brain.jobs import OCR_ANALYSIS, claim, enqueue_ocr_analysis, enqueue_telegram_pdf
from second_brain.source_access import lock_source
from second_brain.telegram import delivery, interactions
from second_brain.telegram.bot import BotUpdate, mark_update, update_seen
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
    PersonalBotUpdate,
)

linked_scenario = prepared


def set_clock(monkeypatch, module, point):
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return point.astimezone(tz)

    monkeypatch.setattr(module, "datetime", FrozenClock)


def test_job_expiry_does_not_remove_the_retained_note(capture_context):
    client, _, engine, _ = capture_context
    capture = enqueue(capture_context)
    ref = stored_reference(capture_context)
    now = datetime.now(UTC)
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Job).values(created_at=now - timedelta(minutes=5), available_at=now))
    finally:
        admin.dispose()
    approved(capture_context, rules(operational_seconds=60))
    config = client.app.state.settings.revocations
    with Session(engine) as db, db.begin():
        snapshot = config.open(ref.scope.workspace_id).snapshot()
        assert claim(db, snapshot=snapshot, now=datetime.now(UTC)) is None
    assert client.get(f"/inbox/captures/{capture}").json()["status"] == "unchanged"
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db:
        assert db.scalar(select(Job.id)) is None
        assert db.scalars(select(Revision.id)).one() == ref.revision_id
    with Session(engine) as db, db.begin():
        lock_source(db, ref.scope.workspace_id, ref.scope.source_id)
        revision = db.get(Revision, (ref.scope.workspace_id, ref.scope.source_id, ref.revision_id))
        enqueue_preparation(db, revision, now=datetime.now(UTC))
        assert db.scalar(select(Job.id)) is None


def test_new_ocr_generation_survives_queue_cleanup(capture_context):
    _, _, engine, _ = capture_context
    enqueue(capture_context)
    ref = stored_reference(capture_context)
    now = datetime.now(UTC)
    old = now - timedelta(minutes=5)
    with Session(engine) as db, db.begin():
        lock_source(db, ref.scope.workspace_id, ref.scope.source_id)
        enqueue_ocr_analysis(db, ref, now=old)
        enqueue_ocr_analysis(db, ref, now=old)
        enqueue_telegram_pdf(db, ref, 123, now=old)
    approved(capture_context, rules(operational_seconds=60))
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db, db.begin():
        lock_source(db, ref.scope.workspace_id, ref.scope.source_id)
        retired = db.get(RetiredJobStage, (ref.scope.workspace_id, ref.scope.source_id, ref.revision_id, OCR_ANALYSIS))
        assert retired.generation == 2
        enqueue_ocr_analysis(db, ref, now=now)
        enqueue_telegram_pdf(db, ref, 123, now=now)
        stages = dict(db.execute(select(Job.stage, Job.generation)).all())
        assert stages == {"prepare": 0, OCR_ANALYSIS: 3}


def test_late_edition_does_not_repeat_analysis_of_a_completed_successor(capture_context):
    seed_projects(capture_context)
    enqueue(capture_context, source_order=3)
    provider = FixtureProvider()
    assert process(capture_context, provider)
    admin = fixture_admin(capture_context)
    try:
        with admin.begin() as conn:
            conn.execute(update(Job).values(created_at=datetime.now(UTC) - timedelta(minutes=5)))
    finally:
        admin.dispose()
    approved(capture_context, rules(operational_seconds=60, derived_seconds=1800))
    assert run_sweep(capture_context) == (0, 0)
    enqueue(capture_context, source_order=2, body=BODY.replace("12", "13"))
    assert process(capture_context, provider)
    assert not process(capture_context, provider)
    assert len(provider.calls) == 1


def test_sweep_keeps_minimum_replay_guard_and_current_budget(capture_context):
    _, _, engine, _ = capture_context
    enqueue(capture_context)
    ref = stored_reference(capture_context)
    now = datetime.now(UTC)
    workspace_id = ref.scope.workspace_id
    bot_update = BotUpdate(update_id=70331)
    with Session(engine) as db, db.begin():
        assert mark_update(db, workspace_id, BOT, bot_update, now - timedelta(minutes=5))
        db.add_all([
            AnalysisBudget(workspace_id=workspace_id, day=now.date(), total=809, background=100),
            AnalysisBudget(workspace_id=workspace_id, day=now.date() - timedelta(days=3), total=501, background=0),
            LinkedRecheck(
                workspace_id=workspace_id, source_id=ref.scope.source_id, revision_id=ref.revision_id,
                policy_ref=ref.scope.policy_ref, requested_url="https://docs.example.test/plan",
                next_due=now + timedelta(days=1), last_checked_at=now - timedelta(minutes=5), outcome="unchanged",
            ),
        ])
    approved(capture_context, rules(operational_seconds=60))
    assert run_sweep(capture_context) == (0, 0)
    with Session(engine) as db, db.begin():
        assert db.scalar(select(PersonalBotUpdate.update_id)) is None
        assert update_seen(db, workspace_id, BOT.bot_id, bot_update.update_id, now)
        assert not mark_update(db, workspace_id, BOT, bot_update, now)
        assert db.scalars(select(AnalysisBudget.total)).one() == 809
        recheck = db.scalars(select(LinkedRecheck)).one()
        assert recheck.last_checked_at is None and recheck.outcome is None
        assert recheck.next_due == now + timedelta(days=1)


@pytest.mark.parametrize("reason", [
    "operation_expired", "revoked", "late_project_check", "invalid_local_header", "connection_unavailable",
])
def test_provider_boundary_refunds_a_post_that_never_started(capture_context, monkeypatch, reason):
    client, _, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    ref = stored_reference(capture_context)
    approved(capture_context, rules(operational_seconds=60, derived_seconds=1800))
    now = datetime.now(UTC)
    original_projects = processor.confirmed_projects

    def projects(db, lease):
        result = original_projects(db, lease)
        if reason == "late_project_check" and provider.encodings == 2:
            set_clock(monkeypatch, processor, now + timedelta(minutes=5))
        return result

    class DelayedPayload(OpenAIProvider):
        encodings = 0

        def payload(self, request):
            encoded = super().payload(request)
            self.encodings += 1
            if self.encodings == 2:
                if reason == "operation_expired":
                    set_clock(monkeypatch, processor, now + timedelta(minutes=5))
                elif reason == "revoked":
                    journal = client.app.state.settings.revocations.open(ref.scope.workspace_id)
                    journal.record(ref.scope.source_id, now=now)
            return encoded

    def forbidden(_):
        if reason == "connection_unavailable":
            raise httpx.ConnectError("Synthetic connect failure")
        pytest.fail("The rejected payload reached the external transport")

    key = "synthetic-ключ" if reason == "invalid_local_header" else "synthetic-value"
    provider = DelayedPayload(key, "fixture-openai", transport=httpx.MockTransport(forbidden))
    monkeypatch.setattr(processor, "confirmed_projects", projects)
    assert process(capture_context, provider, limit=50_000, hosted_sources=frozenset({UUID(envelope["source_id"])}))
    assert provider.encodings == 2
    with Session(engine) as db:
        assert db.scalars(select(AnalysisBudget.total)).one() == 0
        assert db.scalar(select(ProposalContent.version)) is None
        if reason == "connection_unavailable":
            job = db.scalars(select(Job)).one()
            assert (job.state, job.attempts) == ("ready", 1)


def test_provider_releases_journal_before_reading_the_response(capture_context):
    client, _, engine, envelope = capture_context
    seed_projects(capture_context)
    enqueue(capture_context)
    ref = stored_reference(capture_context)
    journal = client.app.state.settings.revocations.open(ref.scope.workspace_id)
    sent = []

    class ResponseBody(httpx.SyncByteStream):
        def __iter__(self):
            journal.record(ref.scope.source_id, now=datetime.now(UTC))
            yield json.dumps({
                "status": "completed", "model": "fixture-openai", "usage": {"total_tokens": 88},
                "output": [{
                    "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": '{"proposals": []}'}],
                }],
            }).encode()

    def transport(request):
        sent.append(request.method)
        return httpx.Response(200, stream=ResponseBody())

    provider = OpenAIProvider("synthetic-value", "fixture-openai", transport=httpx.MockTransport(transport))
    assert process(capture_context, provider, limit=50_000, hosted_sources=frozenset({UUID(envelope["source_id"])}))
    assert sent == ["POST"] and journal.snapshot().epoch == 1
    with Session(engine) as db:
        assert db.scalars(select(AnalysisBudget.total)).one() == 88
        assert db.scalar(select(ProposalContent.version)) is None


def test_bot_draft_expires_and_its_delivery_receipt_survives(linked_scenario):
    client, _, engine, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    bot.press("Отклонить")
    prompt = bot.prompt()
    approved(linked_scenario, rules(operational_seconds=60, derived_seconds=1800))
    admin = fixture_admin(linked_scenario)
    try:
        with admin.begin() as conn:
            conn.execute(update(PersonalBotDraft).values(created_at=datetime.now(UTC) - timedelta(minutes=5)))
    finally:
        admin.dispose()
    before = len(bot.messages)
    bot.reply("Synthetic reason after expiry", prompt)
    assert len(bot.messages) == before
    assert run_sweep(linked_scenario) == (0, 0)
    with Session(engine) as db:
        assert db.scalar(select(PersonalBotDraft.id)) is None
        assert db.scalar(select(PersonalBotAction.id).where(PersonalBotAction.draft_id.is_not(None))) is None
        assert db.scalars(select(PersonalBotDelivery.state)).one() == "sent"
    assert client.get("/owner/telegram/delivery-status").json()["delivery"]["state"] == "sent"


def test_bot_rechecks_operational_deadline_between_messages(linked_scenario, monkeypatch):
    client, _, engine, workspace_id, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    with Session(engine) as db:
        delivery = db.scalars(select(PersonalBotDelivery)).one()
        delivery_id, version = delivery.id, delivery.version
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=5)
    monkeypatch.setattr(interactions, "render_effect", lambda *_: [("First", None, False), ("Second", None, False)])

    def send_first(chat_id, text, markup):
        message_id = bot.send(chat_id, text, markup)
        set_clock(monkeypatch, interactions, expires)
        return message_id

    interactions.deliver_effect(
        sessionmaker(engine), client.app.state.settings.revocations, workspace_id, BOT,
        interactions.Effect(delivery_id, version, "basis", valid_until=expires), send_first,
    )
    assert [item["text"] for item in bot.messages[1:]] == ["First"]


def test_bot_pending_effect_adopts_shorter_approved_duration(linked_scenario):
    client, _, engine, workspace_id, *_ = linked_scenario
    bot = BotEmulator(linked_scenario)
    with Session(engine) as db:
        delivery = db.scalars(select(PersonalBotDelivery)).one()
        delivery_id, version = delivery.id, delivery.version
    now = datetime.now(UTC)
    approved(linked_scenario, rules(operational_seconds=600, derived_seconds=1800))
    effect = interactions.Effect(
        delivery_id, version, "basis", valid_until=now + timedelta(minutes=5), started_at=now - timedelta(minutes=5),
    )
    approved(linked_scenario, rules(operational_seconds=60, derived_seconds=1800), version=1)
    interactions.deliver_effect(
        sessionmaker(engine), client.app.state.settings.revocations, workspace_id, BOT, effect, bot.send,
    )
    assert len(bot.messages) == 1


def test_bot_delivery_rechecks_age_after_reading_proposal(linked_scenario, monkeypatch):
    client, _, engine, *_ = linked_scenario
    approved(linked_scenario, rules(operational_seconds=60, derived_seconds=1800))
    queue(linked_scenario)
    proposal_available = delivery.proposal_available

    def finish_after_deadline(*args, **kwargs):
        readable = proposal_available(*args, **kwargs)
        assert readable
        set_clock(monkeypatch, delivery, datetime.now(UTC) + timedelta(minutes=5))
        return readable

    monkeypatch.setattr(delivery, "proposal_available", finish_after_deadline)
    drain(linked_scenario, lambda *_: pytest.fail("The queued card expired before the transport call"))
    with Session(engine) as db:
        assert db.scalars(select(PersonalBotDelivery.state)).one() == "unavailable"
    assert client.get("/owner/telegram/delivery-status").json()["delivery"]["state"] == "unavailable"
