"""Drain revision-bound photo jobs inside the authenticated Telegram reader."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.ocr import (
    OCREngine,
    OCRInputError,
    OCRUnavailable,
    PreparedImage,
    Recognition,
    prepare_image,
)
from second_brain.analysis.ocr_store import store_original
from second_brain.jobs import (
    TELEGRAM_PHOTO_PREFIX,
    Lease,
    complete,
    retry,
    settle,
    telegram_job_message,
)
from second_brain.policy import EvidenceRef
from second_brain.revocation_journal import JournalUnavailable
from second_brain.settings import Settings
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.media_jobs import claim_media, media_scope
from second_brain.telegram.models import TelegramBinding, TelegramCapturePhoto
from second_brain.telegram.mtproto_media import MediaUnavailable, MtprotoMedia
from second_brain.telegram.normalize import Peer, PhotoReference, SourceRule

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PhotoTarget:
    ref: EvidenceRef
    generation: int
    peer: Peer
    rule: SourceRule
    photo: PhotoReference


class TelegramPhotoReader:
    def __init__(
        self, factory: sessionmaker[Session], settings: Settings,
        transport: MtprotoMedia, engine: OCREngine,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.transport = transport
        self.engine = engine

    def claim(self) -> Lease | None:
        with self.factory.begin() as db:
            return claim_media(db, self.settings.revocations, photo_sources=self.settings.telegram_photo_sources)

    def target(self, db: Session, lease: Lease) -> PhotoTarget | None:
        message_id = telegram_job_message(lease.stage, TELEGRAM_PHOTO_PREFIX)
        scope = media_scope(db, self.settings.revocations, lease, self.settings.telegram_photo_sources)
        if message_id is None or scope is None:
            return None
        photo = db.get(TelegramCapturePhoto, (lease.workspace_id, lease.source_id, lease.revision_id, message_id))
        if photo is None or photo.policy_ref != lease.policy_ref:
            return None
        return PhotoTarget(
            scope.ref, scope.generation, scope.peer, scope.rule,
            PhotoReference(photo.message_id, photo.photo_id, photo.grouped_id, photo.edited_at),
        )

    def read_target(self, lease: Lease) -> PhotoTarget | None:
        with self.factory.begin() as db:
            return self.target(db, lease)

    def fail(self, lease: Lease, reason: str, *, delay: timedelta | None = None) -> None:
        with self.factory.begin() as db:
            if reason == "photo_grant_changed":
                binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id))
                if binding is not None and binding.policy_ref == lease.policy_ref and (
                    binding.paused or self.target(db, lease) is not None
                ):
                    delay = timedelta(seconds=2)
            if delay is not None:
                settle(db, lease, state="ready", reason=reason, delay=delay, refund_attempt=True)
            elif reason == "transient_error":
                retry(db, lease)
            else:
                settle(db, lease, state="failed", reason=reason)

    def save_result(
        self, lease: Lease, target: PhotoTarget, digest: str, media_type: str,
        image: PreparedImage, result: Recognition,
    ) -> None:
        with self.factory.begin() as db:
            if self.target(db, lease) != target:
                raise MediaUnavailable("photo_grant_changed")
            if complete(db, lease):
                store_original(db, target.ref, digest, media_type, image, result)

    def stop_scope(self, lease: Lease, target: PhotoTarget | None, reason: str) -> None:
        with self.factory.begin() as db:
            same_target = target is not None and self.target(db, lease) == target
            if settle(db, lease, state="failed", reason="photo_access_changed") and same_target:
                binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id))
                if binding is not None:
                    binding.blocked_reason = reason

    async def work_once(self) -> bool:
        lease = await asyncio.to_thread(self.claim)
        if lease is None:
            return False
        target = None
        try:
            target = await asyncio.to_thread(self.read_target, lease)
            if target is None:
                raise MediaUnavailable("photo_grant_changed")

            async def allowed() -> bool:
                return await asyncio.to_thread(self.read_target, lease) == target

            data = await self.transport.read(target.rule, target.peer, target.photo, allowed)
            if not await allowed():
                raise MediaUnavailable("photo_grant_changed")
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                media_type = "image/png"
            elif data.startswith(b"\xff\xd8"):
                media_type = "image/jpeg"
            else:
                raise MediaUnavailable("photo_format_unsupported")
            image = await asyncio.to_thread(prepare_image, data, media_type)
            result = await asyncio.to_thread(self.engine.recognize, image)
            if not await allowed():
                raise MediaUnavailable("photo_grant_changed")
            await asyncio.wait_for(self.transport.current_photo(target.rule, target.peer, target.photo, allowed), timeout=15)
            await asyncio.to_thread(self.save_result, lease, target, sha256(data).hexdigest(), media_type, image, result)
        except MediaUnavailable as exc:
            await asyncio.to_thread(self.fail, lease, str(exc))
        except OCRInputError:
            await asyncio.to_thread(self.fail, lease, "photo_ocr_invalid")
        except DirectoryError as exc:
            if exc.reason == "rate_limited":
                wait = max(10, self.transport.directory.retry_after - monotonic())
                await asyncio.to_thread(self.fail, lease, "photo_rate_limited", delay=timedelta(seconds=wait))
            elif exc.reason in ("unavailable", "session_expired"):
                await asyncio.to_thread(self.fail, lease, "transient_error")
            else:
                await asyncio.to_thread(self.stop_scope, lease, target, exc.reason)
        except (TimeoutError, OCRUnavailable):
            await asyncio.to_thread(self.fail, lease, "transient_error")
        except JournalUnavailable:
            await asyncio.to_thread(self.fail, lease, "journal_unavailable", delay=timedelta(seconds=15))
        return True

    async def run(self, connected: Callable[[], bool]) -> None:
        while True:
            try:
                if connected() and await self.work_once():
                    continue
            except (JournalUnavailable, SQLAlchemyError) as exc:
                logger.warning("Telegram photo job unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(2)
