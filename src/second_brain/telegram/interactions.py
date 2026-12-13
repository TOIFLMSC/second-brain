"""Process personal card callbacks and single-message draft reply steps."""

import re
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from fastapi import HTTPException
from pydantic import HttpUrl, SecretStr, TypeAdapter, ValidationError
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.ocr_store import snapshots
from second_brain.capture_models import Capture, ManualCaptureBinding, PilotSourceGrant, Revision
from second_brain.captures import PERSONAL_INPUT_HOST
from second_brain.db import Project, ProjectSnapshot
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.decisions import (
    DeclineRequest,
    read_receipt,
    record_decline,
    snapshot_constraint,
    view_decision,
)
from second_brain.ideas import Description, idea_proposals, proposal_fragments, readable_content
from second_brain.inbox import (
    ManualCapture,
    capture_view,
    lock_manual_request,
    manual_scope,
    save_manual_capture,
)
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.projects import Name, lock_project
from second_brain.proposal_store import current_evidence
from second_brain.retention_access import operational_deadline
from second_brain.revocation_journal import (
    Journal,
    JournalConfig,
    JournalSnapshot,
    JournalUnavailable,
)
from second_brain.revoke import checked_journal, evidence_available, proposal_available
from second_brain.source_access import load_grant, lock_source
from second_brain.telegram.bot import (
    UPDATE_HISTORY,
    BotCallback,
    BotMessage,
    BotUpdate,
    lock_link,
    mark_update,
)
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
)
from second_brain.telegram.buttons import DRAFT_ACTION_TTL, Markup, action_button
from second_brain.telegram.delivery import BotSendUnknown, SendCard, confirmed, receipt_code
from second_brain.telegram.history import confirmed_name, locked_receipts, resolve_project

DESCRIPTION = TypeAdapter(Description)
PROJECT_NAME = TypeAdapter(Name)
BUTTON_ID = re.compile(r"[0-9a-f]{32}")
NEUTRAL = "Действие недоступно."
MENU_ACTIONS = {"personal_input", "history_query", "history_current"}
PROMPT_EFFECTS = {"input_prompt": "personal_input", "history_prompt": "history_query"}
INPUT_STATUS = {
    "pending": "Ожидает обработки.",
    "processing": "Идёт подготовка.",
    "prepared": "Материал подготовлен.",
    "failed": "Подготовку можно повторить в Web.",
}


@dataclass(frozen=True)
class CardContext:
    idea: Idea
    proposal: Proposal
    content: ProposalContent
    journal: Journal
    snapshot: JournalSnapshot
    original: ProposalContent | None = None

    @property
    def epoch(self) -> int:
        return self.snapshot.epoch


@dataclass(frozen=True)
class Effect:
    delivery_id: UUID
    version: int
    kind: str
    draft_id: UUID | None = None
    step: int | None = None
    prompt_action: UUID | None = None
    input_request: UUID | None = None
    project_query: str | None = None
    valid_until: datetime | None = None
    started_at: datetime | None = None


@dataclass(frozen=True)
class Interaction:
    effect: Effect | None = None
    answer: str | None = None


@dataclass(frozen=True)
class HistoryTarget:
    idea_id: UUID
    version: int
    code: str


def load_context(
    db: Session, config: JournalConfig | None, delivery: PersonalBotDelivery, version: int,
) -> CardContext | None:
    idea = db.get(Idea, (delivery.workspace_id, delivery.idea_id))
    if idea is None:
        return None
    lock_source(db, idea.workspace_id, idea.source_id)
    if db.get(PilotSourceGrant, (idea.workspace_id, idea.source_id)) is not None:
        return None
    journal, snapshot = checked_journal(db, config, idea.workspace_id)
    original = None
    if version != delivery.version:
        original = readable_content(db, config, idea, delivery.version)
        if original is None:
            return None
    proposal = db.get(Proposal, (idea.workspace_id, idea.id, version))
    content = readable_content(db, config, idea, version) if proposal else None
    if proposal is None or content is None:
        return None
    return CardContext(idea, proposal, content, journal, snapshot, original)


def pin_guard(
    db: Session, stack: ExitStack, context: CardContext, expires_at: datetime, *additional_scopes: CaptureScope,
) -> None:
    db.flush()
    stack.enter_context(context.journal.guard_epoch(context.epoch))
    now = datetime.now(UTC)
    if expires_at <= now or not context_available(db, context, now, *additional_scopes):
        raise JournalUnavailable("Source grant expired before this action")


def context_available(db: Session, context: CardContext, now: datetime, *scopes: CaptureScope) -> bool:
    return (
        proposal_available(db, context.snapshot, context.content, now=now)
        and (context.original is None or proposal_available(db, context.snapshot, context.original, now=now))
        and all(not admit(scope, AccessMode.ANALYZE, load_grant(db, scope), now=now).denied for scope in scopes)
    )


