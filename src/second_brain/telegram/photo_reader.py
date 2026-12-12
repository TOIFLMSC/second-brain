"""Drain revision-bound photo jobs inside the authenticated Telegram reader."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import monotonic

from sqlalchemy import select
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
from second_brain.capture_models import Revision
from second_brain.db import Owner
from second_brain.jobs import (
    TELEGRAM_PHOTO_PREFIX,
    Lease,
    claim,
    complete,
    owns_lease,
    retry,
    settle,
)
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.proposal_store import eligible_revision
from second_brain.revocation_journal import JournalUnavailable
from second_brain.revoke import can_publish, checked_journal
from second_brain.settings import Settings
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.models import TelegramBinding, TelegramCapturePhoto
from second_brain.telegram.mtproto_photos import MtprotoPhotos, PhotoUnavailable
from second_brain.telegram.normalize import Peer, PeerKind, PhotoReference, Role, SourceRule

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
        transport: MtprotoPhotos, engine: OCREngine,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.transport = transport
        self.engine = engine

    def claim(self) -> Lease | None:
        with self.factory.begin() as db:
            owner = db.scalar(select(Owner.workspace_id))
            if owner is None:
                return None
            _, snapshot = checked_journal(db, self.settings.revocations, owner)
            return claim(
                db, now=datetime.now(UTC), snapshot=snapshot,
                photo_sources=self.settings.telegram_photo_sources,
            )

    def target(self, db: Session, lease: Lease) -> PhotoTarget | None:
        ref = EvidenceRef(
            CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref), lease.revision_id,
        )
        if lease.source_id not in self.settings.telegram_photo_sources:
            return None
        if not can_publish(db, self.settings.revocations, [ref], AccessMode.ANALYZE):
            return None
        binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id), populate_existing=True)
        if binding is None or binding.policy_ref != lease.policy_ref or binding.paused:
            return None
        revision = db.get(Revision, (lease.workspace_id, lease.source_id, lease.revision_id))
        if revision is None or not eligible_revision(db, revision):
            return None
        value = lease.stage.removeprefix(TELEGRAM_PHOTO_PREFIX)
        if not value.isascii() or not value.isdecimal() or len(value) > 10:
            return None
        message_id = int(value)
        photo = db.get(TelegramCapturePhoto, (lease.workspace_id, lease.source_id, lease.revision_id, message_id))
        if photo is None or photo.policy_ref != lease.policy_ref or not owns_lease(db, lease):
            return None
        rule = SourceRule(
            binding.peer_id, binding.username, Role(binding.role), binding.since, binding.topic_id,
            binding.owner_id, frozenset(binding.allowed_authors), binding.paused,
        )
        peer = Peer(binding.peer_id, binding.username, PeerKind(binding.peer_kind), True, binding.forum)
        return PhotoTarget(
            ref, binding.generation, peer, rule,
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
                raise PhotoUnavailable("photo_grant_changed")
            if complete(db, lease):
                store_original(db, target.ref, digest, media_type, image, result)

    def stop_scope(self, lease: Lease, target: PhotoTarget | None, reason: str) -> None:
        with self.factory.begin() as db:
            if target is not None and self.target(db, lease) == target:
                binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id))
                if binding is not None:
                    binding.blocked_reason = reason
            settle(db, lease, state="failed", reason="photo_access_changed")

    async def work_once(self) -> bool:
        lease = await asyncio.to_thread(self.claim)
        if lease is None:
            return False
        target = None
        try:
            target = await asyncio.to_thread(self.read_target, lease)
            if target is None:
                raise PhotoUnavailable("photo_grant_changed")

            async def allowed() -> bool:
                return await asyncio.to_thread(self.read_target, lease) == target

            data = await self.transport.read(target.rule, target.peer, target.photo, allowed)
            if not await allowed():
                raise PhotoUnavailable("photo_grant_changed")
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                media_type = "image/png"
            elif data.startswith(b"\xff\xd8"):
                media_type = "image/jpeg"
            else:
                raise PhotoUnavailable("photo_format_unsupported")
            image = await asyncio.to_thread(prepare_image, data, media_type)
            result = await asyncio.to_thread(self.engine.recognize, image)
            if not await allowed():
                raise PhotoUnavailable("photo_grant_changed")
            await asyncio.wait_for(self.transport.current_photo(target.rule, target.peer, target.photo), timeout=15)
            await asyncio.to_thread(self.save_result, lease, target, sha256(data).hexdigest(), media_type, image, result)
        except PhotoUnavailable as exc:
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
