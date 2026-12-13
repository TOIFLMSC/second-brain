"""Handle a decision on an acknowledged card in the approved pilot chat."""

import logging
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.capture_models import Document, Revision
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.decisions import DeclineRequest, record_decline
from second_brain.pilot_delivery import PilotCard, SendPilotCard, load_card
from second_brain.pilot_probe import PILOT_ERRORS, ProbeUnavailable
from second_brain.preflight import BACKUP_MAX_AGE, LocalPilot
from second_brain.proposal_store import current_evidence
from second_brain.retention_access import operational_deadline, retention_observed
from second_brain.retention_policy import deadline
from second_brain.revoke import checked_journal, proposal_available
from second_brain.source_access import lock_source
from second_brain.telegram.bot import BotUpdate, lock_link, mark_update
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
)
from second_brain.telegram.bot_poll import BotTransportError
from second_brain.telegram.buttons import DRAFT_ACTION_TTL, PILOT_DECLINE, Markup, action_button
from second_brain.telegram.delivery import BotSendUnknown, confirmed
from second_brain.telegram.interactions import (
    BUTTON_ID,
    DESCRIPTION,
    NEUTRAL,
    Effect,
    Interaction,
    draft_effect,
    draft_for,
    linked_delivery,
    reply_link,
    step_to,
    value_chunks,
)

STALE = "Появилась новая редакция. Откройте актуальное предложение во «Входящих»."
EXPIRED = "Срок кнопки истёк. Откройте карточку по коду в Second Brain."
UNAVAILABLE_DRAFT = "Черновик недоступен. Откройте карточку по коду в Second Brain."
UNCONFIRMED = "Отказ не сохранён. Откройте редакцию в Second Brain по коду карточки."
PILOT_ACTIONS = {PILOT_DECLINE, "pilot_cancel", "pilot_reason", "pilot_condition", "pilot_confirm"}
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScopedCard:
    card: PilotCard
    valid_until: datetime

    def operation_end(self, record: PersonalBotDraft | PersonalBotAction) -> datetime:
        return min(self.valid_until, operational_deadline(self.card.target.snapshot, record.created_at, record.expires_at))


@dataclass(frozen=True)
class Prompt:
    text: str
    markup: Markup | None = None
    buttons: tuple[UUID, ...] = ()
    text_reply: bool = False


