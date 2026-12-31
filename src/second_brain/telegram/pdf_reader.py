"""Extract native Telegram PDF text inside the authenticated reader."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.fetch import DocumentBody, read_pdf
from second_brain.analysis.ocr import TesseractEngine
from second_brain.analysis.pdf_ocr import AsyncOcrEngine
from second_brain.jobs import (
    TELEGRAM_PDF_PREFIX,
    Lease,
    complete,
    enqueue_telegram_pdf,
    retry,
    settle,
    telegram_job_message,
)
from second_brain.revocation_journal import JournalUnavailable
from second_brain.settings import Settings
from second_brain.telegram.directory import DirectoryError
from second_brain.telegram.media_jobs import MediaScope, claim_media, media_scope, superseded_media
from second_brain.telegram.models import TelegramBinding, TelegramCapturePdf, TelegramPdfSnapshot
from second_brain.telegram.mtproto_media import MediaUnavailable, MtprotoMedia
from second_brain.telegram.normalize import PdfReference

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PdfTarget:
    scope: MediaScope
    pdf: PdfReference


class TelegramPdfReader:
    def __init__(
        self, factory: sessionmaker[Session], settings: Settings, transport: MtprotoMedia,
        ocr_engine: AsyncOcrEngine | None = None,
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.transport = transport
        self.ocr_engine = ocr_engine
        if self.ocr_engine is None and settings.telegram_pdf_ocr_sources and settings.ocr_executable is not None:
            self.ocr_engine = TesseractEngine(settings.ocr_executable)

    def claim(self) -> Lease | None:
        with self.factory.begin() as db:
            return claim_media(
                db, self.settings.revocations, pdf_sources=self.settings.telegram_pdf_sources,
                pdf_scan_sources=self.settings.telegram_pdf_ocr_sources,
            )

    def target(self, db: Session, lease: Lease) -> PdfTarget | None:
        message_id = telegram_job_message(lease.stage, TELEGRAM_PDF_PREFIX)
        scope = media_scope(db, self.settings.revocations, lease, self.settings.telegram_pdf_sources)
        if message_id is None or scope is None:
            return None
        row = db.get(TelegramCapturePdf, (lease.workspace_id, lease.source_id, lease.revision_id, message_id))
        if row is None or row.policy_ref != lease.policy_ref:
            return None
        return PdfTarget(scope, PdfReference(row.message_id, row.document_id, row.grouped_id, row.edited_at, row.size))

    def read_target(self, lease: Lease) -> PdfTarget | None:
        with self.factory.begin() as db:
            return self.target(db, lease)

    def save(self, lease: Lease, target: PdfTarget, result: DocumentBody, fetched_at: datetime) -> None:
        with self.factory.begin() as db:
            if self.target(db, lease) != target:
                raise MediaUnavailable("pdf_grant_changed")
            if complete(db, lease):
                db.add(TelegramPdfSnapshot(
                    workspace_id=lease.workspace_id, source_id=lease.source_id, revision_id=lease.revision_id,
                    message_id=target.pdf.message_id,
                    origin=f"https://t.me/{target.scope.peer.username.lower()}/{target.pdf.message_id}",
                    text=result.text, pdf_pages=[page.model_dump() for page in result.pdf_pages],
                    pdf_ocr_pages=[page.model_dump(mode="json") for page in result.pdf_ocr_pages] or None,
                    fetched_at=fetched_at,
                ))
                enqueue_telegram_pdf(db, target.scope.ref, target.pdf.message_id, now=datetime.now(UTC), analysis=True)

    def fail(self, lease: Lease, reason: str, *, delay: timedelta | None = None) -> None:
        with self.factory.begin() as db:
            if reason == "pdf_grant_changed":
                if superseded_media(db, lease):
                    complete(db, lease)
                    return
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

    def stop_scope(self, lease: Lease, target: PdfTarget | None, reason: str) -> None:
        with self.factory.begin() as db:
            same_target = target is not None and self.target(db, lease) == target
            if settle(db, lease, state="failed", reason="pdf_access_changed") and same_target:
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
                raise MediaUnavailable("pdf_grant_changed")

            async def allowed() -> bool:
                return await asyncio.to_thread(self.read_target, lease) == target

            data = await self.transport.read_pdf(target.scope.rule, target.scope.peer, target.pdf, allowed)
            fetched_at = datetime.now(UTC)
            if not await allowed():
                raise MediaUnavailable("pdf_grant_changed")
            scanner = self.ocr_engine if lease.source_id in self.settings.telegram_pdf_ocr_sources else None
            result = await read_pdf(data, scanner=scanner, allowed=allowed)
            del data
            if not await allowed():
                raise MediaUnavailable("pdf_grant_changed")
            if result is None:
                raise MediaUnavailable("pdf_scan_unavailable" if scanner is not None else "pdf_text_unavailable")
            await asyncio.wait_for(self.transport.current_pdf(target.scope.rule, target.scope.peer, target.pdf, allowed), 15)
            await asyncio.to_thread(self.save, lease, target, result, fetched_at)
        except MediaUnavailable as exc:
            await asyncio.to_thread(self.fail, lease, str(exc))
        except DirectoryError as exc:
            if exc.reason == "rate_limited":
                wait = max(10, self.transport.directory.retry_after - monotonic())
                await asyncio.to_thread(self.fail, lease, "pdf_rate_limited", delay=timedelta(seconds=wait))
            elif exc.reason in ("unavailable", "session_expired"):
                await asyncio.to_thread(self.fail, lease, "transient_error")
            else:
                await asyncio.to_thread(self.stop_scope, lease, target, exc.reason)
        except (OSError, TimeoutError):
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
                logger.warning("Telegram PDF job unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(2)
