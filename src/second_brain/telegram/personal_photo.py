"""Verify, recognize and durably accept an owner-authored bot photo."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.ocr import (
    OCRInputError,
    OCRUnavailable,
    PreparedImage,
    Recognition,
    prepare_image,
)
from second_brain.analysis.ocr_store import store_original
from second_brain.capture_models import Capture, ManualCaptureBinding
from second_brain.db import Project
from second_brain.inbox import ManualCapture, lock_manual_request, manual_scope, save_manual_capture
from second_brain.policy import CaptureScope, EvidenceRef
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.telegram.bot import UPDATE_HISTORY, BotMessage, BotUpdate, mark_update
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.bot_models import PersonalBotUpdate
from second_brain.telegram.delivery import BotSendUnknown, SendCard
from second_brain.telegram.interactions import (
    CardContext,
    Effect,
    Interaction,
    grants_available,
    input_origin,
    input_request_id,
    load_context,
    lock_delivery_sources,
    pin_guard,
    prompt_reply,
)
from second_brain.telegram.personal_photo_transport import (
    PhotoAccessChanged,
    PhotoSize,
    PhotoUnavailable,
    image_media_type,
    select_photo,
)

DownloadPhoto = Callable[[PhotoSize, Callable[[], bool]], bytearray]
RecognizePhoto = Callable[[PreparedImage], Recognition]


@dataclass(frozen=True)
class PhotoTarget:
    delivery_id: UUID
    version: int
    action_id: UUID
    request_id: UUID
    scope: CaptureScope
    project_id: UUID
    epoch: int

    def effect(self, kind: str) -> Interaction:
        return Interaction(Effect(
            self.delivery_id, self.version, kind, prompt_action=self.action_id, input_request=self.request_id,
        ))


@dataclass(frozen=True)
class AuthorizedPhoto:
    target: PhotoTarget
    context: CardContext
    expires_at: datetime


@dataclass(frozen=True)
class PhotoResult:
    digest: str
    media_type: str
    image: PreparedImage
    recognition: Recognition


def authorize_photo(
    db: Session, config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    message: BotMessage, *, fresh_update: bool,
) -> AuthorizedPhoto | Interaction:
    pair = prompt_reply(db, workspace_id, bot, message)
    if pair is None or pair[0].kind != "personal_input":
        return Interaction()
    action, delivery = pair
    request_id = input_request_id(delivery, message)
    lock_manual_request(db, workspace_id, request_id)
    if db.get(ManualCaptureBinding, (workspace_id, request_id)) is not None:
        return Interaction(Effect(
            delivery.id, action.version, "input_receipt", prompt_action=action.id, input_request=request_id,
        ))
    if not fresh_update or action.expires_at <= datetime.now(UTC):
        return Interaction()
    try:
        scope = manual_scope(db, config, workspace_id, None)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        return Interaction(Effect(delivery.id, action.version, "input_unavailable", prompt_action=action.id))
    if not lock_delivery_sources(db, delivery, scope.source_id):
        return Interaction()
    context = load_context(db, config, delivery, action.version)
    now = datetime.now(UTC)
    if context is None or action.expires_at <= now or not grants_available(db, (*context.scopes, scope), now):
        return Interaction()
    target = PhotoTarget(delivery.id, action.version, action.id, request_id, scope, context.idea.project_id, context.epoch)
    project = db.get(Project, (workspace_id, context.idea.project_id))
    if project is None or project.archived_at is not None:
        return target.effect("photo_archived")
    return AuthorizedPhoto(target, context, action.expires_at)


def save_photo(
    db: Session, stack: ExitStack, config: JournalConfig | None,
    authorized: AuthorizedPhoto, caption: str, result: PhotoResult,
) -> Interaction:
    target = authorized.target
    scope = target.scope
    body = ManualCapture(
        request_id=target.request_id, title="Снимок из Telegram", origin=input_origin(target.request_id, target.action_id),
        note=SecretStr(caption), project_id=target.project_id,
    )
    receipt, _ = save_manual_capture(db, config, scope.workspace_id, body, scope, local_only=True)
    db.flush()
    capture = db.get(Capture, (scope.workspace_id, scope.source_id, receipt.capture_id))
    if capture is None:
        raise JournalUnavailable("Personal capture did not produce an authorized revision")
    store_original(db, EvidenceRef(scope, capture.revision_id), result.digest, result.media_type, result.image, result.recognition)
    pin_guard(db, stack, authorized.context, authorized.expires_at, scope)
    return target.effect("input_receipt")


def process_photo_reply(
    factory: sessionmaker[Session], config: JournalConfig | None, workspace_id: UUID, bot: BotConfig,
    update: BotUpdate, *, download: DownloadPhoto | None, recognize: RecognizePhoto | None, send: SendCard | None,
) -> Interaction:
    message = update.message
    if message is None:
        return Interaction()

    def was_unseen(db: Session) -> bool:
        seen = db.get(PersonalBotUpdate, (workspace_id, bot.bot_id, update.update_id))
        return seen is None or seen.received_at <= datetime.now(UTC) - UPDATE_HISTORY

    target: PhotoTarget | None = None

    def allowed(*, announce: bool = False) -> bool:
        with factory.begin() as db:
            state = authorize_photo(db, config, workspace_id, bot, message, fresh_update=was_unseen(db))
            if not isinstance(state, AuthorizedPhoto) or state.target != target:
                return False
            with state.context.journal.guard_epoch(state.context.epoch):
                now = datetime.now(UTC)
                if state.expires_at <= now or not grants_available(db, (*state.context.scopes, state.target.scope), now):
                    return False
                if announce and send is not None:
                    try:
                        send(message.chat.id, "Распознаём текст. Квитанция появится после сохранения.", None)
                    except BotSendUnknown:
                        pass
                return True

    def record_interaction() -> Interaction:
        try:
            with factory.begin() as db:
                fresh = mark_update(db, workspace_id, bot, update, datetime.now(UTC))
                state = authorize_photo(db, config, workspace_id, bot, message, fresh_update=fresh)
                return state if isinstance(state, Interaction) else Interaction()
        except (JournalUnavailable, HTTPException):
            with factory.begin() as db:
                mark_update(db, workspace_id, bot, update, datetime.now(UTC))
            return Interaction()

    try:
        with factory.begin() as db:
            checked = authorize_photo(db, config, workspace_id, bot, message, fresh_update=was_unseen(db))
        if isinstance(checked, Interaction):
            return record_interaction()
        target = checked.target
        caption = message.caption if isinstance(message.caption, str) else ""
        if download is None or recognize is None:
            record_interaction()
            return target.effect("photo_disabled")
        try:
            photo = select_photo(message.photo if message.media_group_id is None else None)
            if len(caption) > 1024 or "\0" in caption or (message.caption is not None and not isinstance(message.caption, str)):
                raise PhotoUnavailable("Invalid photo caption")
        except PhotoUnavailable:
            record_interaction()
            return target.effect("photo_invalid")
        if not allowed(announce=True):
            return record_interaction()
        data = download(photo, allowed)
        if not allowed():
            return record_interaction()
        media_type = image_media_type(data)
        digest = sha256(data).hexdigest()
        image = prepare_image(data, media_type)
        del data
        if not allowed():
            return record_interaction()
        result = PhotoResult(digest, media_type, image, recognize(image))
        with ExitStack() as stack, factory.begin() as db:
            fresh = mark_update(db, workspace_id, bot, update, datetime.now(UTC))
            validated = authorize_photo(db, config, workspace_id, bot, message, fresh_update=fresh)
            if isinstance(validated, Interaction):
                return validated
            if validated.target != target:
                return Interaction()
            return save_photo(db, stack, config, validated, caption.strip(), result)
    except (PhotoUnavailable, OCRInputError, OCRUnavailable):
        failed = record_interaction()
        return failed if failed.effect is not None or target is None else target.effect("photo_failed")
    except PhotoAccessChanged:
        return record_interaction()
    except (JournalUnavailable, HTTPException) as error:
        with factory.begin() as db:
            mark_update(db, workspace_id, bot, update, datetime.now(UTC))
        if (
            target is not None and isinstance(error, HTTPException) and isinstance(error.detail, dict)
            and error.detail.get("code") == "project_archived"
        ):
            return target.effect("photo_archived")
        return Interaction()