def action_matches_message(callback: BotCallback, action: PersonalBotAction, delivery: PersonalBotDelivery) -> bool:
    message = callback.message
    if message is None:
        return False
    if (
        action.draft_id is None and action.kind not in MENU_ACTIONS
        and (expected := delivery.message_id or delivery.observed_card_message_id) is not None
    ):
        return message.message_id == expected
    keyboard = (message.reply_markup or {}).get("inline_keyboard")
    return isinstance(keyboard, list) and any(
        isinstance(button, dict) and button.get("callback_data") == callback.data
        for row in keyboard if isinstance(row, list) for button in row
    )


def draft_for(db: Session, delivery: PersonalBotDelivery) -> PersonalBotDraft | None:
    return db.scalar(select(PersonalBotDraft).where(PersonalBotDraft.delivery_id == delivery.id))


def expires_with_policy(context: CardContext, record: PersonalBotAction | PersonalBotDraft) -> datetime:
    return operational_deadline(context.snapshot, record.created_at, record.expires_at)


def bound_effect(interaction: Interaction, valid_until: datetime, started_at: datetime) -> Interaction:
    if interaction.effect is None:
        return interaction
    return replace(interaction, effect=replace(interaction.effect, valid_until=valid_until, started_at=started_at))


def effect_expired(context: CardContext, effect: Effect, now: datetime) -> bool:
    deadline = effect.valid_until
    if deadline is not None and effect.started_at is not None:
        deadline = operational_deadline(context.snapshot, effect.started_at, deadline)
    return deadline is not None and deadline <= now


def step_to(draft: PersonalBotDraft, stage: str, now: datetime) -> None:
    draft.stage = stage
    draft.step += 1
    draft.prompt_message_id = None
    draft.expires_at = now + DRAFT_ACTION_TTL


def draft_effect(delivery: PersonalBotDelivery, draft: PersonalBotDraft) -> Effect:
    return Effect(delivery.id, draft.version, draft.stage, draft.id, draft.step)


def existing_receipt(
    db: Session, delivery: PersonalBotDelivery, version: int, draft: PersonalBotDraft | None,
) -> Interaction | None:
    if db.get(Decision, (delivery.workspace_id, delivery.idea_id, version)) is None:
        return None
    if draft is not None and draft.version == version:
        db.delete(draft)
    return Interaction(Effect(delivery.id, version, "receipt"))


def latest_version(db: Session, idea: Idea) -> int:
    proposal = db.scalar(idea_proposals(idea).limit(1))
    if proposal is None:
        raise RuntimeError("Idea has no proposal")
    return proposal.version