class PilotActions:
    def __init__(
        self, local: LocalPilot, factory: sessionmaker[Session], require: Callable[[], None],
        send: SendPilotCard, answer: Callable[[str, str | None], None],
    ) -> None:
        self.local = local
        self.factory = factory
        self.require = require
        self.send = send
        self.answer = answer

    def verify(self) -> None:
        try:
            self.require()
        except ProbeUnavailable:
            raise
        except PILOT_ERRORS:
            raise ProbeUnavailable("Pilot action authority changed") from None
        now = datetime.now(UTC)
        if now >= min(self.local.approval.expires_at, self.local.recovery.archive_created_at + BACKUP_MAX_AGE):
            raise ProbeUnavailable("Pilot action authority expired")

    def handle(self, update: BotUpdate) -> None:
        result = self.apply(update)
        if result is None:
            return
        if update.callback_query is not None:
            self.verify()
            try:
                self.answer(update.callback_query.id, result.answer)
            except BotTransportError:
                log.warning("Telegram did not acknowledge a pilot callback")
        elif result.answer is not None:
            until = min(self.local.approval.expires_at, self.local.recovery.archive_created_at + BACKUP_MAX_AGE)
            try:
                self.send_prompt(Prompt(result.answer), until)
            except BotSendUnknown:
                return
        if result.effect is not None:
            self.publish(result.effect)

    def apply(self, update: BotUpdate) -> Interaction | None:
        self.verify()
        selection = self.local.approval.selection
        with ExitStack() as guard, self.factory.begin() as db:
            now = datetime.now(UTC)
            if not mark_update(db, selection.workspace_id, self.local.bot, update, now):
                return None
            match = self.match(db, update)
            if match is None:
                return None
            if isinstance(match, str):
                return Interaction(answer=match)
            delivery, action, draft = match
            if action is not None and action.expires_at <= now:
                return Interaction(answer=EXPIRED)
            scoped = self.scope(db, delivery)
            if isinstance(scoped, str):
                return Interaction(answer=scoped)
            until = scoped.operation_end(action) if action is not None else scoped.valid_until
            if until <= datetime.now(UTC):
                return Interaction(answer=EXPIRED)
            if draft is not None and scoped.operation_end(draft) <= datetime.now(UTC):
                if action is None:
                    return Interaction(Effect(delivery.id, delivery.version, "unavailable_draft", valid_until=until))
                if action.kind != PILOT_DECLINE:
                    return Interaction(answer=UNAVAILABLE_DRAFT)
                db.delete(draft)
                db.flush()
                draft = None
            if draft is not None:
                until = min(until, scoped.operation_end(draft))
            result = self.advance(db, delivery, scoped, action, draft, update)
            if result is None:
                return None
            db.flush()
            target = scoped.card.target
            guard.enter_context(target.journal.guard_epoch(target.snapshot.epoch))
            self.require_until(until)
            return replace(result, effect=replace(result.effect, valid_until=until)) if result.effect is not None else result

    def match(
        self, db: Session, update: BotUpdate,
    ) -> tuple[PersonalBotDelivery, PersonalBotAction | None, PersonalBotDraft | None] | str | None:
        selection = self.local.approval.selection
        workspace, bot = selection.workspace_id, self.local.bot
        callback = update.callback_query
        if callback is not None:
            message = callback.message
            if (
                message is None or message.chat.type != "private" or message.chat.id != selection.chat_id
                or message.forward_origin is not None or callback.sender.is_bot or callback.sender.id != selection.owner_user_id
                or message.sender is None or not message.sender.is_bot or message.sender.id != bot.bot_id
                or callback.data is None or not BUTTON_ID.fullmatch(callback.data)
            ):
                return None
            link = confirmed(lock_link(db, workspace, bot), bot)
            if link is None or (link.link_id, link.user_id, link.chat_id) != (
                selection.link_id, selection.owner_user_id, selection.chat_id,
            ):
                return None
            action = db.get(PersonalBotAction, UUID(hex=callback.data))
            if action is None or action.kind not in PILOT_ACTIONS:
                return None
            delivery = db.get(PersonalBotDelivery, action.delivery_id)
            if (
                delivery is None or delivery.workspace_id != workspace or delivery.bot_id != bot.bot_id
                or delivery.link_id != selection.link_id or action.version != delivery.version
            ):
                return None
            if action.prompt_message_id is None:
                return UNCONFIRMED
            if (
                delivery.state != "sent" or action.prompt_message_id != message.message_id
                or (action.kind == PILOT_DECLINE and delivery.message_id != message.message_id)
            ):
                return None
            return delivery, action, draft_for(db, delivery)
        reply = update.message
        if (
            reply is None or reply.photo is not None or reply.reply_to_message is None
            or reply_link(db, workspace, bot, reply) != selection.link_id
        ):
            return None
        pair = db.execute(select(PersonalBotDraft, PersonalBotDelivery).join(
            PersonalBotDelivery, PersonalBotDelivery.id == PersonalBotDraft.delivery_id,
        ).join(Idea, (Idea.workspace_id == PersonalBotDelivery.workspace_id) & (Idea.id == PersonalBotDelivery.idea_id)).where(
            PersonalBotDelivery.workspace_id == workspace, PersonalBotDelivery.bot_id == bot.bot_id,
            PersonalBotDelivery.link_id == selection.link_id, PersonalBotDelivery.state == "sent",
            PersonalBotDraft.prompt_message_id == reply.reply_to_message.message_id, Idea.source_id == selection.source_id,
        )).one_or_none()
        if pair is None:
            return None
        draft, delivery = pair
        return delivery, None, draft

    def scope(self, db: Session, delivery: PersonalBotDelivery) -> ScopedCard | str:
        approval = self.local.approval
        selection = approval.selection
        workspace, source = selection.workspace_id, selection.source_id
        lock_source(db, workspace, source)
        idea = db.get(Idea, (workspace, delivery.idea_id))
        key = workspace, delivery.idea_id, delivery.version
        content, proposal = db.get(ProposalContent, key), db.get(Proposal, key)
        if idea is None or idea.source_id != source or content is None or proposal is None:
            return NEUTRAL
        document = db.get(Document, (workspace, source, idea.document_id))
        if document is None:
            return NEUTRAL
        approved_id = next((item for item in approval.message_ids if f"telegram:{item}" == document.external_key), None)
        if approved_id is None:
            return NEUTRAL
        _, snapshot = checked_journal(db, self.local.settings.revocations, workspace)
        if snapshot.epoch != self.local.identity.epoch:
            raise ProbeUnavailable("Pilot action journal changed")
        if not proposal_available(db, snapshot, content, now=datetime.now(UTC)):
            return NEUTRAL
        if not current_evidence(db, workspace, source, content.revision_id, exact=True):
            return STALE
        card = load_card(db, self.local, approved_id, proposal.id)
        observed = db.scalar(select(retention_observed(snapshot, Revision)).where(
            Revision.workspace_id == workspace, Revision.source_id == source, Revision.id == content.revision_id,
        ))
        if observed is None:
            return NEUTRAL
        retained_until = deadline(snapshot.retention, observed, "telegram", "derived")
        valid_until = min(approval.expires_at, self.local.recovery.archive_created_at + BACKUP_MAX_AGE)
        return ScopedCard(card, min(valid_until, retained_until) if retained_until is not None else valid_until)

    def require_until(self, until: datetime) -> None:
        self.verify()
        if datetime.now(UTC) >= until:
            raise ProbeUnavailable("Pilot action expired at the operation boundary")

    def advance(
        self, db: Session, delivery: PersonalBotDelivery, scoped: ScopedCard,
        action: PersonalBotAction | None, draft: PersonalBotDraft | None, update: BotUpdate,
    ) -> Interaction | None:
        now = datetime.now(UTC)
        existing = db.get(Decision, (delivery.workspace_id, delivery.idea_id, delivery.version))
        if existing is not None:
            return Interaction(answer=f"Отказ сохранён · редакция {delivery.version}. Код {delivery.code}.")
        if action is not None and action.kind == PILOT_DECLINE:
            if scoped.card.content.missing_evidence is not None:
                return Interaction(answer=NEUTRAL)
            if draft is None:
                draft = PersonalBotDraft(
                    id=uuid4(), delivery_id=delivery.id, workspace_id=delivery.workspace_id, idea_id=delivery.idea_id,
                    version=delivery.version, stage="reason", step=0, created_at=now, expires_at=now + DRAFT_ACTION_TTL,
                )
                db.add(draft)
            step_to(draft, draft.stage, now)
            return Interaction(draft_effect(delivery, draft))
        if (
            draft is None or draft.version != delivery.version
            or (action is not None and (draft.id, draft.step) != (action.draft_id, action.step))
        ):
            return Interaction(answer=UNAVAILABLE_DRAFT)
        if action is None:
            message = update.message
            try:
                value = DESCRIPTION.validate_python(message.text if message is not None else None)
            except ValidationError:
                return Interaction(Effect(delivery.id, delivery.version, "invalid_text", draft.id, draft.step))
            if draft.stage == "reason":
                draft.reason = value
                step_to(draft, "review" if draft.return_condition else "condition", now)
            elif draft.stage == "condition" and draft.reason:
                draft.return_condition = value
                step_to(draft, "review", now)
            else:
                return None
        elif action.kind == "pilot_cancel":
            db.delete(draft)
            return Interaction(answer="Черновик отменён.")
        elif action.kind == "pilot_reason":
            step_to(draft, "reason", now)
        elif action.kind == "pilot_condition" and draft.reason:
            step_to(draft, "condition", now)
        elif action.kind == "pilot_confirm" and draft.stage == "review" and draft.reason and draft.return_condition:
            _, created = record_decline(db, self.local.settings.revocations, delivery.workspace_id, DeclineRequest(
                proposal_id=scoped.card.proposal.id, expected_version=delivery.version, action_key=action.id,
                reason=draft.reason, return_condition=draft.return_condition,
            ))
            db.delete(draft)
            return Interaction(Effect(delivery.id, delivery.version, "receipt")) if created else Interaction(
                answer=f"Отказ сохранён · редакция {delivery.version}. Код {delivery.code}.",
            )
        else:
            return Interaction(answer=NEUTRAL)
        return Interaction(draft_effect(delivery, draft))

    def effect_card(
        self, db: Session, effect: Effect,
    ) -> tuple[PersonalBotDelivery, ScopedCard, PersonalBotDraft | None] | None:
        selection = self.local.approval.selection
        linked = linked_delivery(db, selection.workspace_id, self.local.bot, effect.delivery_id)
        if linked is None:
            return None
        chat, delivery = linked
        if (
            chat != selection.chat_id or delivery.link_id != selection.link_id
            or delivery.state != "sent" or delivery.version != effect.version
        ):
            return None
        scoped = self.scope(db, delivery)
        if (
            isinstance(scoped, str) or scoped.valid_until <= datetime.now(UTC)
            or effect.valid_until is not None and effect.valid_until <= datetime.now(UTC)
        ):
            return None
        saved = db.get(Decision, (delivery.workspace_id, delivery.idea_id, delivery.version))
        if effect.kind == "receipt":
            return (delivery, scoped, None) if saved is not None else None
        if saved is not None:
            return None
        if effect.kind == "unavailable_draft":
            return delivery, scoped, None
        draft = draft_for(db, delivery)
        if (
            draft is None or (draft.id, draft.step, draft.version) != (effect.draft_id, effect.step, effect.version)
            or scoped.operation_end(draft) <= datetime.now(UTC)
        ):
            return None
        return delivery, scoped, draft

    def publish(self, effect: Effect) -> None:
        self.verify()
        with self.factory.begin() as db:
            prepared = self.effect_card(db, effect)
            if prepared is None:
                return
            delivery, _, draft = prepared
            prompts = render_prompts(db, delivery, draft, effect.kind)
        with ExitStack() as guard, self.factory.begin() as db:
            prepared = self.effect_card(db, effect)
            if prepared is None:
                return
            delivery, scoped, draft = prepared
            until = scoped.operation_end(draft) if draft is not None else scoped.valid_until
            if effect.valid_until is not None:
                until = min(until, effect.valid_until)
            target = scoped.card.target
            guard.enter_context(target.journal.guard_epoch(target.snapshot.epoch))
            for prompt in prompts:
                actions = [db.get(PersonalBotAction, button) for button in prompt.buttons]
                if any(action is None for action in actions):
                    return
                self.require_until(until)
                try:
                    message_id = self.send_prompt(prompt, until)
                except BotSendUnknown:
                    return
                if prompt.text_reply and draft is not None:
                    draft.prompt_message_id = message_id
                for action in actions:
                    if action is not None:
                        action.prompt_message_id = message_id

    def send_prompt(self, prompt: Prompt, until: datetime) -> int:
        started = False

        def before_body() -> None:
            nonlocal started
            if started:
                raise BotSendUnknown("Pilot prompt transmission was already started")
            self.require_until(until)
            started = True

        message = self.send(self.local.approval.selection.chat_id, prompt.text, prompt.markup, before_body)
        if not started or type(message) is not int or not 0 < message < 2**63:
            raise BotSendUnknown("Pilot prompt acknowledgement was unavailable")
        return message


