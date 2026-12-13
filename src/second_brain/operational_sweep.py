"""Clean temporary state without reviving deliveries or resetting active quotas."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, String, cast, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.budget import AnalysisBudget
from second_brain.brief_models import BriefRun
from second_brain.comparison_models import (
    PilotBallot,
    PilotComparison,
    PilotImportance,
    PilotObservation,
)
from second_brain.decision_models import LinkedRecheck
from second_brain.retention_access import operational_visible
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal
from second_brain.telegram.bot import UPDATE_HISTORY, lock_bot
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
    PersonalBotPollHealth,
    PersonalBotUpdate,
    PersonalBotUpdateFence,
)


def sweep_operational_records(db: Session, workspace_id: UUID, snapshot: JournalSnapshot, now: datetime) -> None:
    if not snapshot.retention:
        return
    # The schedule's last_run_day remains after old diagnostics are removed.
    db.execute(delete(BriefRun).where(
        BriefRun.workspace_id == workspace_id, ~operational_visible(snapshot, BriefRun.recorded_at, now=now),
    )).close()
    db.execute(delete(PilotBallot).where(
        PilotBallot.workspace_id == workspace_id, ~operational_visible(snapshot, PilotBallot.recorded_at, now=now),
    )).close()
    db.execute(update(PilotComparison).where(
        PilotComparison.workspace_id == workspace_id,
        or_(func.jsonb_array_length(PilotComparison.slots) > 0, PilotComparison.omission_refs.is_not(None)),
        ~operational_visible(snapshot, PilotComparison.created_at, now=now),
    ).values(slots=[], omission_refs=None)).close()
    db.execute(delete(PilotImportance).where(
        PilotImportance.workspace_id == workspace_id, ~operational_visible(snapshot, PilotImportance.recorded_at, now=now),
    )).close()
    db.execute(delete(PilotObservation).where(
        PilotObservation.workspace_id == workspace_id, ~operational_visible(snapshot, PilotObservation.recorded_at, now=now),
    )).close()
    # mark_update locks replay guards before receipt rows. This transaction
    # does not take a bot-link lock.
    db.execute(delete(PersonalBotUpdateFence).where(
        PersonalBotUpdateFence.workspace_id == workspace_id, PersonalBotUpdateFence.replay_until <= now,
    )).close()
    expired_receipts = (
        PersonalBotUpdate.workspace_id == workspace_id,
        ~operational_visible(snapshot, PersonalBotUpdate.received_at, now=now),
    )
    db.execute(insert(PersonalBotUpdateFence).from_select(
        ["workspace_id", "bot_id", "update_digest", "replay_until"],
        select(
            PersonalBotUpdate.workspace_id, PersonalBotUpdate.bot_id,
            func.encode(func.sha256(func.convert_to(cast(PersonalBotUpdate.update_id, String), "UTF8")), "hex"),
            PersonalBotUpdate.received_at + UPDATE_HISTORY,
        ).where(*expired_receipts, PersonalBotUpdate.received_at > now - UPDATE_HISTORY),
    ).on_conflict_do_nothing()).close()
    db.execute(delete(PersonalBotUpdate).where(
        *expired_receipts,
    )).close()
    # Daily counters are active accounting until the UTC day ends.
    day_end = cast(func.timezone("UTC", cast(AnalysisBudget.day + 1, DateTime())), DateTime(timezone=True))
    db.execute(delete(AnalysisBudget).where(
        AnalysisBudget.workspace_id == workspace_id, AnalysisBudget.day < now.date(),
        ~operational_visible(snapshot, day_end, now=now),
    )).close()
    # Keep the cadence and lease, and discard just the expired diagnostic outcome.
    db.execute(update(LinkedRecheck).where(
        LinkedRecheck.workspace_id == workspace_id, LinkedRecheck.last_checked_at.is_not(None),
        ~operational_visible(snapshot, LinkedRecheck.last_checked_at, now=now),
    ).values(last_checked_at=None, outcome=None)).close()
    db.execute(update(PersonalBotPollHealth).where(
        PersonalBotPollHealth.workspace_id == workspace_id, PersonalBotPollHealth.gap_until.is_not(None),
        ~operational_visible(snapshot, PersonalBotPollHealth.gap_until, now=now),
    ).values(gap_after=None, gap_until=None)).close()
    db.execute(delete(PersonalBotPollHealth).where(
        PersonalBotPollHealth.workspace_id == workspace_id,
        ~operational_visible(snapshot, PersonalBotPollHealth.last_success, now=now),
    )).close()


def sweep_bot_actions(
    db: Session, workspace_id: UUID, bot_id: int, snapshot: JournalSnapshot, now: datetime,
) -> None:
    if not snapshot.retention:
        return
    lock_bot(db, workspace_id, bot_id)
    deliveries = select(PersonalBotDelivery.id).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == bot_id,
    )
    db.scalars(deliveries.order_by(PersonalBotDelivery.id).with_for_update()).all()
    drafts = select(PersonalBotDraft.id).where(
        PersonalBotDraft.delivery_id.in_(deliveries),
        or_(PersonalBotDraft.expires_at <= now, ~operational_visible(snapshot, PersonalBotDraft.created_at, now=now)),
    )
    db.execute(delete(PersonalBotAction).where(
        PersonalBotAction.delivery_id.in_(deliveries),
        or_(~operational_visible(snapshot, PersonalBotAction.created_at, now=now), PersonalBotAction.draft_id.in_(drafts)),
    )).close()
    db.execute(delete(PersonalBotDraft).where(PersonalBotDraft.id.in_(drafts))).close()
    # Keep the delivery's unique receipt and the state of any attempted send.
    db.execute(update(PersonalBotDelivery).where(
        PersonalBotDelivery.id.in_(deliveries), PersonalBotDelivery.state == "queued",
        ~operational_visible(snapshot, PersonalBotDelivery.queued_at, now=now),
    ).values(state="unavailable")).close()


def operation_bots(db: Session, workspace_id: UUID) -> list[int]:
    return list(db.scalars(select(PersonalBotDelivery.bot_id).where(
        PersonalBotDelivery.workspace_id == workspace_id,
    ).distinct().order_by(PersonalBotDelivery.bot_id)))


def sweep_local_operations(factory: sessionmaker[Session], config: JournalConfig, workspace_id: UUID, now: datetime) -> None:
    with factory.begin() as db:
        db.execute(text("SET LOCAL lock_timeout = '2s'")).close()
        _, snapshot = checked_journal(db, config, workspace_id)
        if not snapshot.retention:
            return
        bots = operation_bots(db, workspace_id)
        sweep_operational_records(db, workspace_id, snapshot, now)
    for bot_id in bots:
        with factory.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '2s'")).close()
            _, snapshot = checked_journal(db, config, workspace_id)
            sweep_bot_actions(db, workspace_id, bot_id, snapshot, now)
