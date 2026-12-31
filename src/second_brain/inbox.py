from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    ValidationError,
)
from sqlalchemy import and_, case, func, literal, or_, select, text, tuple_, union_all, update
from sqlalchemy.orm import Session, aliased

from second_brain.analysis.ocr import OCRLine
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.ocr_store import snapshots
from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.capture_models import (
    Capture,
    Grant,
    Job,
    ManualCaptureBinding,
    PilotSourceGrant,
    Revision,
    Source,
)
from second_brain.captures import Envelope, Receipt, capture
from second_brain.db import Db, Project
from second_brain.decision_models import Decision, Idea, Proposal, ProposalContent
from second_brain.ideas import readable_content, settings_for
from second_brain.jobs import PREPARATION_STAGES
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.projects import Name
from second_brain.proposal_store import (
    current_grounded_proposal,
    material_change_after,
    obsolete_linked_documents,
    ocr_superseded,
)
from second_brain.retention_access import (
    evidence_retained,
    operational_visible,
    positions_after,
    proposal_uses_media,
    retention_observed,
    retention_visible,
)
from second_brain.revocation_journal import JournalConfig, JournalSnapshot
from second_brain.revoke import checked_journal, is_revoked
from second_brain.source_access import load_grant, lock_source, manual_analysis_grants
from second_brain.telegram.models import TelegramBinding

router = APIRouter(prefix="/inbox")
Kind = Literal["idea", "capture"]
Status = Literal[
    "pending", "processing", "prepared", "failed", "reference_only",
    "unchanged", "needs_decision", "decided", "archived", "insufficient",
]


class ManualCapture(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    title: Name
    origin: HttpUrl
    note: SecretStr = Field(max_length=50_000)
    project_id: UUID | None = None


class InboxItem(BaseModel):
    id: UUID
    kind: Kind
    project_id: UUID | None
    revision_id: UUID
    proposal_version: int | None = None
    status: Status
    title: str | None
    origin: str | None = None
    occurred_at: datetime
    observed_at: datetime


class PhotoOCRLine(BaseModel):
    text: str
    needs_review: bool


class CaptureDetail(InboxItem):
    note: str | None
    photo_ocr: list[PhotoOCRLine] | None = None
    photo_project_name: str | None = None


class Cursor(BaseModel):
    observed_at: AwareDatetime
    id: UUID
    kind: Kind


class InboxPage(BaseModel):
    items: list[InboxItem]
    next_cursor: str | None = None


def decode_cursor(value: str) -> Cursor:
    try:
        return Cursor.model_validate_json(urlsafe_b64decode(value))
    except (ValueError, ValidationError) as error:
        raise HTTPException(422, "Invalid inbox cursor") from error


def active_grants(workspace_id: UUID, snapshot: JournalSnapshot):
    """Find candidates efficiently. The current policy is checked again after locking."""
    now = datetime.now(UTC)
    pilot = and_(Grant.mode == "deny", Source.kind == "telegram", PilotSourceGrant.expires_at > now)
    return (
        select(Grant.source_id, Grant.id, case((pilot, "analyze"), else_=Grant.mode).label("mode"), Source.kind)
        .select_from(Grant)
        .join(Source, (Source.workspace_id == Grant.workspace_id) & (Source.id == Grant.source_id))
        .outerjoin(TelegramBinding, and_(
            TelegramBinding.workspace_id == Source.workspace_id,
            TelegramBinding.source_id == Source.id,
        ))
        .outerjoin(PilotSourceGrant, and_(
            PilotSourceGrant.workspace_id == Grant.workspace_id, PilotSourceGrant.source_id == Grant.source_id,
            PilotSourceGrant.policy_ref == Grant.id,
        ))
        .where(
            Grant.workspace_id == workspace_id,
            or_(Grant.mode.in_(("reference", "analyze")), pilot),
            Grant.revoked_at.is_(None),
            Grant.starts_at <= now,
            Grant.expires_at > now,
            Source.enabled,
            Source.is_public,
            or_(Source.kind != "telegram", and_(
                TelegramBinding.source_id.is_not(None), TelegramBinding.blocked_reason.is_(None)
            )),
            Grant.source_id.not_in({entry.source_id for entry in snapshot.entries} | snapshot.scope_denials),
        )
    )


def manual_scope(
    db: Session, config: JournalConfig | None, workspace_id: UUID, previous: ManualCaptureBinding | None
) -> CaptureScope:
    _, snapshot = checked_journal(db, config, workspace_id)
    if previous is not None:
        return CaptureScope(workspace_id, previous.source_id, previous.policy_ref)
    options = db.scalars(manual_analysis_grants(workspace_id, snapshot, datetime.now(UTC)).limit(2)).all()
    if len(options) != 1:
        raise HTTPException(409, {"code": "manual_source_unavailable"})
    return CaptureScope(workspace_id, options[0].source_id, options[0].id)


def lock_manual_request(db: Session, workspace_id: UUID, request_id: UUID) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"second-brain:manual-capture:{workspace_id}:{request_id}"},
    ).close()