def receive_callback(
    db: Session, stack: ExitStack, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    callback: BotCallback, now: datetime,
) -> Interaction:
    message = callback.message
    if (
        message is None or message.chat.type != "private" or message.forward_origin is not None
        or callback.sender.is_bot or callback.sender.id != bot.owner_user_id
        or message.sender is None or not message.sender.is_bot or message.sender.id != bot.bot_id
        or callback.data is None or not BUTTON_ID.fullmatch(callback.data)
    ):
        return Interaction(answer=NEUTRAL)
    link = confirmed(lock_link(db, workspace_id, bot), bot)
    if link is None or link.chat_id != message.chat.id:
        return Interaction(answer=NEUTRAL)
    action = db.get(PersonalBotAction, UUID(hex=callback.data))
    delivery = db.get(PersonalBotDelivery, action.delivery_id) if action else None
    if (
        action is None or delivery is None or delivery.workspace_id != workspace_id
        or delivery.bot_id != bot.bot_id or delivery.link_id != link.link_id
        or delivery.state not in ("sent", "unknown") or not action_matches_message(callback, action, delivery)
    ):
        return Interaction(answer=NEUTRAL)
    if action.expires_at <= now:
        return Interaction(answer="Срок кнопки истёк. Откройте свежую карточку в Web.")
    context = load_context(db, config, delivery, action.version)
    if context is None:
        return Interaction(answer=NEUTRAL)
    now = datetime.now(UTC)
    action_until = expires_with_policy(context, action)
    if action_until <= now:
        return Interaction(answer="Срок кнопки истёк. Откройте свежую карточку в Web.")
    if action.draft_id is None and action.kind not in MENU_ACTIONS and delivery.message_id is None:
        delivery.observed_card_message_id = message.message_id

    if action.kind in ("basis", "more"):
        return bound_effect(Interaction(Effect(delivery.id, action.version, action.kind)), action_until, action.created_at)
    if action.kind == "history_current":
        return Interaction(Effect(delivery.id, action.version, "history_result", prompt_action=action.id))
    if action.kind in ("personal_input", "history_query"):
        if action.prompt_message_id is not None:
            return Interaction(answer="Ответьте на сообщение бота с приглашением.")
        kind = "input_prompt" if action.kind == "personal_input" else "history_prompt"
        return Interaction(Effect(delivery.id, action.version, kind, prompt_action=action.id))
    draft = draft_for(db, delivery)
    if action.kind in ("decline", "confirm"):
        resolved = existing_receipt(db, delivery, action.version, draft)
        if resolved is not None:
            return bound_effect(resolved, action_until, action.created_at)
    if action.kind in ("decline", "rebase", "confirm") and context.content.missing_evidence is not None:
        return Interaction(answer="Недостаточно данных. Проверьте основание в Web.")
    if action.kind == "decline":
        if draft is not None and expires_with_policy(context, draft) <= now:
            db.delete(draft)
            db.flush()
            draft = None
        if draft is None:
            draft = PersonalBotDraft(
                id=uuid4(), delivery_id=delivery.id, workspace_id=workspace_id, idea_id=context.idea.id,
                version=delivery.version, stage="reason", step=0, expires_at=now + DRAFT_ACTION_TTL, created_at=now,
            )
            db.add(draft)
        latest = latest_version(db, context.idea)
        step_to(draft, "compare" if draft.version != latest else draft.stage, now)
        pin_guard(db, stack, context, min(action_until, expires_with_policy(context, draft)))
        return bound_effect(Interaction(draft_effect(delivery, draft)), action_until, action.created_at)

    if (
        draft is None or draft.id != action.draft_id or draft.step != action.step or expires_with_policy(context, draft) <= now
        or (action.kind != "rebase" and draft.version != action.version)
    ):
        return Interaction(answer="Шаг устарел. Откройте карточку снова.")
    if action.kind == "cancel":
        db.delete(draft)
        return Interaction(answer="Черновик отменён.")
    resolved = existing_receipt(db, delivery, action.version, draft)
    if resolved is not None:
        if draft.version != action.version and action.kind == "rebase":
            db.delete(draft)
        return bound_effect(resolved, action_until, action.created_at)
    latest = latest_version(db, context.idea)
    if action.kind == "rebase" and action.version == latest and draft.stage == "compare":
        draft.version = latest
        resumed = "review" if draft.return_condition else "condition" if draft.reason or draft.constraint_index is not None else "reason"
        step_to(draft, resumed, now)
        pin_guard(db, stack, context, min(action_until, expires_with_policy(context, draft)))
        return bound_effect(Interaction(draft_effect(delivery, draft)), action_until, action.created_at)
    if latest != draft.version:
        step_to(draft, "compare", now)
        pin_guard(db, stack, context, min(action_until, expires_with_policy(context, draft)))
        return bound_effect(Interaction(draft_effect(delivery, draft)), action_until, action.created_at)

    if action.kind == "choose" and draft.stage == "reason" and action.choice is not None:
        snapshot_constraint(db, context.idea, action.choice)
        draft.reason, draft.constraint_index = None, action.choice
        step_to(draft, "condition" if draft.return_condition is None else "review", now)
    elif action.kind == "edit_reason":
        step_to(draft, "reason", now)
    elif action.kind == "edit_condition" and (draft.reason is not None or draft.constraint_index is not None):
        step_to(draft, "condition", now)
    elif action.kind == "confirm" and draft.stage == "review" and draft.return_condition:
        project = lock_project(db, workspace_id, context.idea.project_id)
        if (
            project.archived_at is not None or project.confirmed_revision != context.idea.project_revision
            or not current_evidence(db, workspace_id, context.content.source_id, context.content.revision_id)
        ):
            return Interaction(answer="Паспорт или основание изменились. Откройте свежую карточку в Web.")
        body = DeclineRequest(
            proposal_id=context.proposal.id, expected_version=draft.version, action_key=action.id,
            reason=draft.reason, project_constraint_index=draft.constraint_index, return_condition=draft.return_condition,
        )
        record_decline(db, config, workspace_id, body)
        db.delete(draft)
        pin_guard(db, stack, context, min(action_until, expires_with_policy(context, draft)))
        return bound_effect(Interaction(Effect(delivery.id, action.version, "receipt")), action_until, action.created_at)
    else:
        return Interaction(answer=NEUTRAL)
    pin_guard(db, stack, context, min(action_until, expires_with_policy(context, draft)))
    return bound_effect(Interaction(draft_effect(delivery, draft)), action_until, action.created_at)


def reply_link(
    db: Session, workspace_id: UUID, bot: BotConfig, message: BotMessage,
) -> UUID | None:
    reference = message.reply_to_message
    if (
        message.chat.type != "private" or message.sender is None or message.sender.is_bot
        or message.sender.id != bot.owner_user_id or not message.own_message
        or reference is None or reference.sender is None or not reference.sender.is_bot or reference.sender.id != bot.bot_id
    ):
        return None
    link = confirmed(lock_link(db, workspace_id, bot), bot)
    return link.link_id if link is not None and link.chat_id == message.chat.id else None


