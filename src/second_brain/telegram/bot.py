"""Owner pairing and transactional processing for the personal Bot API worker."""

import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    digest,
    lock_owner_session,
)
from second_brain.db import Db, OwnerSession
from second_brain.settings import Settings
from second_brain.telegram.bot_config import MAX_TELEGRAM_ID, BotConfig
from second_brain.telegram.bot_models import (
    PersonalBotDelivery,
    PersonalBotDraft,
    PersonalBotLink,
    PersonalBotUpdate,
    PersonalBotUpdateFence,
)

LINK_WINDOW = timedelta(minutes=10)
UPDATE_HISTORY = timedelta(days=2)
router = APIRouter(prefix="/owner/telegram")
TelegramId = Annotated[int, Field(strict=True, gt=0, le=MAX_TELEGRAM_ID)]


class BotUser(BaseModel):
    id: TelegramId
    is_bot: bool


class BotChat(BaseModel):
    id: Annotated[int, Field(strict=True, ge=-MAX_TELEGRAM_ID, le=MAX_TELEGRAM_ID)]
    type: str


MessageId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]


class BotMessageReference(BaseModel):
    message_id: MessageId
    sender: BotUser | None = Field(default=None, alias="from")


class BotMessage(BaseModel):
    message_id: MessageId | None = None
    sender: BotUser | None = Field(default=None, alias="from")
    chat: BotChat
    text: str | None = None
    photo: object = None
    caption: object = None
    media_group_id: object = None
    forward_origin: object = None
    forward_from: object = None
    forward_from_chat: object = None
    forward_from_message_id: object = None
    forward_sender_name: object = None
    forward_date: object = None
    is_automatic_forward: bool = False
    sender_chat: object = None
    via_bot: object = None
    sender_business_bot: object = None
    external_reply: object = None
    quote: object = None
    reply_to_message: BotMessageReference | None = None

    @property
    def own_message(self) -> bool:
        return not self.is_automatic_forward and all(field is None for field in (
            self.forward_origin, self.forward_from, self.forward_from_chat, self.forward_from_message_id,
            self.forward_sender_name, self.forward_date, self.sender_chat, self.via_bot, self.sender_business_bot,
            self.external_reply, self.quote,
        ))


class BotCallbackMessage(BotMessageReference):
    chat: BotChat
    reply_markup: dict[str, object] | None = None
    forward_origin: object = None


class BotCallback(BaseModel):
    id: Annotated[str, Field(min_length=1, max_length=128)]
    sender: BotUser = Field(alias="from")
    message: BotCallbackMessage | None = None
    data: str | None = None


class BotUpdate(BaseModel):
    update_id: Annotated[int, Field(strict=True, ge=0, lt=2**63 - 1)]
    message: BotMessage | None = None
    callback_query: BotCallback | None = None


class LinkView(BaseModel):
    state: Literal["unconfigured", "unlinked", "waiting_start", "waiting_confirmation", "linked"]
    link_id: UUID | None = None
    expires_at: datetime | None = None


class LinkStart(LinkView):
    url: str


class LinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    link_id: UUID


class UnlinkRequest(LinkRequest):
    action: Literal["cancel", "unlink"]


def lock_bot(db: Session, workspace_id: UUID, bot_id: int) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:personal-bot:{workspace_id}:{bot_id}"},
    ).close()


def lock_link(db: Session, workspace_id: UUID, config: BotConfig) -> PersonalBotLink | None:
    lock_bot(db, workspace_id, config.bot_id)
    return db.get(PersonalBotLink, (workspace_id, config.bot_id), populate_existing=True, with_for_update=True)


def matches_context(link: PersonalBotLink, config: BotConfig) -> bool:
    return link.expected_user_id == config.owner_user_id


def link_view(
    link: PersonalBotLink | None, config: BotConfig, session_digest: str, now: datetime
) -> LinkView:
    if link is None or not matches_context(link, config):
        return LinkView(state="unlinked")
    if link.expires_at is None:
        return LinkView(state="linked", link_id=link.link_id)
    if link.expires_at <= now or link.session_digest != session_digest:
        return LinkView(state="unlinked")
    return LinkView(
        state="waiting_start" if link.user_id is None else "waiting_confirmation",
        link_id=link.link_id, expires_at=link.expires_at,
    )


def update_seen(db: Session, workspace_id: UUID, bot_id: int, update_id: int, now: datetime) -> bool:
    saved = db.get(PersonalBotUpdateFence, (workspace_id, bot_id, digest(str(update_id))))
    if saved is not None and saved.replay_until > now:
        return True
    receipt = db.get(PersonalBotUpdate, (workspace_id, bot_id, update_id))
    return receipt is not None and receipt.received_at > now - UPDATE_HISTORY


def mark_update(db: Session, workspace_id: UUID, config: BotConfig, update: BotUpdate, now: datetime) -> bool:
    db.execute(delete(PersonalBotUpdateFence).where(
        PersonalBotUpdateFence.workspace_id == workspace_id, PersonalBotUpdateFence.bot_id == config.bot_id,
        PersonalBotUpdateFence.replay_until <= now,
    )).close()
    db.execute(delete(PersonalBotUpdate).where(
        PersonalBotUpdate.workspace_id == workspace_id,
        PersonalBotUpdate.bot_id == config.bot_id,
        PersonalBotUpdate.received_at <= now - UPDATE_HISTORY,
    )).close()
    saved = db.scalar(insert(PersonalBotUpdateFence).values(
        workspace_id=workspace_id, bot_id=config.bot_id,
        update_digest=digest(str(update.update_id)),
        replay_until=func.coalesce(select(PersonalBotUpdate.received_at).where(
            PersonalBotUpdate.workspace_id == workspace_id, PersonalBotUpdate.bot_id == config.bot_id,
            PersonalBotUpdate.update_id == update.update_id,
        ).scalar_subquery(), now) + UPDATE_HISTORY,
    ).on_conflict_do_nothing().returning(PersonalBotUpdateFence.update_digest))
    if saved is None:
        return False
    receipt = db.scalar(insert(PersonalBotUpdate).values(
        workspace_id=workspace_id, bot_id=config.bot_id, update_id=update.update_id, received_at=now,
    ).on_conflict_do_nothing().returning(PersonalBotUpdate.update_id))
    return receipt is not None