def render_prompts(
    db: Session, delivery: PersonalBotDelivery, draft: PersonalBotDraft | None, kind: str,
) -> tuple[Prompt, ...]:
    if kind == "receipt":
        return (Prompt(f"Отказ сохранён · редакция {delivery.version}\nКод карточки {delivery.code}."),)
    if kind == "unavailable_draft":
        return (Prompt(UNAVAILABLE_DRAFT),)
    if kind == "invalid_text":
        return (Prompt("Ответьте текстом до 2000 символов на подтверждённое приглашение."),)
    if draft is None:
        return ()
    now = datetime.now(UTC)

    def button(action: str, text: str) -> dict[str, str]:
        return action_button(db, delivery, action, text, now, draft=draft)

    def keyboard(text: str, rows: list[list[dict[str, str]]]) -> Prompt:
        return Prompt(text, {"inline_keyboard": rows}, tuple(UUID(hex=item["callback_data"]) for row in rows for item in row))

    cancel = [button("pilot_cancel", "Отменить")]
    fallback = f"Если бот не продолжит, откройте редакцию в Second Brain по коду {delivery.code}."
    if kind == "reason":
        return (
            keyboard("Отказ пока в черновике.", [cancel]),
            Prompt(f"Почему отклоняете предложение?\n\n{fallback}", {"force_reply": True}, text_reply=True),
        )
    if kind == "condition":
        return (
            keyboard("Отказ пока в черновике.", [[button("pilot_reason", "К причине")], cancel]),
            Prompt(f"Когда вернуться к предложению?\n\n{fallback}", {"force_reply": True}, text_reply=True),
        )
    if kind == "review" and draft.reason and draft.return_condition:
        parts = value_chunks(
            f"Проверьте решение · редакция {draft.version}\n\nПричина\n{draft.reason}\n\n"
            f"Условие возврата\n{draft.return_condition}",
        )
        return (
            *(Prompt(text) for text in parts[:-1]),
            keyboard(parts[-1], [
                [button("pilot_confirm", "Сохранить отказ")],
                [button("pilot_reason", "Изменить причину"), button("pilot_condition", "Изменить условие")],
                cancel,
            ]),
        )
    return ()