def receive_draft_text(
    db: Session, stack: ExitStack, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    message: BotMessage, now: datetime,
) -> Interaction:
    reference = message.reply_to_message
    if reference is None:
        return Interaction()
    link_id = reply_link(db, workspace_id, bot, message)
    if link_id is None:
        return Interaction()
    pair = db.execute(select(PersonalBotDraft, PersonalBotDelivery).join(
        PersonalBotDelivery, PersonalBotDelivery.id == PersonalBotDraft.delivery_id,
    ).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == bot.bot_id,
        PersonalBotDelivery.link_id == link_id, PersonalBotDraft.prompt_message_id == reference.message_id,
        PersonalBotDraft.expires_at > now,
    )).one_or_none()
    if pair is None:
        return Interaction()
    draft, delivery = pair
    context = load_context(db, config, delivery, draft.version)
    if context is None:
        return Interaction()
    now = datetime.now(UTC)
    original_deadline = expires_with_policy(context, draft)
    if original_deadline <= now:
        return Interaction()
    resolved = existing_receipt(db, delivery, draft.version, draft)
    if resolved is not None:
        return bound_effect(resolved, original_deadline, draft.created_at)
    try:
        value = DESCRIPTION.validate_python(message.text)
    except ValidationError:
        return Interaction(Effect(delivery.id, draft.version, "invalid_text", draft.id, draft.step))
    if draft.stage == "reason":
        draft.reason, draft.constraint_index = value, None
        next_stage = "review" if draft.return_condition else "condition"
    elif draft.stage == "condition":
        draft.return_condition = value
        next_stage = "review"
    else:
        return Interaction()
    if draft.version != latest_version(db, context.idea):
        next_stage = "compare"
    step_to(draft, next_stage, now)
    pin_guard(db, stack, context, original_deadline)
    return Interaction(draft_effect(delivery, draft))


def lock_delivery_sources(db: Session, delivery: PersonalBotDelivery, *source_ids: UUID) -> bool:
    idea = db.get(Idea, (delivery.workspace_id, delivery.idea_id))
    if idea is None:
        return False
    for source_id in sorted({idea.source_id, *source_ids}):
        lock_source(db, delivery.workspace_id, source_id)
    return True


def prompt_reply(
    db: Session, workspace_id: UUID, bot: BotConfig, message: BotMessage,
) -> tuple[PersonalBotAction, PersonalBotDelivery] | None:
    reference = message.reply_to_message
    if reference is None or message.message_id is None:
        return None
    link_id = reply_link(db, workspace_id, bot, message)
    if link_id is None:
        return None
    pair = db.execute(select(PersonalBotAction, PersonalBotDelivery).join(
        PersonalBotDelivery, PersonalBotDelivery.id == PersonalBotAction.delivery_id,
    ).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == bot.bot_id,
        PersonalBotDelivery.link_id == link_id, PersonalBotAction.kind.in_(PROMPT_EFFECTS.values()),
        PersonalBotAction.prompt_message_id == reference.message_id,
    )).one_or_none()
    return (pair[0], pair[1]) if pair is not None else None


def input_request_id(delivery: PersonalBotDelivery, message: BotMessage) -> UUID:
    return uuid5(
        delivery.workspace_id, f"telegram-input:{delivery.bot_id}:{delivery.link_id}:{message.chat.id}:{message.message_id}",
    )


def input_origin(request_id: UUID, action_id: UUID) -> HttpUrl:
    return HttpUrl(f"https://{PERSONAL_INPUT_HOST}/{request_id}/{action_id}")


def receive_prompt_reply(
    db: Session, stack: ExitStack, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    message: BotMessage, now: datetime, *, fresh_update: bool,
) -> Interaction:
    pair = prompt_reply(db, workspace_id, bot, message)
    if pair is None:
        return Interaction()
    action, delivery = pair
    if action.kind == "history_query":
        if not fresh_update or action.expires_at <= now:
            return Interaction()
        try:
            name = PROJECT_NAME.validate_python(message.text)
        except ValidationError:
            name = ""
        return Interaction(Effect(
            delivery.id, action.version, "history_result", prompt_action=action.id, project_query=name,
        ))
    request_id = input_request_id(delivery, message)
    lock_manual_request(db, workspace_id, request_id)
    binding = db.get(ManualCaptureBinding, (workspace_id, request_id))
    if binding is not None:
        return Interaction(Effect(
            delivery.id, action.version, "input_receipt", prompt_action=action.id, input_request=request_id,
        ))
    if not fresh_update or action.expires_at <= now:
        return Interaction()
    note = (message.text or "").strip()
    if not note or len(note) > 4096 or "\0" in note or re.match(r"^/start(?:@|\s|$)", note, re.IGNORECASE):
        return Interaction(Effect(delivery.id, action.version, "invalid_input", prompt_action=action.id))
    try:
        scope = manual_scope(db, config, workspace_id, None)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        return Interaction(Effect(delivery.id, action.version, "input_unavailable", prompt_action=action.id))
    if not lock_delivery_sources(db, delivery, scope.source_id):
        return Interaction()
    context = load_context(db, config, delivery, action.version)
    if context is None or expires_with_policy(context, action) <= datetime.now(UTC):
        return Interaction()
    body = ManualCapture(
        request_id=request_id,
        title="Вопрос из Telegram" if note.endswith("?") else "Заметка из Telegram",
        origin=input_origin(request_id, action.id),
        note=SecretStr(note), project_id=context.idea.project_id,
    )
    save_manual_capture(db, config, workspace_id, body, scope, local_only=True)
    pin_guard(db, stack, context, expires_with_policy(context, action), scope)
    return Interaction(Effect(
        delivery.id, action.version, "input_receipt", prompt_action=action.id, input_request=request_id,
    ))


