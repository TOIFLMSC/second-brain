"""Apply authenticated channel updates to current, authorized source bindings."""

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from telethon import types

from second_brain.capture_models import Grant, PilotSourceGrant, Source
from second_brain.policy import AccessMode
from second_brain.revocation_journal import JournalSnapshot, JournalUnavailable
from second_brain.revoke import checked_journal, is_revoked
from second_brain.settings import Settings
from second_brain.sources import reconcile_binding
from second_brain.telegram.coverage import VerifiedRange
from second_brain.telegram.directory import ResolvedSource, SourceDirectory
from second_brain.telegram.models import TelegramBinding
from second_brain.telegram.mtproto_events import (
    RawUpdate,
    decode_raw,
    positioned_peer,
    unambiguous_positions,
)
from second_brain.telegram.normalize import EventKind, Peer, PeerKind, SourceRule, Update, normalize
from second_brain.telegram.reader import CoverageChanged, ReadBatch, read_batch

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 30
COVERAGE_CHECK_SECONDS = 15 * 60
MAX_ENVELOPES = 256


@dataclass(frozen=True)
class Target:
    workspace_id: UUID
    source_id: UUID
    generation: int
    peer: Peer


def admitted_targets(db: Session, settings: Settings) -> set[Target]:
    if settings.revocations is None:
        return set()
    now = datetime.now(UTC)
    binding = TelegramBinding
    rows = db.scalars(select(binding).join(Source, and_(
        Source.workspace_id == binding.workspace_id, Source.id == binding.source_id,
    )).join(Grant, and_(
        Grant.workspace_id == binding.workspace_id, Grant.source_id == binding.source_id,
        Grant.id == binding.policy_ref,
    )).where(
        Source.kind == "telegram", Source.is_public, Source.enabled,
        ~binding.paused, binding.blocked_reason.is_(None), Grant.mode.in_(("reference", "analyze")),
        Grant.revoked_at.is_(None), Grant.starts_at <= now, Grant.expires_at > now,
        ~select(PilotSourceGrant.source_id).where(
            PilotSourceGrant.workspace_id == binding.workspace_id,
            or_(PilotSourceGrant.source_id == binding.source_id,
                (PilotSourceGrant.peer_kind == binding.peer_kind) & (PilotSourceGrant.peer_id == binding.peer_id)),
        ).exists(),
    )).all()
    snapshots: dict[UUID, JournalSnapshot] = {}
    targets = set()
    for row in rows:
        if row.username is None:
            continue
        if row.workspace_id not in snapshots:
            _, snapshots[row.workspace_id] = checked_journal(db, settings.revocations, row.workspace_id)
        if not is_revoked(snapshots[row.workspace_id], row.source_id):
            targets.add(Target(
                row.workspace_id, row.source_id, row.generation,
                Peer(row.peer_id, row.username, PeerKind(row.peer_kind), public=True, forum=row.forum),
            ))
    return targets


class PushBatch:
    def __init__(self, updates: tuple[object, ...]) -> None:
        self.updates = updates
        self.gap_through: int | None = None
        self.immediate_recovery = False

    def receive(
        self, rule: SourceRule, found: ResolvedSource, after: int | None, mode: AccessMode, *, generation: int,
    ) -> ReadBatch | None:
        if after is None:
            return None
        remote = found.start_after or after
        observed = after
        positions: list[RawUpdate] = []
        received_at = datetime.now(UTC)
        needs_probe = False
        for update in self.updates:
            positioned = decode_raw(update, found.peer, AccessMode.REFERENCE, now=received_at)
            if positioned is None:
                # Metadata-only hints never promote the cursor or material.
                needs_probe = True
                pts = getattr(update, "pts", None)
                if isinstance(pts, int) and 0 < pts <= 2**31 - 1:
                    observed = max(observed, pts)
                continue
            span = positioned.coverage
            if span.through <= after:
                continue
            observed = max(observed, span.through)
            if mode is AccessMode.ANALYZE and any(
                normalize(item, rule, found.peer, mode) is not None for item in positioned.updates
            ):
                positioned = decode_raw(update, found.peer, mode, now=received_at) or positioned
            positions.append(positioned)
        clean, _ = unambiguous_positions(positions)
        verified = after
        retained: list[Update] = []
        for update in clean:
            span = update.coverage
            if span.after >= after:
                if span.after == verified:
                    verified = span.through
                retained.extend(update.updates)
        self.immediate_recovery = observed > verified or needs_probe
        observed = max(observed, remote)
        self.gap_through = observed if observed > verified else None
        if not retained and observed == after:
            return None
        proof = VerifiedRange(after, verified) if verified > after else None
        return ReadBatch(
            found.peer, generation, tuple(retained), verified=proof, observed_through=observed,
            track_transport=True, requested_after=after,
        )