def receive_start(
    db: Session, workspace_id: UUID, config: BotConfig, update: BotUpdate, now: datetime
) -> int | None:
    """Record receipt and consume an eligible pairing challenge in the caller's transaction."""
    if not mark_update(db, workspace_id, config, update, now):
        return None
    message = update.message
    if (
        message is None or message.sender is None or message.sender.is_bot
        or message.sender.id != config.owner_user_id or message.chat.type != "private"
        or message.chat.id <= 0 or message.forward_origin is not None
    ):
        return None
    start = re.fullmatch(r"/start(?:@([A-Za-z0-9_]+))? ([A-Za-z0-9_-]{43})", message.text or "")
    if start is None or (start[1] and start[1].casefold() != config.username.casefold()):
        return None
    link = lock_link(db, workspace_id, config)
    if (
        link is None or not matches_context(link, config) or link.expires_at is None
        or link.expires_at <= now or link.challenge_digest is None or link.session_digest is None
        or not hmac.compare_digest(link.challenge_digest, digest(start[2]))
    ):
        return None
    session = db.get(OwnerSession, link.session_digest, populate_existing=True)
    if session is None or session.expires_at <= now or session.workspace_id != workspace_id:
        return None
    link.challenge_digest = None
    link.user_id = message.sender.id
    link.chat_id = message.chat.id
    db.flush()
    return message.chat.id


def bot_config(request: Request) -> BotConfig | None:
    return cast(Settings, request.app.state.settings).personal_bot


def configured_bot(request: Request) -> BotConfig:
    config = bot_config(request)
    if config is None:
        raise HTTPException(503, "Personal Telegram bot unconfigured")
    return config


@router.get("/connection")
def status(db: Db, identity: OwnerIdentity, request: Request, response: Response) -> LinkView:
    response.headers["Cache-Control"] = "no-store"
    config = bot_config(request)
    if config is None:
        return LinkView(state="unconfigured")
    link = db.get(PersonalBotLink, (identity.workspace_id, config.bot_id))
    return link_view(link, config, identity.token_digest, datetime.now(UTC))


@router.post("/connection", status_code=201)
def start(db: Db, identity: MutationIdentity, request: Request, response: Response) -> LinkStart:
    config = configured_bot(request)
    lock_owner_session(db, identity.token_digest)
    existing = lock_link(db, identity.workspace_id, config)
    session = active_owner_session(db, identity.token_digest)
    if existing is not None:
        if existing.expires_at is None and matches_context(existing, config):
            raise HTTPException(409, "Personal Telegram chat already linked")
        db.delete(existing)
        db.flush()
    challenge = secrets.token_urlsafe(32)
    link = PersonalBotLink(
        workspace_id=identity.workspace_id, bot_id=config.bot_id, link_id=uuid4(),
        expected_user_id=config.owner_user_id, challenge_digest=digest(challenge),
        session_digest=identity.token_digest,
        expires_at=min(datetime.now(UTC) + LINK_WINDOW, session.expires_at),
    )
    db.add(link)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return LinkStart(
        state="waiting_start", link_id=link.link_id, expires_at=link.expires_at,
        url=f"https://t.me/{config.username}?start={challenge}",
    )


@router.post("/connection/confirm")
def confirm(
    body: LinkRequest, db: Db, identity: MutationIdentity, request: Request, response: Response
) -> LinkView:
    config = configured_bot(request)
    lock_owner_session(db, identity.token_digest)
    link = lock_link(db, identity.workspace_id, config)
    active_owner_session(db, identity.token_digest)
    if link is None or link.link_id != body.link_id or not matches_context(link, config):
        raise HTTPException(409, "Personal Telegram link unavailable")
    current = link_view(link, config, identity.token_digest, datetime.now(UTC))
    if current.state == "waiting_confirmation":
        link.expires_at = None
        link.session_digest = None
        db.commit()
    elif current.state != "linked":
        raise HTTPException(409, "Personal Telegram link unavailable")
    response.headers["Cache-Control"] = "no-store"
    return LinkView(state="linked", link_id=body.link_id)


@router.delete("/connection", status_code=204)
def unlink(body: UnlinkRequest, db: Db, identity: MutationIdentity, request: Request) -> Response:
    config = configured_bot(request)
    lock_owner_session(db, identity.token_digest)
    link = lock_link(db, identity.workspace_id, config)
    active_owner_session(db, identity.token_digest)
    if link is not None:
        if (
            link.link_id != body.link_id
            or (body.action == "unlink" and link.expires_at is not None)
            or (body.action == "cancel" and link.session_digest != identity.token_digest)
        ):
            raise HTTPException(409, "Personal Telegram link changed")
        deliveries = select(PersonalBotDelivery.id).where(
            PersonalBotDelivery.workspace_id == identity.workspace_id, PersonalBotDelivery.bot_id == config.bot_id,
            PersonalBotDelivery.link_id == link.link_id,
        )
        db.execute(delete(PersonalBotDraft).where(PersonalBotDraft.delivery_id.in_(deliveries)))
        db.delete(link)
        db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
