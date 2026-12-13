"""The approved source roster for a measured comparison period."""

from datetime import date, datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, active_owner_session, lock_owner_session
from second_brain.brief_schedule import TIMEZONE
from second_brain.capture_models import PilotSourceGrant, Source
from second_brain.comparison_models import PilotComparison, PilotObservation, PilotScope
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, is_revoked
from second_brain.rss_models import RssSubscription
from second_brain.source_access import lock_source
from second_brain.telegram.models import TelegramBinding

router = APIRouter(prefix="/brief/comparisons")


class ScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: date
    end: date
    source_ids: Annotated[list[UUID], Field(min_length=1, max_length=40)]


def lock_comparisons(db: Session, workspace_id: UUID) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {
        "key": f"second-brain:pilot-comparison:{workspace_id}",
    }).close()


def scope_for_day(db: Session, workspace: UUID, day: date) -> PilotScope | None:
    return db.scalars(select(PilotScope).where(
        PilotScope.workspace_id == workspace, PilotScope.start_day <= day, PilotScope.end_day >= day,
    )).one_or_none()


def pair_matches_scope(pair: PilotComparison, scope: PilotScope | None) -> bool:
    return pair.scope_start_day == (scope.start_day if scope is not None else None)


def registered_policies(db: Session, workspace: UUID, source_ids: set[UUID]) -> dict[UUID, UUID]:
    exact_post_peer = select(PilotSourceGrant.source_id).where(
        PilotSourceGrant.workspace_id == workspace, or_(
            PilotSourceGrant.source_id == Source.id,
            (PilotSourceGrant.peer_kind == TelegramBinding.peer_kind) & (PilotSourceGrant.peer_id == TelegramBinding.peer_id),
        ),
    ).correlate(Source, TelegramBinding).exists()
    rows = db.execute(select(Source.id, Source.kind, TelegramBinding.policy_ref, RssSubscription.policy_ref).outerjoin(
        TelegramBinding, (TelegramBinding.workspace_id == Source.workspace_id) & (TelegramBinding.source_id == Source.id),
    ).outerjoin(
        RssSubscription, (RssSubscription.workspace_id == Source.workspace_id) & (RssSubscription.source_id == Source.id),
    ).where(
        Source.workspace_id == workspace, Source.id.in_(source_ids), Source.enabled, Source.is_public, ~exact_post_peer,
    ))
    result = {}
    for source_id, kind, telegram_ref, rss_ref in rows:
        policy_ref = telegram_ref if kind == "telegram" else rss_ref if kind == "rss" else None
        if policy_ref is not None:
            result[source_id] = policy_ref
    return result


def scope_policies(scope: PilotScope) -> dict[UUID, UUID]:
    return {UUID(source): UUID(policy) for source, policy in scope.policies.items()}


def scope_is_current(db: Session, workspace: UUID, snapshot: JournalSnapshot, scope: PilotScope) -> bool:
    policies = scope_policies(scope)
    return registered_policies(db, workspace, set(policies)) == policies and not any(
        is_revoked(snapshot, source) for source in policies
    )


@router.post("/scope", status_code=201)
def configure_scope(body: ScopeRequest, db: Db, identity: MutationIdentity, request: Request, response: Response) -> ScopeRequest:
    sources = set(body.source_ids)
    if len(sources) != len(body.source_ids) or not 14 <= (body.end - body.start).days + 1 <= 90 or body.end == date.max:
        raise HTTPException(422, "Choose unique sources and a period of 14 to 90 days")
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    lock_comparisons(db, workspace)
    existing = db.get(PilotScope, (workspace, body.start))
    if existing is None:
        if body.start < datetime.now(ZoneInfo(TIMEZONE)).date():
            raise HTTPException(422, "The pilot scope must begin on an open day")
        overlap = db.scalar(select(PilotScope.start_day).where(
            PilotScope.workspace_id == workspace, PilotScope.start_day <= body.end, PilotScope.end_day >= body.start,
        ).limit(1))
        prepared = db.scalar(select(PilotComparison.day).where(
            PilotComparison.workspace_id == workspace, PilotComparison.day.between(body.start, body.end),
        ).limit(1))
        observations = db.scalar(select(PilotObservation.day).where(
            PilotObservation.workspace_id == workspace, PilotObservation.day.between(body.start, body.end),
        ).limit(1))
        if overlap is not None or prepared is not None or observations is not None:
            raise HTTPException(409, "The period overlaps another pilot scope or recorded review evidence")
        for source in sorted(sources):
            lock_source(db, workspace, source)
    elif existing.end_day != body.end or set(scope_policies(existing)) != sources:
        raise HTTPException(409, "The pilot scope is already recorded")
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        active_owner_session(db, identity.token_digest)
        if existing is None:
            if body.start < datetime.now(ZoneInfo(TIMEZONE)).date():
                raise HTTPException(422, "The pilot scope must begin on an open day")
            policies = registered_policies(db, workspace, sources)
            if set(policies) != sources or any(is_revoked(snapshot, source) for source in sources):
                raise HTTPException(422, "Select registered public Telegram or RSS sources outside the exact-post pilot")
            db.add(PilotScope(workspace_id=workspace, start_day=body.start, end_day=body.end,
                              policies={str(source): str(policies[source]) for source in sorted(sources)}))
            db.commit()
        else:
            response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return ScopeRequest(start=body.start, end=body.end, source_ids=sorted(sources))
