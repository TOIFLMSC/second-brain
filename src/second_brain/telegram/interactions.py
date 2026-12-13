"""Process personal card callbacks and single-message draft reply steps."""

import re
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.capture_models import Revision
from second_brain.db import ProjectSnapshot
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.decisions import (
    DeclineRequest,
    record_decline,
    snapshot_constraint,
    view_decision,
)
from second_brain.ideas import Description, idea_proposals, proposal_fragments, readable_content
from second_brain.policy import AccessMode, CaptureScope, admit
from second_brain.projects import lock_project
from second_brain.proposal_store import current_evidence
from second_brain.revocation_journal import Journal, JournalConfig, JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.source_access import load_grant, lock_source
from second_brain.telegram.bot import BotCallback, BotMessage, BotUpdate, lock_link, mark_update
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
)
from second_brain.telegram.buttons import DRAFT_ACTION_TTL, Markup, action_button
from second_brain.telegram.delivery import BotSendUnknown, SendCard, confirmed, receipt_code

DESCRIPTION = TypeAdapter(Description)
BUTTON_ID = re.compile(r"[0-9a-f]{32}")
NEUTRAL = "Действие недоступно."


@dataclass(frozen=True)
class CardContext:
    idea: Idea
    proposal: Proposal
    content: ProposalContent
    journal: Journal
    epoch: int
    original_scope: CaptureScope | None = None

    @property
    def scope(self) -> CaptureScope:
        return CaptureScope(self.idea.workspace_id, self.content.source_id, self.content.policy_ref)

    @property
    def scopes(self) -> tuple[CaptureScope, ...]:
        if self.original_scope is not None and self.original_scope != self.scope:
            return (self.scope, self.original_scope)
        return (self.scope,)


@dataclass(frozen=True)
class Effect:
    delivery_id: UUID
    version: int
    kind: str
    draft_id: UUID | None = None
    step: int | None = None


@dataclass(frozen=True)
class Interaction:
    effect: Effect | None = None
    answer: str | None = None


def load_context(
    db: Session, config: JournalConfig | None, delivery: PersonalBotDelivery, version: int,
) -> CardContext | None:
    idea = db.get(Idea, (delivery.workspace_id, delivery.idea_id))
    if idea is None:
        return None
    lock_source(db, idea.workspace_id, idea.source_id)
    journal, snapshot = checked_journal(db, config, idea.workspace_id)
    original_scope = None
    if version != delivery.version:
        original = readable_content(db, config, idea, delivery.version)
        if original is None:
            return None
        original_scope = CaptureScope(idea.workspace_id, original.source_id, original.policy_ref)
    proposal = db.get(Proposal, (idea.workspace_id, idea.id, version))
    content = readable_content(db, config, idea, version) if proposal else None
    if proposal is None or content is None:
        return None
    return CardContext(idea, proposal, content, journal, snapshot.epoch, original_scope)


def pin_guard(db: Session, stack: ExitStack, context: CardContext, expires_at: datetime) -> None:
    db.flush()
    stack.enter_context(context.journal.guard_epoch(context.epoch))
    now = datetime.now(UTC)
    if expires_at <= now or any(admit(scope, AccessMode.ANALYZE, load_grant(db, scope), now=now).denied for scope in context.scopes):
        raise JournalUnavailable("Source grant expired before this action")


def action_matches_message(callback: BotCallback, action: PersonalBotAction, delivery: PersonalBotDelivery) -> bool:
    message = callback.message
    if message is None:
        return False
    if action.draft_id is None and (expected := delivery.message_id or delivery.observed_card_message_id) is not None:
        return message.message_id == expected
    keyboard = (message.reply_markup or {}).get("inline_keyboard")
    return isinstance(keyboard, list) and any(
        isinstance(button, dict) and button.get("callback_data") == callback.data
        for row in keyboard if isinstance(row, list) for button in row
    )