def process_interaction(
    factory: sessionmaker[Session], config: JournalConfig | None, workspace_id: UUID,
    bot: BotConfig, update: BotUpdate, now: datetime,
) -> Interaction:
    try:
        # The database commits before the independent deletion journal guard is released.
        with ExitStack() as stack, factory.begin() as db:
            fresh = mark_update(db, workspace_id, bot, update, now)
            if update.callback_query is not None:
                return receive_callback(db, stack, config, workspace_id, bot, update.callback_query, now) if fresh else Interaction()
            if update.message is not None:
                if fresh:
                    draft = receive_draft_text(db, stack, config, workspace_id, bot, update.message, now)
                    if draft.effect is not None or draft.answer is not None:
                        return draft
                return receive_prompt_reply(
                    db, stack, config, workspace_id, bot, update.message, now, fresh_update=fresh,
                )
            return Interaction()
    except (HTTPException, JournalUnavailable):
        with factory.begin() as retry:
            mark_update(retry, workspace_id, bot, update, now)
        return Interaction(answer=NEUTRAL)


def cleanup_expired(db: Session, workspace_id: UUID, bot: BotConfig, now: datetime) -> None:
    # Serialize cleanup with prompt changes before deleting the same row.
    lock_link(db, workspace_id, bot)
    deliveries = select(PersonalBotDelivery.id).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == bot.bot_id,
    )
    db.execute(delete(PersonalBotDraft).where(
        PersonalBotDraft.delivery_id.in_(deliveries), PersonalBotDraft.expires_at <= now,
    ))
    db.execute(delete(PersonalBotAction).where(
        PersonalBotAction.delivery_id.in_(deliveries),
        or_(
            PersonalBotAction.expires_at <= now - UPDATE_HISTORY,
            and_(
                or_(PersonalBotAction.kind != "personal_input", PersonalBotAction.prompt_message_id.is_(None)),
                PersonalBotAction.expires_at <= now - DRAFT_ACTION_TTL,
            ),
        ),
    ))


def actionable_markup(rows: list[list[dict[str, str]]]) -> Markup:
    return {"inline_keyboard": rows}


def value_chunks(value: str) -> list[str]:
    # Up to 1800 code points per message also bounds emoji encoded in two UTF-16 units.
    return [value[index:index + 1800] for index in range(0, len(value), 1800)]


def linked_delivery(
    db: Session, workspace_id: UUID, bot: BotConfig, delivery_id: UUID,
) -> tuple[int, PersonalBotDelivery] | None:
    link = confirmed(lock_link(db, workspace_id, bot), bot)
    delivery = db.get(PersonalBotDelivery, delivery_id)
    if (
        link is None or link.chat_id is None or delivery is None or delivery.workspace_id != workspace_id
        or delivery.bot_id != bot.bot_id or delivery.link_id != link.link_id
    ):
        return None
    return link.chat_id, delivery


def available_prompt(
    db: Session, delivery: PersonalBotDelivery, effect: Effect, kind: str,
) -> PersonalBotAction | None:
    action = db.get(PersonalBotAction, effect.prompt_action) if effect.prompt_action is not None else None
    if (
        action is None or action.delivery_id != delivery.id or action.kind != kind
        or action.version != effect.version or action.expires_at <= datetime.now(UTC)
    ):
        return None
    return action


def history_action(db: Session, delivery: PersonalBotDelivery, effect: Effect) -> PersonalBotAction | None:
    kind = "history_current" if effect.project_query is None else "history_query"
    action = available_prompt(db, delivery, effect, kind)
    if kind == "history_query" and action is not None and action.prompt_message_id is None:
        return None
    return action


def prepare_history(
    db: Session, stack: ExitStack, config: JournalConfig | None, delivery: PersonalBotDelivery, effect: Effect,
) -> HistoryTarget | None:
    workspace_id = delivery.workspace_id
    action = history_action(db, delivery, effect)
    anchor = db.get(Idea, (workspace_id, delivery.idea_id))
    if action is None or anchor is None:
        return None
    project_id = anchor.project_id if effect.project_query is None else resolve_project(db, workspace_id, effect.project_query)
    candidates = locked_receipts(db, anchor, project_id)
    context = load_context(db, config, delivery, effect.version)
    if context is None or expires_with_policy(context, action) <= datetime.now(UTC):
        return None
    for decision, idea in db.execute(candidates).yield_per(32):
        found = read_receipt(db, config, decision, idea)
        if found.evidence_status != "available":
            continue
        content = db.get(ProposalContent, (workspace_id, idea.id, decision.version))
        if content is None:
            return None
        code = receipt_code(db, delivery, idea.id, decision.version)
        pin_guard(db, stack, context, expires_with_policy(context, action))
        if not proposal_available(db, context.snapshot, content, now=datetime.now(UTC)):
            raise JournalUnavailable("Decision evidence expired before this action")
        return HistoryTarget(idea.id, decision.version, code) if code is not None else None
    return None