def save_manual_capture(
    db: Session, config: JournalConfig | None, workspace_id: UUID, body: ManualCapture, scope: CaptureScope,
    *, local_only: bool = False,
) -> tuple[Receipt, bool]:
    """Write under the caller's manual request lock and transaction."""
    previous = db.scalar(
        select(Capture).where(
            Capture.workspace_id == workspace_id, Capture.manual_request_id == body.request_id
        )
    )
    binding = db.get(ManualCaptureBinding, (workspace_id, body.request_id))
    if binding is not None and (binding.source_id, binding.policy_ref) != (scope.source_id, scope.policy_ref):
        raise HTTPException(409, "Manual capture binding changed")
    key = f"manual:{body.request_id}"
    envelope = Envelope(
        source_id=scope.source_id,
        policy_ref=scope.policy_ref,
        external_key=key,
        delivery_key=key,
        source_order=1,
        occurred_at=previous.occurred_at if previous is not None else datetime.now(UTC),
        origin=body.origin,
        owner_selected=True,
        operation="analyze",
        title=body.title,
        note=body.note,
        project_id=body.project_id,
    )
    receipt, duplicate = capture(
        db, workspace_id, envelope, config, manual_request_id=body.request_id, local_only=local_only,
    )
    if receipt.status == "denied":
        raise HTTPException(403, "Manual capture is unavailable")
    if binding is None:
        db.add(ManualCaptureBinding(
            workspace_id=workspace_id, request_id=body.request_id,
            source_id=scope.source_id, policy_ref=scope.policy_ref,
        ))
    return receipt, duplicate


@router.post("/captures", status_code=201)
def post_manual_capture(
    body: ManualCapture, db: Db, identity: MutationIdentity, request: Request, response: Response
) -> Receipt:
    workspace_id = identity.workspace_id
    config = settings_for(request).revocations
    lock_manual_request(db, workspace_id, body.request_id)
    binding = db.get(ManualCaptureBinding, (workspace_id, body.request_id))
    scope = manual_scope(db, config, workspace_id, binding)
    receipt, duplicate = save_manual_capture(db, config, workspace_id, body, scope)
    db.commit()
    if duplicate:
        response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return receipt


