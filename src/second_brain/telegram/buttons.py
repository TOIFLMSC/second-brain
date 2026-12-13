from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy.orm import Session

from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
)

Markup = dict[str, object]
CARD_ACTION_TTL = timedelta(days=7)
DRAFT_ACTION_TTL = timedelta(minutes=30)
PILOT_DECLINE = "pilot_decline"


def action_button(
    db: Session, delivery: PersonalBotDelivery, kind: str, label: str, now: datetime,
    *, draft: PersonalBotDraft | None = None, choice: int | None = None, version: int | None = None,
    ttl: timedelta = CARD_ACTION_TTL,
) -> dict[str, str]:
    action_id = uuid4()
    db.add(PersonalBotAction(
        id=action_id, delivery_id=delivery.id, kind=kind,
        version=version if version is not None else draft.version if draft else delivery.version,
        draft_id=draft.id if draft else None, step=draft.step if draft else None, choice=choice,
        expires_at=draft.expires_at if draft else now + ttl,
        created_at=now,
    ))
    return {"text": label, "callback_data": action_id.hex}


def card_buttons(db: Session, delivery: PersonalBotDelivery, now: datetime, *, allow_decline: bool) -> Markup:
    primary = [action_button(db, delivery, "basis", "Посмотреть основание", now)]
    if allow_decline:
        primary.append(action_button(db, delivery, "decline", "Отклонить", now))
    return {"inline_keyboard": [primary, [action_button(db, delivery, "more", "Ещё", now)]]}