def read_target(
    db: Session, settings: Settings, adapter: SourceDirectory, target: Target,
    pushed: PushBatch | None, *, verify_quiet: bool = False,
) -> bool:
    album_retry = False

    def schedule_albums() -> None:
        nonlocal album_retry
        album_retry = True

    if pushed is not None:
        def receive(rule: SourceRule, found: ResolvedSource, after: int | None, mode: AccessMode) -> ReadBatch | None:
            return pushed.receive(rule, found, after, mode, generation=target.generation)

        reconcile_binding(
            db, settings, target.workspace_id, target.source_id, target.generation, adapter,
            receive=receive, retry_albums=schedule_albums,
        )
        if pushed.gap_through is None:
            return album_retry
        if not pushed.immediate_recovery:
            return True

    has_more = False

    def recover(rule: SourceRule, found: ResolvedSource, after: int | None, mode: AccessMode) -> ReadBatch | None:
        nonlocal has_more
        if after is None:
            return None
        hinted_through = pushed.gap_through if pushed is not None else None
        remote = max(found.start_after or after, hinted_through or after)
        if remote <= after and not verify_quiet:
            return None
        batch = adapter.reconcile(rule, found.peer, target.generation, after, mode=mode)
        has_more = batch.has_more
        return replace(batch, observed_through=max(remote, batch.observed_through or after))

    reconcile_binding(
        db, settings, target.workspace_id, target.source_id, target.generation, adapter,
        receive=recover, retry_albums=schedule_albums,
    )
    return has_more or album_retry