def capture_view(
    db: Session, snapshot: JournalSnapshot, row: Capture, *, include_note: bool = False
) -> tuple[CaptureDetail, UUID | None] | None:
    if is_revoked(snapshot, row.source_id) or (row.source_id, row.document_id) in snapshot.document_denials:
        return None
    scope = CaptureScope(row.workspace_id, row.source_id, row.policy_ref)
    grant = load_grant(db, scope)
    now = datetime.now(UTC)
    ref = EvidenceRef(scope, row.revision_id)
    if admit(scope, AccessMode.REFERENCE, grant, now=now).denied or not evidence_retained(
        db, snapshot, ref, "material", now=now,
    ):
        return None
    evidence = db.execute(
        select(Revision.mode, Revision.origin, Revision.digest, Revision.local_only).where(
            Revision.workspace_id == row.workspace_id,
            Revision.source_id == row.source_id,
            Revision.id == row.revision_id,
        )
    ).one_or_none()
    if evidence is None:
        return None
    if remote := db.info.get("remote_owner"):
        remote.observe(db, snapshot, ref)
    analyze = (
        evidence.mode == AccessMode.ANALYZE
        and not admit(scope, AccessMode.ANALYZE, grant, now=now).denied
    )
    status: Status = "reference_only"
    note = None
    photo_ocr = None
    photo_project_name = None
    job_id = None
    if analyze:
        newer = aliased(Revision)
        intervening_change = select(newer.id).where(
            newer.workspace_id == row.workspace_id,
            newer.source_id == row.source_id,
            newer.document_id == row.document_id,
            newer.source_order > Revision.source_order,
            newer.source_order <= row.source_order,
            or_(newer.digest != evidence.digest, newer.policy_ref != row.policy_ref),
        ).correlate(Revision).exists()
        job = db.execute(
            select(Job.id, Job.state).join(Revision, and_(
                Revision.workspace_id == Job.workspace_id,
                Revision.source_id == Job.source_id,
                Revision.id == Job.revision_id,
            )).where(
                Job.workspace_id == row.workspace_id,
                Job.source_id == row.source_id,
                Job.policy_ref == row.policy_ref,
                Job.stage.in_(PREPARATION_STAGES),
                operational_visible(snapshot, Job.created_at, now=now),
                Revision.document_id == row.document_id,
                Revision.source_order <= row.source_order,
                Revision.digest == evidence.digest,
                ~intervening_change,
            ).order_by(Revision.source_order.desc()).limit(1)
        ).one_or_none()
        statuses: dict[str, Status] = {
            "ready": "pending", "running": "processing", "failed": "failed", "done": "prepared",
        }
        status = statuses[job.state] if job is not None else "unchanged"
        job_id = job.id if job is not None else None
        if include_note:
            note = db.scalar(
                select(Revision.body).where(
                    Revision.workspace_id == row.workspace_id,
                    Revision.source_id == row.source_id,
                    Revision.id == row.revision_id,
                )
            )
            if evidence.local_only and evidence_retained(db, snapshot, ref, "media_derived", now=now):
                original = db.scalar(snapshots(ref).where(OCRSnapshot.version == 1))
                if original is not None:
                    lines = [OCRLine.model_validate(line) for line in original.lines]
                    photo_ocr = [PhotoOCRLine(text=line.text, needs_review=line.state == "needs_review") for line in lines]
                    project = db.get(Project, (row.workspace_id, row.project_id)) if row.project_id is not None else None
                    photo_project_name = project.name if project is not None else None
    pilot = db.get(PilotSourceGrant, (row.workspace_id, row.source_id)) if evidence.local_only else None
    origin = evidence.origin if not evidence.local_only or pilot is not None and pilot.policy_ref == row.policy_ref else None
    source = db.get(Source, (row.workspace_id, row.source_id)) if not analyze else None
    return CaptureDetail(
        id=row.id,
        kind="capture",
        project_id=row.project_id,
        revision_id=row.revision_id,
        status=status,
        title=row.title if analyze or source is not None and source.kind == "rss" else None,
        origin=origin,
        note=note,
        photo_ocr=photo_ocr,
        photo_project_name=photo_project_name,
        occurred_at=row.occurred_at.astimezone(UTC),
        observed_at=row.observed_at.astimezone(UTC),
    ), job_id


def locate_capture(
    db: Session, config: JournalConfig | None, workspace_id: UUID, capture_id: UUID
) -> tuple[Capture, CaptureDetail, UUID | None]:
    source_id = db.scalar(
        select(Capture.source_id).where(
            Capture.workspace_id == workspace_id, Capture.id == capture_id
        )
    )
    if source_id is None:
        checked_journal(db, config, workspace_id)
        raise HTTPException(404, "Capture unavailable")
    lock_source(db, workspace_id, source_id)
    _, snapshot = checked_journal(db, config, workspace_id)
    row = db.get(Capture, (workspace_id, source_id, capture_id))
    view = capture_view(db, snapshot, row, include_note=True) if row is not None else None
    if row is None or view is None:
        raise HTTPException(404, "Capture unavailable")
    return row, view[0], view[1]


