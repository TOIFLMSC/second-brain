"""Delete expired evidence in maintenance transactions under the source lock."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    Select,
    String,
    Table,
    and_,
    column,
    delete,
    func,
    literal,
    or_,
    select,
    text,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased, sessionmaker

from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.brief_models import TelegramVerifiedWindow
from second_brain.capture_models import (
    Capture,
    Document,
    Job,
    RetiredDelivery,
    RetiredJobStage,
    RetiredPosition,
    Revision,
    Source,
)
from second_brain.decision_models import (
    LinkedObservation,
    LinkedRecheck,
    ProposalContent,
    ProposalDocument,
)
from second_brain.jobs import LINKED_ANALYSIS, media_job
from second_brain.operational_sweep import (
    operation_bots,
    sweep_bot_actions,
    sweep_local_operations,
    sweep_operational_records,
)
from second_brain.retention_access import (
    operational_visible,
    proposal_uses_media,
    retention_observed,
    retention_visible,
)
from second_brain.retention_policy import RemovalKey, RemovalKind, RetentionUse, rss_content_removal
from second_brain.revocation_journal import Journal, JournalConfig, JournalSnapshot
from second_brain.revocation_models import RetentionMaintenancePass
from second_brain.revoke import checked_journal, record_retention_receipts, trusted_snapshot
from second_brain.rss_models import RssCheck
from second_brain.source_access import lock_source, try_lock_source
from second_brain.telegram.batch_analysis_models import BatchAnalysisInput, BatchAnalysisResult
from second_brain.telegram.bot_models import (
    PersonalBotAction,
    PersonalBotDelivery,
    PersonalBotDraft,
    PersonalBotReceiptCode,
)
from second_brain.telegram.models import (
    TelegramAlbumPart,
    TelegramCapturePdf,
    TelegramCapturePhoto,
    TelegramPdfSnapshot,
)


def expired_revisions(
    source: Source, snapshot: JournalSnapshot, use: RetentionUse, now: datetime,
) -> Select[tuple[UUID]]:
    visible = retention_visible(snapshot, retention_observed(snapshot, Revision), literal(source.kind), now=now, use=use)
    recorded = select(RetiredPosition.source_order).where(
        RetiredPosition.workspace_id == Revision.workspace_id, RetiredPosition.source_id == Revision.source_id,
        RetiredPosition.document_id == Revision.document_id, RetiredPosition.source_order == Revision.source_order,
    ).correlate(Revision).exists()
    return select(Revision.id).where(
        Revision.workspace_id == source.workspace_id, Revision.source_id == source.id,
        or_(~visible, recorded),
    )


def retire_proposals(
    db: Session, source: Source, derived: Select[tuple[UUID]], media: Select[tuple[UUID]],
) -> None:
    workspace_id = source.workspace_id
    unresolved_pdf = select(LinkedObservation.generation).join(
        ProposalDocument, ProposalDocument.requested_url == LinkedObservation.requested_url,
    ).where(
        LinkedObservation.workspace_id == ProposalContent.workspace_id,
        LinkedObservation.source_id == ProposalContent.source_id,
        LinkedObservation.revision_id == ProposalContent.revision_id,
        LinkedObservation.policy_ref == ProposalContent.policy_ref,
        LinkedObservation.media_type == "application/pdf", LinkedObservation.generation > ProposalDocument.observation,
        ProposalDocument.workspace_id == ProposalContent.workspace_id,
        ProposalDocument.idea_id == ProposalContent.idea_id, ProposalDocument.version == ProposalContent.version,
    ).correlate(ProposalContent).exists()
    expired = select(ProposalContent.idea_id, ProposalContent.version, ProposalContent.revision_id).where(
        ProposalContent.workspace_id == workspace_id, ProposalContent.source_id == source.id,
        or_(ProposalContent.revision_id.in_(derived), and_(
            ProposalContent.revision_id.in_(media), or_(proposal_uses_media(), unresolved_pdf),
        )),
    ).cte("expired_proposal_contents")
    keys = select(expired.c.idea_id, expired.c.version)
    db.execute(update(Revision).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source.id,
        Revision.id.in_(select(expired.c.revision_id)), Revision.history_pruned.is_(False),
    ).values(history_pruned=True)).close()
    anchors = select(PersonalBotDelivery.id).where(
        PersonalBotDelivery.workspace_id == workspace_id,
        tuple_(PersonalBotDelivery.idea_id, PersonalBotDelivery.version).in_(keys),
    )
    targets = select(PersonalBotDelivery.id).join_from(
        PersonalBotDelivery, expired, expired.c.idea_id == PersonalBotDelivery.idea_id,
    ).where(PersonalBotDelivery.workspace_id == workspace_id)
    # Reservation creates its actions while it owns the delivery row without a source lock.
    # Lock delivery rows first, then inspect children in a new READ COMMITTED statement.
    db.scalars(select(PersonalBotDelivery.id).where(
        PersonalBotDelivery.id.in_(targets),
    ).order_by(PersonalBotDelivery.id).with_for_update()).all()
    db.execute(update(PersonalBotDelivery).where(
        PersonalBotDelivery.id.in_(anchors), PersonalBotDelivery.state == "queued",
    ).values(state="unavailable")).close()
    db.execute(delete(PersonalBotAction).where(or_(
        PersonalBotAction.delivery_id.in_(anchors),
        select(PersonalBotDelivery.id).where(
            PersonalBotDelivery.id == PersonalBotAction.delivery_id,
            PersonalBotDelivery.workspace_id == workspace_id,
            tuple_(PersonalBotDelivery.idea_id, PersonalBotAction.version).in_(keys),
        ).exists(),
    ))).close()
    db.execute(delete(PersonalBotReceiptCode).where(
        tuple_(PersonalBotReceiptCode.idea_id, PersonalBotReceiptCode.version).in_(keys),
        PersonalBotReceiptCode.delivery_id.in_(select(PersonalBotDelivery.id).where(
            PersonalBotDelivery.workspace_id == workspace_id,
        )),
    )).close()
    db.execute(delete(PersonalBotDraft).where(PersonalBotDraft.delivery_id.in_(anchors))).close()
    db.execute(delete(ProposalContent).where(
        ProposalContent.workspace_id == workspace_id, tuple_(ProposalContent.idea_id, ProposalContent.version).in_(keys),
    )).close()


def retire_revisions(db: Session, source: Source, material: Select[tuple[UUID]]) -> int:
    workspace_id, source_id = source.workspace_id, source.id
    rows = select(
        Revision.workspace_id, Revision.source_id, Revision.document_id, Revision.source_order, func.min(Revision.observed_at),
    ).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.id.in_(material),
    ).group_by(Revision.workspace_id, Revision.source_id, Revision.document_id, Revision.source_order)
    db.execute(insert(RetiredPosition).from_select(
        ["workspace_id", "source_id", "document_id", "source_order", "first_observed_at"], rows,
    ).on_conflict_do_nothing()).close()
    receipts = select(
        Capture.workspace_id, Capture.source_id,
        func.encode(func.sha256(func.convert_to(Capture.delivery_key, "UTF8")), "hex"), Capture.document_id,
    ).where(Capture.workspace_id == workspace_id, Capture.source_id == source_id, Capture.revision_id.in_(material))
    db.execute(insert(RetiredDelivery).from_select(
        ["workspace_id", "source_id", "delivery_digest", "document_id"], receipts,
    ).on_conflict_do_nothing()).close()
    db.execute(update(Revision).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.observed_predecessor_id.in_(material),
    ).values(observed_predecessor_id=None)).close()
    db.execute(delete(Job).where(
        Job.workspace_id == workspace_id, Job.source_id == source_id, Job.revision_id.in_(material),
    )).close()
    db.execute(delete(Capture).where(
        Capture.workspace_id == workspace_id, Capture.source_id == source_id, Capture.revision_id.in_(material),
    )).close()
    result = db.connection().execute(delete(cast(Table, Revision.__table__)).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.id.in_(material),
    ))
    return result.rowcount


def album_parts_expired(
    source: Source, snapshot: JournalSnapshot, now: datetime, use: RetentionUse,
):
    part = TelegramAlbumPart
    earlier = aliased(part)
    observed = select(func.min(earlier.observed_at)).where(
        earlier.workspace_id == part.workspace_id, earlier.source_id == part.source_id,
        earlier.message_id == part.message_id, earlier.position == part.position,
    ).correlate(part).scalar_subquery()
    bounds = [
        (digest, position) for (source_id, kind, digest), position in snapshot.removal_bounds.items()
        if source_id == source.id and (kind == "album_part" or kind == "album_media" and use in ("media", "media_derived"))
    ]
    expired = ~retention_visible(snapshot, observed, literal("telegram"), now=now, use=use)
    if bounds:
        retired = values(column("digest", String(64)), column("position", BigInteger), name="retired_album_parts").data(bounds)
        expired = or_(expired, select(retired.c.position).where(
            retired.c.digest == func.encode(func.sha256(func.convert_to(func.cast(part.message_id, String), "UTF8")), "hex"),
            retired.c.position >= part.position,
        ).correlate(part).exists())
    return and_(
        part.workspace_id == source.workspace_id, part.source_id == source.id, part.intent == "publication",
        expired,
    )


def clear_album_parts(db: Session, source: Source, snapshot: JournalSnapshot, now: datetime) -> None:
    part = TelegramAlbumPart
    db.execute(update(part).where(
        part.body.is_not(None), album_parts_expired(source, snapshot, now, "material"),
    ).values(body=None, mode="reference")).close()
    db.execute(update(part).where(
        or_(part.photo_id.is_not(None), part.pdf_document_id.is_not(None)),
        album_parts_expired(source, snapshot, now, "media"),
    ).values(photo_id=None, photo_edited_at=None, pdf_document_id=None, pdf_edited_at=None, pdf_size=None)).close()


def journal_removals(db: Session, source: Source, snapshot: JournalSnapshot, now: datetime) -> dict[RemovalKey, datetime]:
    material = expired_revisions(source, snapshot, "material", now)
    removals: dict[RemovalKey, datetime] = {}
    editions = db.execute(select(
        Document.external_key, Revision.source_order, func.min(Revision.observed_at),
    ).join(Revision, and_(
        Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id,
        Document.id == Revision.document_id,
    )).where(
        Revision.workspace_id == source.workspace_id, Revision.source_id == source.id, Revision.id.in_(material),
    ).group_by(Document.external_key, Revision.source_order))
    for key, order, observed in editions:
        removals[RemovalKey.for_value(source.id, "edition", key, order)] = observed
    partial_editions = db.execute(select(
        Document.external_key, Revision.source_order, func.min(retention_observed(snapshot, Revision)),
    ).join(Revision, and_(
        Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id,
        Document.id == Revision.document_id,
    )).where(
        Revision.workspace_id == source.workspace_id, Revision.source_id == source.id, Revision.id.not_in(material),
        Revision.id.in_(expired_revisions(source, snapshot, "media_derived", now)),
    ).group_by(Document.external_key, Revision.source_order))
    for key, order, observed in partial_editions:
        removals[RemovalKey.for_value(source.id, "observation", key, order)] = observed
    for key, observed in db.execute(select(Capture.delivery_key, Capture.observed_at).where(
        Capture.workspace_id == source.workspace_id, Capture.source_id == source.id, Capture.revision_id.in_(material),
    )):
        removals[RemovalKey.for_value(source.id, "delivery", key)] = observed
    if source.kind == "rss":
        for key, fingerprint, observed in db.execute(select(
            Document.external_key, Revision.digest, Revision.observed_at,
        ).join(Revision, and_(
            Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id,
            Document.id == Revision.document_id,
        )).where(Revision.workspace_id == source.workspace_id, Revision.source_id == source.id, Revision.id.in_(material))):
            marker = rss_content_removal(source.id, key, fingerprint)
            removals[marker] = min(removals.get(marker, observed), observed)
    if source.kind == "telegram":
        part = TelegramAlbumPart
        part_lifetimes: tuple[tuple[RetentionUse, RemovalKind], ...] = (
            ("material", "album_part"), ("media", "album_media"), ("media_derived", "album_observation"),
        )
        for use, kind in part_lifetimes:
            rows = select(part.message_id, part.position, func.min(part.observed_at)).where(
                album_parts_expired(source, snapshot, now, use),
            ).group_by(part.message_id, part.position)
            if kind == "album_observation":
                rows = rows.where(~album_parts_expired(source, snapshot, now, "material"))
            for message, position, observed in db.execute(rows):
                removals[RemovalKey.for_value(source.id, kind, str(message), position)] = observed
    return {key: observed for key, observed in removals.items() if key not in snapshot.removed}


def restore_positions(db: Session, source: Source, snapshot: JournalSnapshot) -> None:
    pending = [
        (entry.key.digest, entry.key.position, entry.observed_at)
        for entry in snapshot.removals if entry.key.source_id == source.id and entry.key.kind == "edition"
    ]
    for start in range(0, len(pending), 500):
        removal = values(
            column("digest", String(64)), column("source_order", BigInteger), column("observed_at", DateTime(timezone=True)),
            name="removed_editions",
        ).data(pending[start:start + 500])
        target = select(
            Document.workspace_id, Document.source_id, Document.id, removal.c.source_order, removal.c.observed_at,
        ).join_from(Document, removal, removal.c.digest == func.encode(
            func.sha256(func.convert_to(Document.external_key, "UTF8")), "hex",
        )).where(Document.workspace_id == source.workspace_id, Document.source_id == source.id)
        db.execute(insert(RetiredPosition).from_select(
            ["workspace_id", "source_id", "document_id", "source_order", "first_observed_at"], target,
        ).on_conflict_do_nothing()).close()
    bounds: dict[str, int] = {}
    for (source_id, kind, digest), position in snapshot.removal_bounds.items():
        if source_id == source.id and kind in ("edition", "observation"):
            bounds[digest] = max(bounds.get(digest, 0), position)
    history = list(bounds.items())
    for start in range(0, len(history), 500):
        bound = values(column("digest", String(64)), column("source_order", BigInteger), name="known_editions").data(
            history[start:start + 500],
        )
        db.execute(update(Document).where(
            Document.workspace_id == source.workspace_id, Document.source_id == source.id,
            bound.c.digest == func.encode(func.sha256(func.convert_to(Document.external_key, "UTF8")), "hex"),
            or_(Document.retention_watermark.is_(None), Document.retention_watermark < bound.c.source_order),
        ).values(retention_watermark=bound.c.source_order)).close()


def sweep_source(db: Session, source: Source, snapshot: JournalSnapshot, *, now: datetime) -> int:
    """The caller holds the lock for this source and a verified policy snapshot."""
    if not snapshot.retention:
        return 0
    material = expired_revisions(source, snapshot, "material", now)
    media = expired_revisions(source, snapshot, "media", now)
    derived = expired_revisions(source, snapshot, "derived", now)
    media_derived = expired_revisions(source, snapshot, "media_derived", now)
    workspace_id, source_id = source.workspace_id, source.id
    db.execute(delete(TelegramVerifiedWindow).where(
        TelegramVerifiedWindow.workspace_id == workspace_id, TelegramVerifiedWindow.source_id == source_id,
        ~operational_visible(snapshot, TelegramVerifiedWindow.covered_from, now=now),
    )).close()
    db.execute(delete(RssCheck).where(
        RssCheck.workspace_id == workspace_id, RssCheck.source_id == source_id,
        ~operational_visible(snapshot, func.coalesce(RssCheck.covered_from, RssCheck.checked_at), now=now),
    )).close()
    retire_proposals(db, source, derived, media)
    retired_jobs = (
        Job.workspace_id == workspace_id, Job.source_id == source_id,
        or_(~operational_visible(snapshot, Job.created_at, now=now),
            and_(Job.revision_id.in_(media_derived), media_job()),
            and_(Job.revision_id.in_(derived), Job.stage == LINKED_ANALYSIS)),
    )
    stages = insert(RetiredJobStage).from_select(
        ["workspace_id", "source_id", "revision_id", "stage", "generation"],
        select(Job.workspace_id, Job.source_id, Job.revision_id, Job.stage, Job.generation).where(
            *retired_jobs, Job.revision_id.not_in(material),
        ),
    )
    db.execute(stages.on_conflict_do_update(
        index_elements=["workspace_id", "source_id", "revision_id", "stage"],
        set_={"generation": func.greatest(RetiredJobStage.generation, stages.excluded.generation)},
    )).close()
    db.execute(delete(Job).where(*retired_jobs)).close()
    db.execute(delete(LinkedRecheck).where(
        LinkedRecheck.workspace_id == workspace_id, LinkedRecheck.source_id == source_id,
        or_(LinkedRecheck.revision_id.in_(derived), and_(
            LinkedRecheck.revision_id.in_(media), ~select(ProposalDocument.ordinal).join(
                ProposalContent, and_(
                    ProposalContent.workspace_id == ProposalDocument.workspace_id,
                    ProposalContent.idea_id == ProposalDocument.idea_id, ProposalContent.version == ProposalDocument.version,
                ),
            ).where(
                ProposalContent.workspace_id == LinkedRecheck.workspace_id,
                ProposalContent.source_id == LinkedRecheck.source_id, ProposalContent.revision_id == LinkedRecheck.revision_id,
                ProposalDocument.requested_url == LinkedRecheck.requested_url,
            ).exists(),
        )),
    )).close()
    expired_links = or_(LinkedObservation.revision_id.in_(derived), and_(
        LinkedObservation.revision_id.in_(media), LinkedObservation.media_type == "application/pdf",
    ))
    db.execute(update(Revision).where(
        Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.history_pruned.is_(False),
        Revision.id.in_(select(LinkedObservation.revision_id).where(
            LinkedObservation.workspace_id == workspace_id, LinkedObservation.source_id == source_id, expired_links,
        )),
    ).values(history_pruned=True)).close()
    db.execute(delete(LinkedObservation).where(
        LinkedObservation.workspace_id == workspace_id, LinkedObservation.source_id == source_id,
        expired_links,
    )).close()
    for snapshot_model in (OCRSnapshot, TelegramPdfSnapshot):
        db.execute(update(Revision).where(
            Revision.workspace_id == workspace_id, Revision.source_id == source_id, Revision.history_pruned.is_(False),
            Revision.id.in_(select(snapshot_model.revision_id).where(
                snapshot_model.workspace_id == workspace_id, snapshot_model.source_id == source_id,
                snapshot_model.revision_id.in_(media_derived),
            )),
        ).values(history_pruned=True)).close()
        db.execute(delete(snapshot_model).where(
            snapshot_model.workspace_id == workspace_id, snapshot_model.source_id == source_id,
            snapshot_model.revision_id.in_(media_derived),
        )).close()
    for reference in (TelegramCapturePhoto, TelegramCapturePdf):
        db.execute(delete(reference).where(
            reference.workspace_id == workspace_id, reference.source_id == source_id, reference.revision_id.in_(media),
        )).close()
    if source.kind == "telegram":
        dependency = BatchAnalysisInput
        has_expired_input = select(dependency.result_id).join(Capture, and_(
            Capture.workspace_id == dependency.workspace_id, Capture.source_id == dependency.source_id,
            Capture.id == dependency.capture_id,
        )).where(
            dependency.workspace_id == workspace_id, dependency.source_id == source_id,
            Capture.revision_id.in_(derived),
        ).correlate(None)
        db.execute(delete(BatchAnalysisResult).where(
            BatchAnalysisResult.workspace_id == workspace_id, BatchAnalysisResult.source_id == source_id,
            or_(BatchAnalysisResult.retained_until <= now, BatchAnalysisResult.id.in_(has_expired_input)),
        )).close()
        clear_album_parts(db, source, snapshot, now)
    return retire_revisions(db, source, material)


def sweep_local(factory: sessionmaker[Session], config: JournalConfig, workspace_id: UUID) -> tuple[int, int]:
    started_at = datetime.now(UTC)
    with factory.begin() as db:
        _, snapshot = checked_journal(db, config, workspace_id)
        if not snapshot.retention:
            return 0, 0
        sources = db.scalars(select(Source.id).where(Source.workspace_id == workspace_id).order_by(Source.id)).all()
    retired, skipped = 0, 0
    for source_id in sources:
        try:
            count = sweep_local_source(factory, config, workspace_id, source_id)
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) not in {"55P03", "57014", "40P01", "40001"}:
                raise
            count = None
        if count is None:
            skipped += 1
        else:
            retired += count
    try:
        sweep_local_operations(factory, config, workspace_id, datetime.now(UTC))
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) not in {"55P03", "57014", "40P01", "40001"}:
            raise
        skipped += 1
    if not skipped:
        with factory.begin() as db:
            journal, current = checked_journal(db, config, workspace_id)
            current_sources = db.scalars(
                select(Source.id).where(Source.workspace_id == workspace_id).order_by(Source.id),
            ).all()
            if current.retention != snapshot.retention or current_sources != sources:
                return retired, 1
            completed_at = datetime.now(UTC)
            receipt = insert(RetentionMaintenancePass).values(
                workspace_id=workspace_id, policy_version=current.retention[-1].version,
                started_at=started_at, completed_at=completed_at,
            )
            with journal.guard_epoch(current.epoch):
                db.execute(receipt.on_conflict_do_update(
                    index_elements=["workspace_id"],
                    set_={
                        "policy_version": receipt.excluded.policy_version, "started_at": receipt.excluded.started_at,
                        "completed_at": receipt.excluded.completed_at,
                    },
                    where=RetentionMaintenancePass.started_at < receipt.excluded.started_at,
                )).close()
    return retired, skipped


def sweep_local_source(
    factory: sessionmaker[Session], config: JournalConfig, workspace_id: UUID, source_id: UUID,
) -> int | None:
    with factory.begin() as db:
        sole_sweep = db.scalar(text(
            "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))",
        ), {"key": f"second-brain:retention-sweep:{workspace_id}"})
        if not sole_sweep or not try_lock_source(db, workspace_id, source_id):
            return None
        db.connection().exec_driver_sql("SET LOCAL lock_timeout = '2s'").close()
        db.connection().exec_driver_sql("SET LOCAL statement_timeout = '30s'").close()
        journal, snapshot = checked_journal(db, config, workspace_id)
        source = db.get(Source, (workspace_id, source_id))
        if source is None:
            return 0
        now = datetime.now(UTC)
        journal.record_removals(journal_removals(db, source, snapshot, now), minimum_epoch=snapshot.epoch)
        updated = trusted_snapshot(db, journal, minimum_epoch=snapshot.epoch)
        record_retention_receipts(db, journal, updated)
        if updated.retention != snapshot.retention:
            return None
        restore_positions(db, source, updated)
        return sweep_source(db, source, updated, now=now)


def sweep_recovered(db: Session, journal: Journal, snapshot: JournalSnapshot) -> None:
    if not snapshot.retention:
        return
    sources = db.scalars(select(Source).where(Source.workspace_id == journal.workspace_id).order_by(Source.id)).all()
    now = datetime.now(UTC)
    for source in sources:
        lock_source(db, source.workspace_id, source.id)
        restore_positions(db, source, snapshot)
        sweep_source(db, source, snapshot, now=now)
    # Recovery runs on an isolated database, with no competing bot or reader.
    sweep_operational_records(db, journal.workspace_id, snapshot, now)
    for bot_id in operation_bots(db, journal.workspace_id):
        sweep_bot_actions(db, journal.workspace_id, bot_id, snapshot, now)