def draft_for(db: Session, delivery: PersonalBotDelivery) -> PersonalBotDraft | None:
    return db.scalar(select(PersonalBotDraft).where(PersonalBotDraft.delivery_id == delivery.id))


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
    if action.expires_at <= now:
        return Interaction(answer="Срок кнопки истёк. Откройте свежую карточку в Web.")
    if action.draft_id is None and delivery.message_id is None:
        delivery.observed_card_message_id = message.message_id

    if action.kind in ("basis", "more"):
        return Interaction(Effect(delivery.id, action.version, action.kind))
    draft = draft_for(db, delivery)
    if action.kind in ("decline", "confirm"):
        resolved = existing_receipt(db, delivery, action.version, draft)
        if resolved is not None:
            return resolved
    if action.kind in ("decline", "rebase", "confirm") and context.content.missing_evidence is not None:
        return Interaction(answer="Недостаточно данных. Проверьте основание в Web.")
    if action.kind == "decline":
        if draft is not None and draft.expires_at <= now:
            db.delete(draft)
            db.flush()
            draft = None
        if draft is None:
            draft = PersonalBotDraft(
                id=uuid4(), delivery_id=delivery.id, workspace_id=workspace_id, idea_id=context.idea.id,
                version=delivery.version, stage="reason", step=0, expires_at=now + DRAFT_ACTION_TTL,
            )
            db.add(draft)
        latest = latest_version(db, context.idea)
        step_to(draft, "compare" if draft.version != latest else draft.stage, now)
        pin_guard(db, stack, context, min(action.expires_at, draft.expires_at))
        return Interaction(draft_effect(delivery, draft))

    if (
        draft is None or draft.id != action.draft_id or draft.step != action.step or draft.expires_at <= now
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
        return resolved
    latest = latest_version(db, context.idea)
    if action.kind == "rebase" and action.version == latest and draft.stage == "compare":
        draft.version = latest
        resumed = "review" if draft.return_condition else "condition" if draft.reason or draft.constraint_index is not None else "reason"
        step_to(draft, resumed, now)
        pin_guard(db, stack, context, min(action.expires_at, draft.expires_at))
        return Interaction(draft_effect(delivery, draft))
    if latest != draft.version:
        step_to(draft, "compare", now)
        pin_guard(db, stack, context, min(action.expires_at, draft.expires_at))
        return Interaction(draft_effect(delivery, draft))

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
        pin_guard(db, stack, context, min(action.expires_at, draft.expires_at))
        return Interaction(Effect(delivery.id, action.version, "receipt"))
    else:
        return Interaction(answer=NEUTRAL)
    pin_guard(db, stack, context, min(action.expires_at, draft.expires_at))
    return Interaction(draft_effect(delivery, draft))


def receive_draft_text(
    db: Session, stack: ExitStack, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    message: BotMessage, now: datetime,
) -> Interaction:
    reference = message.reply_to_message
    if (
        message.chat.type != "private" or message.sender is None or message.sender.is_bot
        or message.sender.id != bot.owner_user_id or message.forward_origin is not None
        or reference is None or reference.sender is None or not reference.sender.is_bot or reference.sender.id != bot.bot_id
    ):
        return Interaction()
    link = confirmed(lock_link(db, workspace_id, bot), bot)
    if link is None or link.chat_id != message.chat.id:
        return Interaction()
    pair = db.execute(select(PersonalBotDraft, PersonalBotDelivery).join(
        PersonalBotDelivery, PersonalBotDelivery.id == PersonalBotDraft.delivery_id,
    ).where(
        PersonalBotDelivery.workspace_id == workspace_id, PersonalBotDelivery.bot_id == bot.bot_id,
        PersonalBotDelivery.link_id == link.link_id, PersonalBotDraft.prompt_message_id == reference.message_id,
        PersonalBotDraft.expires_at > now,
    )).one_or_none()
    if pair is None:
        return Interaction()
    draft, delivery = pair
    context = load_context(db, config, delivery, draft.version)
    if context is None:
        return Interaction()
    now = datetime.now(UTC)
    if draft.expires_at <= now:
        return Interaction()
    resolved = existing_receipt(db, delivery, draft.version, draft)
    if resolved is not None:
        return resolved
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
    original_deadline = draft.expires_at
    step_to(draft, next_stage, now)
    pin_guard(db, stack, context, original_deadline)
    return Interaction(draft_effect(delivery, draft))


def process_interaction(
    factory: sessionmaker[Session], config: JournalConfig | None, workspace_id: UUID,
    bot: BotConfig, update: BotUpdate, now: datetime,
) -> Interaction:
    try:
        # The database commits before the independent deletion journal guard is released.
        with ExitStack() as stack, factory.begin() as db:
            if not mark_update(db, workspace_id, bot, update, now):
                return Interaction()
            if update.callback_query is not None:
                return receive_callback(db, stack, config, workspace_id, bot, update.callback_query, now)
            if update.message is not None:
                return receive_draft_text(db, stack, config, workspace_id, bot, update.message, now)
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
        PersonalBotAction.delivery_id.in_(deliveries), PersonalBotAction.expires_at <= now - DRAFT_ACTION_TTL,
    ))


def actionable_markup(rows: list[list[dict[str, str]]]) -> Markup:
    return {"inline_keyboard": rows}


def value_chunks(value: str) -> list[str]:
    # Up to 1800 code points per message also bounds emoji encoded in two UTF-16 units.
    return [value[index:index + 1800] for index in range(0, len(value), 1800)]


def deliver_effect(
    factory: sessionmaker[Session], config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    effect: Effect, send_card: SendCard,
) -> None:
    try:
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
            scopes = set(context.scopes)
            if compare_version is not None:
                if latest_version(db, context.idea) != compare_version:
                    return
                comparison = load_context(db, config, delivery, compare_version)
                if comparison is None or comparison.epoch != prepared_epoch:
                    return
                scopes.update(comparison.scopes)
            for body, markup, prompt in prepared:
                with context.journal.guard_epoch(context.epoch):
                    if any(admit(scope, AccessMode.ANALYZE, load_grant(db, scope), now=datetime.now(UTC)).denied for scope in scopes):
                        return
                    message_id = send_card(chat_id, body, markup)
                if prompt and draft is not None:
                    draft.prompt_message_id = message_id
    except (BotSendUnknown, JournalUnavailable):
        return


def effect_context(
    db: Session, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig, effect: Effect,
) -> tuple[int, PersonalBotDelivery, CardContext, PersonalBotDraft | None] | None:
    link = confirmed(lock_link(db, workspace_id, bot), bot)
    delivery = db.get(PersonalBotDelivery, effect.delivery_id)
    if (
        link is None or link.chat_id is None or delivery is None or delivery.workspace_id != workspace_id
        or delivery.bot_id != bot.bot_id or delivery.link_id != link.link_id
    ):
        return None
    context = load_context(db, config, delivery, effect.version)
    if context is None:
        return None
    draft = draft_for(db, delivery) if effect.draft_id else None
    if effect.draft_id and (
        draft is None or draft.id != effect.draft_id or draft.step != effect.step or draft.expires_at <= datetime.now(UTC)
    ):
        return None
    if draft is not None and db.get(Decision, (workspace_id, delivery.idea_id, draft.version)) is not None:
        db.delete(draft)
        return None
    return link.chat_id, delivery, context, draft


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
        return [(f"{code}\nНа компьютере откройте «Решения» и введите код.", None, False)]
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
            alias = receipt_code(db, delivery, version)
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