@router.get("/captures/{capture_id}")
def get_capture(
    capture_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response
) -> CaptureDetail:
    _, view, _ = locate_capture(
        db, settings_for(request).revocations, identity.workspace_id, capture_id
    )
    response.headers["Cache-Control"] = "no-store"
    return view


@router.post("/captures/{capture_id}/retry")
def retry_capture(
    capture_id: UUID, db: Db, identity: MutationIdentity, request: Request, response: Response
) -> CaptureDetail:
    row, view, job_id = locate_capture(
        db, settings_for(request).revocations, identity.workspace_id, capture_id
    )
    if view.status not in {"failed", "pending", "processing"}:
        raise HTTPException(409, {"code": "capture_not_retryable"})
    if view.status == "failed":
        updated = db.scalar(
            update(Job).where(
                Job.workspace_id == row.workspace_id,
                Job.source_id == row.source_id,
                Job.id == job_id,
                Job.policy_ref == row.policy_ref,
                Job.stage.in_(PREPARATION_STAGES),
                Job.state == "failed",
            ).values(
                state="ready", attempts=0, lease_until=None, lease_key=None, last_error=None,
                available_at=datetime.now(UTC),
            ).returning(Job.id)
        )
        if updated is None:
            raise HTTPException(409, {"code": "capture_not_retryable"})
        view.status = "pending"
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return view


def idea_entry(
    db: Session, config: JournalConfig | None, idea: Idea, proposal: Proposal
) -> InboxItem | None:
    content = readable_content(db, config, idea, proposal.version)
    if content is None:
        return None
    project = db.get(Project, (idea.workspace_id, idea.project_id))
    if project is None:
        return None
    receipt = db.get(Decision, (idea.workspace_id, idea.id, proposal.version))
    if not current_grounded_proposal(db, idea, content):
        return None
    status: Status = "needs_decision"
    if receipt is not None:
        status = "decided"
    elif project.archived_at is not None:
        status = "archived"
    elif content.missing_evidence is not None:
        status = "insufficient"
    evidence = db.execute(select(Revision.occurred_at, Revision.observed_at).where(
        Revision.workspace_id == idea.workspace_id,
        Revision.source_id == idea.source_id,
        Revision.id == content.revision_id,
    )).one()
    return InboxItem(
        id=idea.id,
        kind="idea",
        project_id=idea.project_id,
        revision_id=content.revision_id,
        proposal_version=proposal.version,
        status=status,
        title=content.title,
        occurred_at=evidence.occurred_at.astimezone(UTC),
        observed_at=evidence.observed_at.astimezone(UTC),
    )


