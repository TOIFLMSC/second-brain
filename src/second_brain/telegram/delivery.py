"""Send each authorized proposal edition at most once to its current personal chat."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.capture_models import PilotSourceGrant, Revision
from second_brain.db import Db
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.ideas import IdeaView, idea_proposals, idea_view, readable_content, settings_for
from second_brain.policy import AccessMode, CaptureScope
from second_brain.projects import lock_project
from second_brain.proposal_store import current_evidence, current_grounded_proposal
from second_brain.retention_access import operational_expired, operational_visible
from second_brain.revocation_journal import JournalConfig, JournalSnapshot, JournalUnavailable
from second_brain.revoke import checked_journal, proposal_available
from second_brain.source_access import current_binding, lock_source
from second_brain.sources import source_views
from second_brain.telegram.bot import (
    TelegramId,
    bot_config,
    configured_bot,
    lock_link,
    matches_context,
)
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import (
    PersonalBotDelivery,
    PersonalBotLink,
    PersonalBotPollHealth,
    PersonalBotReceiptCode,
)
from second_brain.telegram.buttons import Markup, card_buttons

router = APIRouter(prefix="/owner/telegram")
POLL_HISTORY_WINDOW = timedelta(hours=24)
CARD_CODE = re.compile(r"SB-[0-9A-F]{12}", re.IGNORECASE | re.ASCII)
RECEIPT_CODE = re.compile(r"RD-[0-9A-F]{12}", re.IGNORECASE | re.ASCII)
DeliveryState = Literal["queued", "sent", "unknown", "unavailable"]
SendCard = Callable[[int, str, Markup | None], int]


class BotSendUnknown(RuntimeError):
    pass


class DeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_id: TelegramId
    proposal_id: UUID
    version: Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]


class CardLocation(BaseModel):
    idea_id: UUID
    version: int
    title: str
    decision_id: UUID | None = None


class DeliveryView(BaseModel):
    id: UUID
    state: DeliveryState
    attempted_at: datetime | None
    card: CardLocation | None


class StatusView(BaseModel):
    delivery: DeliveryView | None = None
    last_poll: datetime | None = None
    gap_after: datetime | None = None
    gap_until: datetime | None = None
    source_checked_at: datetime | None = None
    source_status_available: bool = True


def confirmed(link: PersonalBotLink | None, bot: BotConfig) -> PersonalBotLink | None:
    if link is not None and link.expires_at is None and matches_context(link, bot):
        return link
    return None


def eligible_proposal(
    db: Session, journal: JournalConfig | None, proposal: Proposal
) -> tuple[Idea, ProposalContent] | None:
    idea = db.get(Idea, (proposal.workspace_id, proposal.idea_id))
    if idea is None:
        return None
    lock_source(db, idea.workspace_id, idea.source_id)
    if db.get(PilotSourceGrant, (idea.workspace_id, idea.source_id)) is not None:
        return None
    latest = db.scalar(idea_proposals(idea).limit(1))
    if latest is None or latest.version != proposal.version:
        return None
    content = readable_content(db, journal, idea, proposal.version)
    if content is None:
        return None
    if not current_binding(db, CaptureScope(idea.workspace_id, content.source_id, content.policy_ref)):
        return None
    project = lock_project(db, idea.workspace_id, idea.project_id)
    if project.archived_at is not None or project.confirmed_revision != idea.project_revision:
        return None
    if db.get(Decision, (idea.workspace_id, idea.id, proposal.version)) is not None:
        return None
    if (
        not current_evidence(db, idea.workspace_id, content.source_id, content.revision_id)
        or not current_grounded_proposal(db, idea, content)
    ):
        return None
    return idea, content


def display_delivery(
    delivery: PersonalBotDelivery, card: CardLocation | None = None, snapshot: JournalSnapshot | None = None,
) -> DeliveryView:
    state = cast(DeliveryState, delivery.state)
    if state == "queued" and snapshot is not None and operational_expired(snapshot, delivery.queued_at, now=datetime.now(UTC)):
        state = "unavailable"
    return DeliveryView(
        id=delivery.id, state=state, attempted_at=delivery.attempted_at, card=card,
    )


def saved_delivery(db: Session, proposal: Proposal, link: PersonalBotLink) -> PersonalBotDelivery | None:
    return db.scalar(select(PersonalBotDelivery).where(
        PersonalBotDelivery.workspace_id == proposal.workspace_id, PersonalBotDelivery.bot_id == link.bot_id,
        PersonalBotDelivery.link_id == link.link_id, PersonalBotDelivery.idea_id == proposal.idea_id,
        PersonalBotDelivery.version == proposal.version,
    ))


def create_delivery(
    db: Session, proposal: Proposal, link: PersonalBotLink, *, now: datetime, attempted: bool = False,
) -> PersonalBotDelivery:
    for _ in range(3):
        delivery_id = uuid4()
        saved = db.scalar(insert(PersonalBotDelivery).values(
            id=delivery_id, workspace_id=proposal.workspace_id, bot_id=link.bot_id, link_id=link.link_id,
            idea_id=proposal.idea_id, version=proposal.version, code=f"SB-{delivery_id.hex[:12].upper()}",
            state="unknown" if attempted else "queued", queued_at=now, attempted_at=now if attempted else None,
        ).on_conflict_do_nothing().returning(PersonalBotDelivery))
        if saved is not None:
            return saved
    raise HTTPException(503, "Could not assign a card code")


def enqueue_delivery(
    db: Session, journal: JournalConfig | None, workspace_id: UUID, config: BotConfig,
    request: DeliveryRequest,
) -> PersonalBotDelivery:
    link = confirmed(lock_link(db, workspace_id, config), config)
    if link is None or link.user_id != request.recipient_id:
        raise HTTPException(404, "Personal recipient unavailable")
    proposal = db.scalar(select(Proposal).where(Proposal.workspace_id == workspace_id, Proposal.id == request.proposal_id))
    if proposal is None or proposal.version != request.version:
        raise HTTPException(404, "Proposal edition unavailable")
    existing = saved_delivery(db, proposal, link)
    if existing is not None:
        return existing
    if eligible_proposal(db, journal, proposal) is None:
        raise HTTPException(409, "Proposal no longer eligible for delivery")
    return create_delivery(db, proposal, link, now=datetime.now(UTC))


def reserve_delivery(
    db: Session, workspace_id: UUID, config: BotConfig, now: datetime, snapshot: JournalSnapshot | None = None,
) -> UUID | None:
    query = select(PersonalBotDelivery).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == config.bot_id,
        PersonalBotDelivery.state == "queued",
        ~select(Idea.id).join(PilotSourceGrant, (PilotSourceGrant.workspace_id == Idea.workspace_id)
                             & (PilotSourceGrant.source_id == Idea.source_id)).where(
            Idea.workspace_id == PersonalBotDelivery.workspace_id, Idea.id == PersonalBotDelivery.idea_id,
        ).exists(),
    )
    if snapshot is not None:
        query = query.where(operational_visible(snapshot, PersonalBotDelivery.queued_at, now=now))
    row = db.scalar(query.order_by(PersonalBotDelivery.queued_at, PersonalBotDelivery.id).limit(1).with_for_update(skip_locked=True))
    if row is None:
        return None
    row.state = "unknown"
    row.attempted_at = now
    return row.id


def render_card(view: IdeaView, host: str, code: str) -> str:
    pieces = [
        f"{view.project_name} · редакция {view.version}", view.title,
        view.summary[:480], f"Вопрос проекта: {view.project_question[:320]}",
    ]
    if view.counterargument:
        pieces.append(f"Что может помешать: {view.counterargument[:320]}")
    elif view.missing_evidence:
        pieces.append(f"Что ещё проверить: {view.missing_evidence[:320]}")
    pieces.extend([
        f"Источник: {host[:200]} · {view.evidence_occurred_at:%d.%m.%Y}",
        f"Код для журнала {code}\nНа компьютере откройте «Решения» и введите код.",
    ])
    return "\n\n".join(pieces)


def dispatch_next(
    factory: sessionmaker[Session], journal: JournalConfig | None, workspace_id: UUID, config: BotConfig,
    send_card: SendCard,
) -> None:
    with factory.begin() as db:
        try:
            _, snapshot = checked_journal(db, journal, workspace_id)
        except JournalUnavailable:
            snapshot = None
        delivery_id = reserve_delivery(db, workspace_id, config, datetime.now(UTC), snapshot)
        reserved = db.get(PersonalBotDelivery, delivery_id) if delivery_id else None
        markup = None
        if reserved is not None:
            content = db.get(ProposalContent, (reserved.workspace_id, reserved.idea_id, reserved.version))
            markup = card_buttons(db, reserved, datetime.now(UTC), allow_decline=content is not None and content.missing_evidence is None)
    if delivery_id is None:
        return

    with factory.begin() as db:
        link = confirmed(lock_link(db, workspace_id, config), config)
        delivery = db.get(PersonalBotDelivery, delivery_id)
        if delivery is None:
            return
        try:
            if _send_reserved(db, journal, link, delivery, send_card, markup):
                return
        except BotSendUnknown:
            return
        except JournalUnavailable:
            # The journal is checked and locked before entering the transport.
            pass
        delivery.state = "unavailable"
        delivery.attempted_at = None


def _send_reserved(
    db: Session, journal: JournalConfig | None, link: PersonalBotLink | None,
    delivery: PersonalBotDelivery, send_card: SendCard, markup: Markup | None,
) -> bool:
    if link is None or link.link_id != delivery.link_id or link.chat_id is None:
        return False
    proposal = db.get(Proposal, (delivery.workspace_id, delivery.idea_id, delivery.version))
    if proposal is None:
        return False
    store, snapshot = checked_journal(db, journal, delivery.workspace_id)
    if operational_expired(snapshot, delivery.queued_at, now=datetime.now(UTC)):
        return False
    result = eligible_proposal(db, journal, proposal)
    if result is None:
        return False
    idea, content = result
    view = idea_view(db, idea, proposal, proposal.version, content)
    origin = db.scalar(select(Revision.origin).where(
        Revision.workspace_id == idea.workspace_id, Revision.source_id == content.source_id,
        Revision.id == content.revision_id,
    ))
    if origin is None:
        return False
    message = render_card(view, urlsplit(origin).hostname or "Публикация", delivery.code)
    # Independent publication deletions can advance this file without taking a PostgreSQL lock.
    with store.guard_epoch(snapshot.epoch):
        now = datetime.now(UTC)
        if not proposal_available(db, snapshot, content, now=now):
            return False
        if operational_expired(snapshot, delivery.queued_at, now=datetime.now(UTC)):
            return False
        message_id = send_card(link.chat_id, message, markup)
    delivery.state = "sent"
    delivery.message_id = message_id
    return True


def record_poll_success(db: Session, workspace_id: UUID, config: BotConfig, now: datetime) -> None:
    stmt = insert(PersonalBotPollHealth).values(workspace_id=workspace_id, bot_id=config.bot_id, last_success=now)
    db.execute(stmt.on_conflict_do_nothing())
    health = db.get(PersonalBotPollHealth, (workspace_id, config.bot_id), populate_existing=True, with_for_update=True)
    if health is not None and now > health.last_success:
        if now - health.last_success > POLL_HISTORY_WINDOW:
            health.gap_after = health.last_success
            health.gap_until = now
        health.last_success = now


def visible_card(db: Session, journal: JournalConfig | None, delivery: PersonalBotDelivery) -> CardLocation | None:
    return visible_reference(db, journal, delivery.workspace_id, delivery.idea_id, delivery.version)


def visible_reference(
    db: Session, journal: JournalConfig | None, workspace_id: UUID, idea_id: UUID, version: int,
) -> CardLocation | None:
    idea = db.get(Idea, (workspace_id, idea_id))
    if idea is None:
        return None
    lock_source(db, idea.workspace_id, idea.source_id)
    store, snapshot = checked_journal(db, journal, workspace_id)
    content = readable_content(db, journal, idea, version)
    if content is None:
        return None
    decision = db.get(Decision, (workspace_id, idea_id, version))
    try:
        with store.guard_epoch(snapshot.epoch):
            if proposal_available(db, snapshot, content, now=datetime.now(UTC)):
                return CardLocation(
                    idea_id=idea_id, version=version, title=content.title,
                    decision_id=decision.id if decision else None,
                )
    except JournalUnavailable:
        return None
    return None


def receipt_code(db: Session, delivery: PersonalBotDelivery, idea_id: UUID, version: int) -> str | None:
    saved = db.get(PersonalBotReceiptCode, (delivery.id, idea_id, version))
    if saved is not None:
        return saved.code
    for _ in range(3):
        code = db.scalar(insert(PersonalBotReceiptCode).values(
            delivery_id=delivery.id, idea_id=idea_id, version=version, code=f"RD-{uuid4().hex[:12].upper()}",
        ).on_conflict_do_nothing().returning(PersonalBotReceiptCode.code))
        if code is not None:
            return code
    return None


@router.post("/deliveries", status_code=202)
def queue_card(
    body: DeliveryRequest, db: Db, identity: MutationIdentity, request: Request, response: Response,
) -> DeliveryView:
    config = configured_bot(request)
    lock_owner_session(db, identity.token_digest)
    journal = settings_for(request).revocations
    entry = enqueue_delivery(db, journal, identity.workspace_id, config, body)
    active_owner_session(db, identity.token_digest)
    _, snapshot = checked_journal(db, journal, identity.workspace_id)
    view = display_delivery(entry, snapshot=snapshot)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return view


@router.get("/card-code")
def card_code(
    db: Db, identity: OwnerIdentity, request: Request, response: Response,
    code: Annotated[str, Query(max_length=15)],
) -> CardLocation:
    config = bot_config(request)
    if config is not None and (CARD_CODE.fullmatch(code) or RECEIPT_CODE.fullmatch(code)):
        lock_owner_session(db, identity.token_digest)
        link = confirmed(lock_link(db, identity.workspace_id, config), config)
        if link is not None:
            journal = settings_for(request).revocations
            scopes = select(PersonalBotDelivery).where(
                PersonalBotDelivery.workspace_id == identity.workspace_id, PersonalBotDelivery.bot_id == config.bot_id,
                PersonalBotDelivery.link_id == link.link_id,
            )
            location = None
            if CARD_CODE.fullmatch(code):
                saved = db.scalar(scopes.where(PersonalBotDelivery.code == code.upper()))
                if saved is not None:
                    location = visible_card(db, journal, saved)
            else:
                alias = db.scalar(select(PersonalBotReceiptCode).where(
                    PersonalBotReceiptCode.code == code.upper(),
                    scopes.where(PersonalBotDelivery.id == PersonalBotReceiptCode.delivery_id).exists(),
                ))
                if alias is not None:
                    location = visible_reference(db, journal, identity.workspace_id, alias.idea_id, alias.version)
            if location is not None:
                active_owner_session(db, identity.token_digest)
                response.headers["Cache-Control"] = "no-store"
                return location
    raise HTTPException(404, "Card unavailable")


@router.get("/delivery-status")
def delivery_status(db: Db, identity: OwnerIdentity, request: Request, response: Response) -> StatusView:
    response.headers["Cache-Control"] = "no-store"
    config = bot_config(request)
    if config is None:
        return StatusView()
    workspace_id = identity.workspace_id
    journal = settings_for(request).revocations
    lock_owner_session(db, identity.token_digest)
    status = StatusView()
    snapshot = None
    try:
        _, snapshot = checked_journal(db, journal, workspace_id)
    except JournalUnavailable:
        status.source_status_available = False
    else:
        status.source_checked_at = max((
            source.coverage.checked_at for source in source_views(db, workspace_id, snapshot)
            if source.mode != AccessMode.DENY and not source.paused and source.coverage and source.coverage.checked_at
        ), default=None)
    health = db.get(PersonalBotPollHealth, (workspace_id, config.bot_id))
    now = datetime.now(UTC)
    if health is not None and (snapshot is None or not operational_expired(snapshot, health.last_success, now=now)):
        status.last_poll = health.last_success
        if now - health.last_success > POLL_HISTORY_WINDOW:
            status.gap_after = health.last_success
        elif health.gap_until is not None and (snapshot is None or not operational_expired(snapshot, health.gap_until, now=now)):
            status.gap_after, status.gap_until = health.gap_after, health.gap_until
    link = confirmed(lock_link(db, workspace_id, config), config)
    if link is not None:
        entry = db.scalar(select(PersonalBotDelivery).where(
            PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == config.bot_id,
            PersonalBotDelivery.link_id == link.link_id,
        ).order_by(
            case((PersonalBotDelivery.state == "unknown", 0), else_=1),
            case((PersonalBotDelivery.state == "unknown", PersonalBotDelivery.attempted_at),
                 else_=PersonalBotDelivery.queued_at).desc(),
            PersonalBotDelivery.id.desc(),
        ).limit(1))
        if entry is not None:
            location = None
            if status.source_status_available:
                try:
                    location = visible_card(db, journal, entry)
                except JournalUnavailable:
                    pass
            status.delivery = display_delivery(entry, location, snapshot)
    active_owner_session(db, identity.token_digest)
    return status