class PassiveReader:
    def __init__(self, factory: sessionmaker[Session], settings: Settings) -> None:
        self.factory = factory
        self.settings = settings
        self.routes: dict[int, tuple[Target, ...]] = {}
        self.routes_available = True
        self.incoming: asyncio.Queue[tuple[tuple[Target, ...], tuple[object, ...]]] = asyncio.Queue(MAX_ENVELOPES)
        self.pending_deletions: dict[Target, dict[int, Update]] = {}
        self.wake = asyncio.Event()
        self.recover_all = True
        self.overflow = False
        self.stopping = False

    def recover(self) -> None:
        self.recover_all = True
        self.wake.set()

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()

    def accept(self, envelope: object) -> None:
        if self.stopping:
            return
        if isinstance(envelope, types.UpdatesTooLong):
            self.recover()
            return
        if isinstance(envelope, (types.Updates, types.UpdatesCombined)):
            updates = envelope.updates
        elif isinstance(envelope, types.UpdateShort):
            updates = (envelope.update,)
        else:
            return
        routed: dict[int, list[object]] = defaultdict(list)
        for update in updates:
            peer_id = update.channel_id if isinstance(update, types.UpdateChannel) else positioned_peer(update)
            if peer_id is not None and peer_id in self.routes:
                routed[peer_id].append(update)
        for peer_id, relevant in routed.items():
            scopes = self.routes[peer_id]
            if any(isinstance(raw, types.UpdateDeleteChannelMessages) for raw in relevant):
                self.queue_deletions(scopes, relevant)
            if not self.routes_available:
                continue
            if not self.incoming.full():
                self.incoming.put_nowait((scopes, tuple(relevant)))
            else:
                self.overflow = True
        if routed:
            self.wake.set()

    def queue_deletions(self, scopes: tuple[Target, ...], updates: list[object]) -> None:
        now = datetime.now(UTC)
        clean, _ = unambiguous_positions(
            positioned for raw in updates
            if (positioned := decode_raw(raw, scopes[0].peer, AccessMode.REFERENCE, now=now)) is not None
        )
        deletions = {item.message.message_id: item for update in clean
                     for item in update.updates if item.kind is EventKind.DELETE}
        if deletions:
            for target in scopes:
                self.pending_deletions.setdefault(target, {}).update(deletions)

    def save_deletions(self, target: Target, updates: tuple[Update, ...]) -> bool:
        try:
            with self.factory() as db:
                read_batch(
                    db, target.workspace_id, target.source_id, self.settings.revocations,
                    ReadBatch(target.peer, target.generation, updates, deletions_only=True),
                )
                db.commit()
        except SQLAlchemyError:
            config = self.settings.revocations
            if config is None:
                return False
            try:
                journal = config.open(target.workspace_id)
                journal.snapshot(minimum_epoch=config.minimum_epoch)
                for update in updates:
                    journal.record_publication(
                        target.peer.kind.value, target.peer.id, update.message.message_id, (),
                        now=update.occurred_at,
                    )
            except JournalUnavailable:
                logger.warning("Telegram background deletion pending (journal unavailable)")
                return False
        except (JournalUnavailable, CoverageChanged) as exc:
            logger.warning("Telegram background deletion pending (%s)", type(exc).__name__)
            return False
        return True

    async def flush_deletions(self) -> None:
        pending, self.pending_deletions = self.pending_deletions, {}
        for target, updates in pending.items():
            if not await asyncio.to_thread(self.save_deletions, target, tuple(updates.values())):
                self.pending_deletions[target] = updates | self.pending_deletions.get(target, {})

    def targets(self) -> set[Target] | None:
        try:
            with self.factory() as db:
                return admitted_targets(db, self.settings)
        except (JournalUnavailable, SQLAlchemyError) as exc:
            logger.warning("Telegram background roster unavailable (%s)", type(exc).__name__)
            return None

    def process(self, adapter: SourceDirectory, target: Target, updates: tuple[object, ...] | None) -> bool:
        try:
            with self.factory() as db:
                return read_target(
                    db, self.settings, adapter, target, PushBatch(updates) if updates is not None else None,
                    verify_quiet=updates is None,
                )
        except HTTPException as exc:
            return exc.status_code in (409, 503)
        except CoverageChanged:
            return False
        except (JournalUnavailable, SQLAlchemyError) as exc:
            logger.warning("Telegram background write unavailable (%s)", type(exc).__name__)
            return True

    async def run(self, adapter: SourceDirectory) -> None:
        try:
            await self.consume(adapter)
        finally:
            if self.pending_deletions:
                await self.flush_deletions()
            if self.pending_deletions:
                logger.error("Telegram stopped with deletion confirmations pending")

    async def consume(self, adapter: SourceDirectory) -> None:
        current: set[Target] = set()
        retry: set[Target] = set()
        refresh_at = 0.0
        coverage_at = 0.0
        retry_deletions_at = 0.0
        while not self.stopping:
            self.wake.clear()
            if self.pending_deletions and monotonic() >= retry_deletions_at:
                await self.flush_deletions()
                retry_deletions_at = monotonic() + REFRESH_SECONDS if self.pending_deletions else 0
            recover_overflow = self.overflow and self.incoming.empty()
            if monotonic() >= refresh_at or self.recover_all or recover_overflow:
                recover_all = self.recover_all or recover_overflow
                self.recover_all = False
                self.overflow = self.overflow and not recover_overflow
                selected = await asyncio.to_thread(self.targets)
                if selected is None:
                    self.routes_available = False
                else:
                    routes: dict[int, list[Target]] = defaultdict(list)
                    for target in selected:
                        routes[target.peer.id].append(target)
                    self.routes = {peer: tuple(targets) for peer, targets in routes.items()}
                    check_coverage = monotonic() >= coverage_at
                    if check_coverage:
                        coverage_at = monotonic() + COVERAGE_CHECK_SECONDS
                    recover = (
                        selected if recover_all or check_coverage or not self.routes_available
                        else (selected - current) | (selected & retry)
                    )
                    self.routes_available = True
                    current = selected
                    retry.clear()
                    for target in recover:
                        if self.stopping:
                            return
                        if await asyncio.to_thread(self.process, adapter, target, None):
                            retry.add(target)
                refresh_at = monotonic() + REFRESH_SECONDS
            if not self.incoming.empty():
                scopes, updates = self.incoming.get_nowait()
                if not self.routes_available:
                    continue
                for target in scopes:
                    if self.stopping:
                        return
                    if await asyncio.to_thread(self.process, adapter, target, updates):
                        retry.add(target)
                continue
            if not self.recover_all and not self.stopping:
                next_action = min(refresh_at, retry_deletions_at) if self.pending_deletions else refresh_at
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=max(0, next_action - monotonic()))
                except TimeoutError:
                    pass