def inbox_candidates(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot,
    project_id: UUID | None, cursor: Cursor | None, limit: int,
):
    now = datetime.now(UTC)
    grants = active_grants(workspace_id, snapshot).cte("active_inbox_grants")
    versions = (
        select(Proposal.idea_id, func.max(Proposal.version).label("version"))
        .where(Proposal.workspace_id == workspace_id)
        .group_by(Proposal.idea_id)
    ).subquery()
    proposal_evidence = aliased(Revision)
    capture_evidence = aliased(Revision)
    later_evidence = aliased(Revision)
    pilot_proposal = select(PilotSourceGrant.source_id).where(
        PilotSourceGrant.workspace_id == proposal_evidence.workspace_id,
        PilotSourceGrant.source_id == proposal_evidence.source_id,
    ).correlate(proposal_evidence).exists()
    ideas_query = (
        select(
            Idea.id.label("id"), Idea.source_id, Idea.project_id, Idea.document_id, Proposal.version,
            Proposal.published_at.label("observed_at"), ProposalContent.revision_id,
            proposal_evidence.source_order,
            ProposalContent.policy_ref, proposal_evidence.digest,
        )
        .select_from(Idea)
        .join(versions, versions.c.idea_id == Idea.id)
        .join(Proposal, and_(
            Proposal.workspace_id == Idea.workspace_id,
            Proposal.idea_id == Idea.id,
            Proposal.version == versions.c.version,
        ))
        .join(ProposalContent, and_(
            ProposalContent.workspace_id == Idea.workspace_id,
            ProposalContent.idea_id == Idea.id,
            ProposalContent.version == Proposal.version,
            ProposalContent.source_id == Idea.source_id,
        ))
        .join(grants, and_(
            grants.c.source_id == Idea.source_id,
            grants.c.id == ProposalContent.policy_ref,
            grants.c.mode == "analyze",
        ))
        .join(proposal_evidence, and_(
            proposal_evidence.workspace_id == Idea.workspace_id,
            proposal_evidence.source_id == Idea.source_id,
            proposal_evidence.id == ProposalContent.revision_id,
        ))
        .join(Project, and_(Project.workspace_id == Idea.workspace_id, Project.id == Idea.project_id))
        .where(Idea.workspace_id == workspace_id,
               tuple_(proposal_evidence.source_id, proposal_evidence.document_id).not_in(snapshot.document_denials),
               or_(ProposalContent.analysis_provider.is_(None), and_(
                   Project.confirmed_revision == Idea.project_revision,
                   ~material_change_after(proposal_evidence, exact=pilot_proposal),
                   ~ocr_superseded(ProposalContent),
                   ~obsolete_linked_documents(ProposalContent),
               )))
    )
    if snapshot.retention:
        observed = retention_observed(snapshot, proposal_evidence)
        ideas_query = ideas_query.where(
            retention_visible(snapshot, observed, grants.c.kind, now=now, use="derived"),
            or_(~proposal_uses_media(), retention_visible(snapshot, observed, grants.c.kind, now=now, use="media")),
        )
    visible_ideas = ideas_query.cte("visible_inbox_ideas")
    latest = (
        select(
            Capture.id, Capture.source_id, Capture.project_id, Capture.policy_ref,
            Capture.revision_id, Capture.observed_at, Capture.document_id, Capture.status,
            Capture.source_order,
            Capture.title.is_not(None).label("has_title"), capture_evidence.digest,
            retention_observed(snapshot, capture_evidence).label("retention_start"),
            func.row_number().over(
                partition_by=(Capture.source_id, Capture.document_id, Capture.project_id),
                order_by=(Capture.source_order.desc(), Capture.observed_at.desc(), Capture.id.desc()),
            ).label("position"),
        )
        .join(capture_evidence, and_(
            capture_evidence.workspace_id == Capture.workspace_id,
            capture_evidence.source_id == Capture.source_id,
            capture_evidence.id == Capture.revision_id,
        ))
        .where(Capture.workspace_id == workspace_id,
               tuple_(Capture.source_id, Capture.document_id).not_in(snapshot.document_denials))
    ).subquery()
    scheduled = select(Job.id).where(
        Job.workspace_id == workspace_id, Job.source_id == latest.c.source_id,
        Job.revision_id == latest.c.revision_id, Job.stage.in_(PREPARATION_STAGES),
        operational_visible(snapshot, Job.created_at, now=now),
    ).correlate(latest).exists()
    changed_after_proposal = select(later_evidence.id).where(
        later_evidence.workspace_id == workspace_id,
        later_evidence.source_id == latest.c.source_id,
        later_evidence.document_id == latest.c.document_id,
        later_evidence.source_order > visible_ideas.c.source_order,
        later_evidence.source_order <= latest.c.source_order,
        or_(later_evidence.digest != latest.c.digest, later_evidence.policy_ref != latest.c.policy_ref),
    ).correlate(latest, visible_ideas).exists()
    candidates = union_all(
        select(
            visible_ideas.c.id, visible_ideas.c.source_id, visible_ideas.c.project_id,
            visible_ideas.c.observed_at, visible_ideas.c.version, literal("idea").label("kind"),
        ),
        select(
            latest.c.id, latest.c.source_id, latest.c.project_id,
            latest.c.observed_at, literal(0).label("version"), literal("capture").label("kind"),
        )
        .join(grants, and_(
            grants.c.source_id == latest.c.source_id, grants.c.id == latest.c.policy_ref,
        ))
        .where(
            latest.c.position == 1,
            ~positions_after(workspace_id, latest.c.source_id, latest.c.document_id, latest.c.source_order),
            retention_visible(snapshot, latest.c.retention_start, grants.c.kind, now=now, use="material"),
            ~select(visible_ideas.c.id).where(
            visible_ideas.c.source_id == latest.c.source_id,
            or_(
                visible_ideas.c.revision_id == latest.c.revision_id,
                and_(
                    latest.c.status == "unchanged", ~latest.c.has_title,
                    ~scheduled, ~changed_after_proposal,
                    visible_ideas.c.document_id == latest.c.document_id,
                    visible_ideas.c.policy_ref == latest.c.policy_ref,
                    visible_ideas.c.digest == latest.c.digest,
                ),
            ),
            or_(latest.c.project_id.is_(None), visible_ideas.c.project_id == latest.c.project_id),
        ).exists()),
    ).subquery()
    page = select(candidates)
    if project_id is not None:
        page = page.where(candidates.c.project_id == project_id)
    if cursor:
        page = page.where(
            tuple_(candidates.c.observed_at, candidates.c.id, candidates.c.kind)
            < tuple_(literal(cursor.observed_at), literal(cursor.id), literal(cursor.kind))
        )
    return db.execute(page.order_by(
        candidates.c.observed_at.desc(), candidates.c.id.desc(), candidates.c.kind.desc()
    ).limit(limit + 1)).all()