def send_history(
    db: Session, config: JournalConfig | None, chat_id: int, delivery: PersonalBotDelivery,
    effect: Effect, target: HistoryTarget | None, send_card: SendCard,
) -> None:
    workspace_id = delivery.workspace_id
    action = history_action(db, delivery, effect)
    if action is None:
        return
    idea = db.get(Idea, (workspace_id, target.idea_id)) if target is not None else None
    if target is not None and (
        idea is None or not lock_delivery_sources(db, delivery, idea.source_id)
        or db.get(PilotSourceGrant, (workspace_id, idea.source_id)) is not None
    ):
        return
    context = load_context(db, config, delivery, effect.version)
    if context is None:
        return
    content = None
    body = "Решений по запросу нет\nПроверьте название проекта или измените запрос."
    if target is not None and idea is not None:
        decision = db.get(Decision, (workspace_id, idea.id, target.version))
        name = confirmed_name(db, workspace_id, idea.project_id)
        if decision is None or name is None:
            return
        if effect.project_query is not None and resolve_project(db, workspace_id, effect.project_query) != idea.project_id:
            return
        found = read_receipt(db, config, decision, idea)
        content = db.get(ProposalContent, (workspace_id, idea.id, target.version))
        if found.evidence_status != "available" or found.reason is None or found.return_condition is None or content is None:
            return
        reason = found.reason if len(found.reason) <= 600 else f"{found.reason[:599]}…"
        condition = found.return_condition if len(found.return_condition) <= 600 else f"{found.return_condition[:599]}…"
        body = (
            f"Последнее решение по проекту\n{name} · редакция {target.version}"
            f"\n\nПричина\n{reason}\n\nУсловие возврата\n{condition}\n\nКод для журнала {target.code}"
        )
    with context.journal.guard_epoch(context.epoch):
        now = datetime.now(UTC)
        if not context_available(db, context, now):
            return
        if content is not None and not proposal_available(db, context.snapshot, content, now=now):
            return
        if expires_with_policy(context, action) > datetime.now(UTC):
            send_card(chat_id, body, None)


def send_input_receipt(
    db: Session, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    effect: Effect, send_card: SendCard,
) -> None:
    if effect.input_request is None:
        return
    linked = linked_delivery(db, workspace_id, bot, effect.delivery_id)
    binding = db.get(ManualCaptureBinding, (workspace_id, effect.input_request))
    if linked is None or binding is None:
        return
    chat_id, delivery = linked
    scope = CaptureScope(workspace_id, binding.source_id, binding.policy_ref)
    if not lock_delivery_sources(db, delivery, scope.source_id):
        return
    context = load_context(db, config, delivery, effect.version)
    if context is None:
        return
    row = db.scalar(select(Capture).where(
        Capture.workspace_id == workspace_id, Capture.source_id == scope.source_id,
        Capture.policy_ref == scope.policy_ref, Capture.manual_request_id == effect.input_request,
    ))
    if row is None:
        return
    revision = db.get(Revision, (workspace_id, scope.source_id, row.revision_id))
    origin = f"https://{PERSONAL_INPUT_HOST}/{effect.input_request}/{effect.prompt_action}"
    if revision is None or not revision.local_only or revision.origin != origin:
        return
    view = capture_view(db, context.snapshot, row)
    if view is None or view[0].title is None:
        return
    status = INPUT_STATUS.get(view[0].status, "Запись сохранена.")
    ref = EvidenceRef(scope, row.revision_id)
    line_count = db.scalar(
        snapshots(ref).where(OCRSnapshot.version == 1)
        .with_only_columns(func.jsonb_array_length(OCRSnapshot.lines))
    )
    body = f"Ответ получен\n{view[0].title} · {row.id}\n{status}\nЗапись доступна во «Входящих» в Web."
    if line_count is not None:
        status = "Текст распознан." if line_count else "Текст на снимке не найден."
        project = db.get(Project, (workspace_id, context.idea.project_id))
        where = f" в проекте «{project.name}»" if project is not None else ""
        body = f"Снимок принят\n{status}\nКвитанция {row.id}\nВо «Входящих» в Web откройте «{view[0].title}»{where}."
    with context.journal.guard_epoch(context.epoch):
        now = datetime.now(UTC)
        if context_available(db, context, now) and evidence_available(
            db, context.snapshot, [ref], AccessMode.ANALYZE, now=now,
            use="media_derived" if line_count is not None else "material",
        ):
            send_card(chat_id, body, None)


