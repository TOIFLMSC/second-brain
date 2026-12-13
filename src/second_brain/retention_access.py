"""SQL predicates for current evidence visibility under the accepted retention policy."""

from datetime import datetime, timedelta
from itertools import pairwise

from sqlalchemy import ColumnElement, and_, false, func, or_, select, true
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased

from second_brain.capture_models import Revision, Source
from second_brain.decision_models import ProposalContent, ProposalDocument, ProposalFragment
from second_brain.policy import CaptureScope, EvidenceRef
from second_brain.retention_policy import MaterialKind, RetentionUse
from second_brain.revocation_journal import JournalSnapshot


def retention_observed(
    snapshot: JournalSnapshot, revision: type[Revision],
) -> ColumnElement[datetime] | InstrumentedAttribute[datetime]:
    if not snapshot.retention:
        return revision.observed_at
    first = aliased(Revision)
    return select(func.min(first.observed_at)).where(
        first.workspace_id == revision.workspace_id, first.source_id == revision.source_id,
        first.document_id == revision.document_id, first.source_order == revision.source_order,
    ).correlate(revision).scalar_subquery()


def retention_visible(
    snapshot: JournalSnapshot,
    observed_at: ColumnElement[datetime] | InstrumentedAttribute[datetime],
    source_kind: ColumnElement[str] | InstrumentedAttribute[str],
    *,
    now: datetime,
    use: RetentionUse,
) -> ColumnElement[bool]:
    if not snapshot.retention:
        return true()
    periods = [*pairwise(snapshot.retention), (snapshot.retention[-1], None)]
    denied = []
    kinds: tuple[MaterialKind, ...] = ("telegram", "manual")
    for kind in kinds:
        windows: list[ColumnElement[bool]] = []
        for approval, next_approval in periods:
            cutoff = now - timedelta(seconds=approval.rules.duration(kind, use))
            window = (
                observed_at < next_approval.approved_at if next_approval is not None and next_approval.approved_at <= cutoff
                else observed_at <= cutoff
            )
            windows.append(window)
        source = source_kind == "telegram" if kind == "telegram" else source_kind != "telegram"
        denied.append(and_(source, or_(false(), *windows)))
    return ~or_(false(), *denied)


def evidence_retained(
    db: Session, snapshot: JournalSnapshot, ref: EvidenceRef, use: RetentionUse, *, now: datetime,
) -> bool:
    if not snapshot.retention:
        return True
    scope = ref.scope
    return db.scalar(
        select(Revision.id).join(Source, (Source.workspace_id == Revision.workspace_id) & (Source.id == Revision.source_id))
        .where(
            Revision.workspace_id == scope.workspace_id, Revision.source_id == scope.source_id,
            Revision.policy_ref == scope.policy_ref, Revision.id == ref.revision_id,
            retention_visible(snapshot, retention_observed(snapshot, Revision), Source.kind, now=now, use=use),
        )
    ) is not None


def proposal_uses_media() -> ColumnElement[bool]:
    ocr = select(ProposalFragment.ordinal).where(
        ProposalFragment.workspace_id == ProposalContent.workspace_id, ProposalFragment.idea_id == ProposalContent.idea_id,
        ProposalFragment.version == ProposalContent.version, ProposalFragment.ocr_image_digest.is_not(None),
    ).correlate_except(ProposalFragment).exists()
    pdf = select(ProposalDocument.ordinal).where(
        ProposalDocument.workspace_id == ProposalContent.workspace_id, ProposalDocument.idea_id == ProposalContent.idea_id,
        ProposalDocument.version == ProposalContent.version, ProposalDocument.media_type == "application/pdf",
    ).correlate_except(ProposalDocument).exists()
    return or_(
        ProposalContent.media_input.is_(True),
        and_(ProposalContent.media_input.is_(None), ProposalContent.analysis_provider.is_not(None)),
        ocr, pdf,
    )


def proposal_retained(db: Session, snapshot: JournalSnapshot, content: ProposalContent, *, now: datetime) -> bool:
    ref = EvidenceRef(
        CaptureScope(content.workspace_id, content.source_id, content.policy_ref), content.revision_id,
    )
    if not evidence_retained(db, snapshot, ref, "derived", now=now):
        return False
    if evidence_retained(db, snapshot, ref, "media", now=now):
        return True
    return not db.scalar(select(proposal_uses_media()).select_from(ProposalContent).where(
        ProposalContent.workspace_id == content.workspace_id, ProposalContent.idea_id == content.idea_id,
        ProposalContent.version == content.version,
    ))