@router.get("")
def list_inbox(
    db: Db,
    identity: OwnerIdentity,
    request: Request,
    response: Response,
    project_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> InboxPage:
    workspace_id = identity.workspace_id
    config = settings_for(request).revocations
    previous = decode_cursor(cursor) if cursor is not None else None
    for _ in range(3):
        _, snapshot = checked_journal(db, config, workspace_id)
        candidates = inbox_candidates(db, workspace_id, snapshot, project_id, previous, limit)
        locked = {row.source_id for row in candidates}
        for source_id in sorted(locked):
            lock_source(db, workspace_id, source_id)
        _, snapshot = checked_journal(db, config, workspace_id)
        rows = inbox_candidates(db, workspace_id, snapshot, project_id, previous, limit)
        if all(row.source_id in locked for row in rows):
            break
        # A concurrent write changed which sources are on this page. Start a fresh lock order.
        db.rollback()
    else:
        raise HTTPException(503, "Inbox changed while loading")
    items: list[tuple[InboxItem, Cursor]] = []
    for row in rows:
        view: InboxItem | None = None
        if row.kind == "idea":
            idea = db.get(Idea, (workspace_id, row.id))
            proposal = db.get(Proposal, (workspace_id, row.id, row.version))
            if idea is not None and proposal is not None:
                view = idea_entry(db, config, idea, proposal)
        else:
            capture_row = db.get(Capture, (workspace_id, row.source_id, row.id))
            if capture_row is not None:
                capture_data = capture_view(db, snapshot, capture_row)
                if capture_data is not None:
                    view, _ = capture_data
        if view is not None:
            items.append((view, Cursor(observed_at=row.observed_at, id=row.id, kind=view.kind)))
    next_cursor = None
    if len(rows) > limit and items:
        _, boundary = items[min(limit, len(items)) - 1]
        next_cursor = urlsafe_b64encode(boundary.model_dump_json().encode()).decode()
    response.headers["Cache-Control"] = "no-store"
    return InboxPage(items=[item for item, _ in items[:limit]], next_cursor=next_cursor)