def deliver_effect(
    factory: sessionmaker[Session], config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    effect: Effect, send_card: SendCard,
) -> None:
    try:
        if effect.kind == "history_result":
            # Commit the code before sending it. A lost send acknowledgement can still leave it in the chat.
            with ExitStack() as stack, factory.begin() as db:
                linked = linked_delivery(db, workspace_id, bot, effect.delivery_id)
                if linked is None:
                    return
                target = prepare_history(db, stack, config, linked[1], effect)
            with factory.begin() as db:
                linked = linked_delivery(db, workspace_id, bot, effect.delivery_id)
                if linked is not None:
                    send_history(db, config, *linked, effect, target, send_card)
            return
        if effect.kind == "input_receipt":
            with factory.begin() as db:
                send_input_receipt(db, config, workspace_id, bot, effect, send_card)
            return
        with factory.begin() as db:
            resolved = effect_context(db, config, workspace_id, bot, effect)
            if resolved is None:
                return
            _, delivery, context, draft = resolved
            compare_version = latest_version(db, context.idea) if effect.kind == "compare" else None
            comparison = load_context(db, config, delivery, compare_version) if compare_version is not None else None
            if compare_version is not None and (comparison is None or comparison.epoch != context.epoch):
                return
            prepared = render_effect(db, delivery, context, effect.kind, draft, datetime.now(UTC), comparison)
            prepared_epoch = context.epoch
        # A delivered keyboard must have durable actions, even if its acknowledgement is lost.
        with factory.begin() as db:
            resolved = effect_context(db, config, workspace_id, bot, effect)
            if resolved is None:
                return
            chat_id, delivery, context, draft = resolved
            if context.epoch != prepared_epoch:
                return
            comparison = None
            if compare_version is not None:
                if latest_version(db, context.idea) != compare_version:
                    return
                comparison = load_context(db, config, delivery, compare_version)
                if comparison is None or comparison.epoch != prepared_epoch:
                    return
            prompt_action = db.get(PersonalBotAction, effect.prompt_action) if effect.prompt_action is not None else None
            for body, markup, prompt in prepared:
                with context.journal.guard_epoch(context.epoch):
                    now = datetime.now(UTC)
                    if not context_available(db, context, now) or (
                        comparison is not None and not context_available(db, comparison, now)
                    ):
                        return
                    now = datetime.now(UTC)
                    if (
                        effect_expired(context, effect, now)
                        or draft is not None and expires_with_policy(context, draft) <= now
                        or prompt_action is not None and expires_with_policy(context, prompt_action) <= now
                    ):
                        return
                    message_id = send_card(chat_id, body, markup)
                if prompt and draft is not None:
                    draft.prompt_message_id = message_id
                elif prompt and effect.prompt_action is not None:
                    action = db.get(PersonalBotAction, effect.prompt_action)
                    if action is not None:
                        now = datetime.now(UTC)
                        # A lost acknowledgement must leave the previous invitation usable.
                        db.execute(update(PersonalBotAction).where(
                            PersonalBotAction.delivery_id == delivery.id, PersonalBotAction.id != action.id,
                            PersonalBotAction.kind == action.kind, PersonalBotAction.prompt_message_id.is_not(None),
                            PersonalBotAction.expires_at > now,
                        ).values(expires_at=now))
                        action.prompt_message_id = message_id
                        action.expires_at = min(action.expires_at, now + DRAFT_ACTION_TTL)
    except (BotSendUnknown, JournalUnavailable):
        return


def effect_context(
    db: Session, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig, effect: Effect,
) -> tuple[int, PersonalBotDelivery, CardContext, PersonalBotDraft | None] | None:
    linked = linked_delivery(db, workspace_id, bot, effect.delivery_id)
    if linked is None:
        return None
    chat_id, delivery = linked
    context = load_context(db, config, delivery, effect.version)
    now = datetime.now(UTC)
    if context is None or effect_expired(context, effect, now):
        return None
    draft = draft_for(db, delivery) if effect.draft_id else None
    if effect.draft_id and (
        draft is None or draft.id != effect.draft_id or draft.step != effect.step or expires_with_policy(context, draft) <= now
    ):
        return None
    if effect.prompt_action is not None:
        prompt_kind = PROMPT_EFFECTS.get(effect.kind)
        action = available_prompt(db, delivery, effect, prompt_kind or "personal_input")
        if (
            action is None or expires_with_policy(context, action) <= now
            or (prompt_kind is not None and action.prompt_message_id is not None)
        ):
            return None
    if draft is not None and db.get(Decision, (workspace_id, delivery.idea_id, draft.version)) is not None:
        db.delete(draft)
        return None
    return chat_id, delivery, context, draft


def render_effect(
    db: Session, delivery: PersonalBotDelivery, context: CardContext,
    kind: str, draft: PersonalBotDraft | None, now: datetime, comparison: CardContext | None,
) -> list[tuple[str, Markup | None, bool]]:
    version, idea = context.proposal.version, context.idea
    code = f"Код для журнала {delivery.code}"
    if kind == "basis":
        evidence = db.get(Revision, (idea.workspace_id, context.content.source_id, context.content.revision_id))
        if evidence is None:
            return []
        fragments = proposal_fragments(db, context.content)
        quote = "\n".join(fragment.quote for fragment in fragments[:2]) or evidence.body or ""
        return [(f"Основание · редакция {version}\n\n{quote[:650]}\n\n{evidence.origin if len(evidence.origin) <= 500 else code}", None, False)]
    if kind == "more":
        keyboard = actionable_markup([
            [action_button(db, delivery, "personal_input", "Ответить боту", now)],
            [action_button(db, delivery, "history_query", "Найти прошлую причину", now)],
        ])
        return [(f"{code}\nНа компьютере откройте «Решения» и введите код.", keyboard, False)]
    if kind == "history_prompt":
        name = confirmed_name(db, idea.workspace_id, idea.project_id)
        if name is None:
            return []
        keyboard = actionable_markup([[
            action_button(db, delivery, "history_current", "Найти по этому проекту", now, ttl=DRAFT_ACTION_TTL),
        ]])
        return [
            (f"Найти прошлую причину\nПроект · {name}", keyboard, False),
            ("Для поиска по другому проекту ответьте его полным названием.", {"force_reply": True}, True),
        ]
    if kind == "input_prompt":
        return [("Ответить на карточку\nПришлите свою заметку, вопрос или снимок.", {"force_reply": True}, True)]
    if kind == "invalid_input":
        return [("Ответьте на приглашение своим текстом до 4096 символов.", None, False)]
    if kind == "input_unavailable":
        return [("Запись не сохранена. Для ручного захвата нужен один источник с действующим допуском.", None, False)]
    if kind == "photo_disabled":
        return [("Снимок не сохранён. Локальное распознавание сейчас недоступно.", None, False)]
    if kind == "photo_archived":
        return [("Снимок не сохранён. Проект в архиве. Откройте карточку действующего проекта.", None, False)]
    if kind in ("photo_failed", "photo_invalid"):
        detail = "Пришлите одно фото до 5 МБ." if kind == "photo_invalid" else "Пришлите снимок ещё раз."
        keyboard = actionable_markup([[
            action_button(db, delivery, "personal_input", "Отправить снимок снова", now),
        ]])
        return [(f"Снимок не сохранён\n{detail}", keyboard, False)]
    if kind == "receipt":
        stored = db.get(Decision, (idea.workspace_id, idea.id, version))
        if stored is None:
            return []
        receipt = view_decision(db, stored, idea, context.content)
        if receipt.evidence_status != "available":
            return []
        if delivery.version == version:
            footer = code
        else:
            alias = receipt_code(db, delivery, idea.id, version)
            footer = f"Код для журнала {alias}" if alias else "Откройте «Решения» для просмотра квитанции."
        messages: list[tuple[str, Markup | None, bool]] = [(
            f"Отказ сохранён · редакция {version}\n{receipt.decided_at:%d.%m.%Y %H:%M} UTC\nКвитанция {receipt.id}",
            None, False,
        )]
        messages.extend((piece, None, False) for piece in value_chunks(
            f"Причина\n{receipt.reason}\n\nУсловие возврата\n{receipt.return_condition}"
        ))
        messages.append((footer, None, False))
        return messages
    if draft is None:
        return []
    if kind == "invalid_text":
        return [("Ответьте текстом до 2000 символов на сообщение с вопросом.", None, False)]

    def button(action: str, label: str, *, choice: int | None = None, target: int | None = None) -> dict[str, str]:
        return action_button(db, delivery, action, label, now, draft=draft, choice=choice, version=target)

    rows = [[button("cancel", "Отменить")]]
    if kind == "reason":
        snapshot = db.get(ProjectSnapshot, (idea.workspace_id, idea.project_id, idea.project_revision))
        if snapshot is not None:
            rows = [[button("choose", constraint[:70], choice=index)]
                    for index, constraint in enumerate(snapshot.constraints)] + rows
        return [("Или выберите ограничение проекта.", actionable_markup(rows), False),
                ("Почему отклоняете предложение?", {"force_reply": True}, True)]
    if kind == "condition":
        rows.insert(0, [button("edit_reason", "К причине")])
        return [("Отказ пока в черновике.", actionable_markup(rows), False),
                ("Когда вернуться к предложению?", {"force_reply": True}, True)]
    if kind == "review":
        rows = [[button("confirm", "Сохранить отказ")], [button("edit_reason", "Изменить причину"),
                 button("edit_condition", "Изменить условие")]] + rows
        reason = snapshot_constraint(db, idea, draft.constraint_index) if draft.constraint_index is not None else draft.reason
        parts = value_chunks(f"Проверьте решение · редакция {version}\n\nПричина\n{reason}\n\nУсловие возврата\n{draft.return_condition}")
        return [(piece, actionable_markup(rows) if index == len(parts) - 1 else None, False)
                for index, piece in enumerate(parts)]
    if kind == "compare" and comparison is not None:
        newest = comparison.proposal.version
        if comparison.content.missing_evidence is None:
            rows.insert(0, [button("rebase", f"Проверить черновик для редакции {newest}", target=newest)])
        text = (f"Вышла редакция {newest}. Причина и условие остались в черновике.\n\n"
                f"Редакция {version}\n{context.content.summary[:440]}\n\n"
                f"Редакция {newest}\n{comparison.content.summary[:440]}")
        return [(text, actionable_markup(rows), False)]
    return []
