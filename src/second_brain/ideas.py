from _thread import LockType
from datetime import UTC, datetime
from typing import Annotated, Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.fetch import DocumentFetcher
from second_brain.analysis.linked import linked_observations
from second_brain.analysis.ocr import ImageBox, OCRLine
from second_brain.analysis.ocr_models import OCRSnapshot
from second_brain.analysis.processor import can_analyze
from second_brain.analysis.revisit import RevisitState
from second_brain.auth import MutationIdentity, OwnerIdentity, active_owner_session
from second_brain.capture_models import Capture, Revision
from second_brain.db import Db, Project, ProjectSnapshot
from second_brain.decision_models import (
    Decision,
    Idea,
    LinkedObservation,
    Proposal,
    ProposalContent,
    ProposalDocument,
    ProposalFragment,
)
from second_brain.jobs import LINKED_ANALYSIS, enqueue_analysis_update
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.projects import lock_project, require_active_project
from second_brain.proposal_store import (
    ProposalText,
    current_grounded_proposal,
    eligible_revision,
    write_proposal,
)
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import can_publish, checked_journal
from second_brain.settings import Settings
from second_brain.source_access import lock_source

router = APIRouter()
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$")
]
Title = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00]+$")
]


class RevisitView(BaseModel):
    state: RevisitState
    previous_decision_id: UUID | None
    return_proof_ordinal: int | None


class IdeaView(BaseModel):
    idea_id: UUID
    proposal_id: UUID
    version: int
    current_version: int
    decision_id: UUID | None
    project_id: UUID
    project_revision: int
    project_name: str
    project_question: str
    project_goal: str | None
    project_archived: bool
    project_constraints: list[str]
    source_id: UUID
    revision_id: UUID
    title: str
    summary: str
    next_step: str
    missing_evidence: str | None
    published_at: datetime
    evidence_occurred_at: datetime
    evidence_observed_at: datetime
    synthetic: bool
    counterargument: str | None
    uncertainty: str | None
    analysis_provider: str | None
    analysis_model: str | None
    analysis_schema: str | None
    fragments: list["FragmentView"]
    revisit: RevisitView | None = None


class OCRCitationView(BaseModel):
    capture_id: UUID | None
    image_digest: str
    version: int
    line: int
    box: ImageBox
    state: str
    confidence: float | None


class FragmentView(BaseModel):
    start: int
    end: int
    quote: str
    document_ordinal: int | None = None
    ocr: OCRCitationView | None = None


class DocumentView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: int
    ordinal: int
    requested_url: str
    final_url: str
    media_type: str
    fetched_at: AwareDatetime
    text: str
    digest: str


class DocumentCheck(BaseModel):
    ordinal: int
    status: Literal["unchanged", "changed", "unavailable"]


class SyntheticProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capture_id: UUID
    project_id: UUID
    idea_id: UUID | None = None
    title: Title
    summary: Description
    next_step: Description
    missing_evidence: Description | None = None


def settings_for(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def allow_synthetic_proposals(request: Request) -> None:
    if not settings_for(request).synthetic_proposals:
        raise HTTPException(404, "Not found")


def idea_proposals(idea: Idea) -> Select[tuple[Proposal]]:
    return (
        select(Proposal)
        .where(Proposal.workspace_id == idea.workspace_id, Proposal.idea_id == idea.id)
        .order_by(Proposal.version.desc())
    )


def readable_content(
    db: Session, config: JournalConfig | None, idea: Idea, version: int
) -> ProposalContent | None:
    lock_source(db, idea.workspace_id, idea.source_id)
    key = (idea.workspace_id, idea.id, version)
    metadata = db.execute(
        select(ProposalContent.policy_ref, ProposalContent.revision_id).where(
            ProposalContent.workspace_id == idea.workspace_id,
            ProposalContent.idea_id == idea.id,
            ProposalContent.version == version,
            ProposalContent.source_id == idea.source_id,
        )
    ).one_or_none()
    if metadata is None:
        checked_journal(db, config, idea.workspace_id)
        return None
    reference = EvidenceRef(
        CaptureScope(idea.workspace_id, idea.source_id, metadata.policy_ref),
        metadata.revision_id,
    )
    if not can_publish(db, config, [reference], AccessMode.ANALYZE):
        return None
    return db.get(ProposalContent, key)


def proposal_fragments(db: Session, content: ProposalContent) -> list[FragmentView]:
    rows = db.scalars(select(ProposalFragment).where(
        ProposalFragment.workspace_id == content.workspace_id,
        ProposalFragment.idea_id == content.idea_id,
        ProposalFragment.version == content.version,
    ).order_by(ProposalFragment.ordinal)).all()
    capture_id = None
    if any(row.ocr_version is not None for row in rows):
        capture_id = db.scalar(select(Capture.id).where(
            Capture.workspace_id == content.workspace_id, Capture.source_id == content.source_id,
            Capture.revision_id == content.revision_id, Capture.policy_ref == content.policy_ref,
        ).order_by(Capture.observed_at, Capture.id).limit(1))
    result = []
    for row in rows:
        ocr = None
        if row.ocr_image_digest is not None and row.ocr_version is not None and row.ocr_line is not None:
            snapshot = db.get(OCRSnapshot, (
                content.workspace_id, content.source_id, content.revision_id,
                row.ocr_image_digest, row.ocr_version,
            ))
            if snapshot is None or row.ocr_line > len(snapshot.lines):
                raise RuntimeError("OCR citation has no matching line")
            line = OCRLine.model_validate(snapshot.lines[row.ocr_line - 1])
            ocr = OCRCitationView(
                capture_id=capture_id, image_digest=row.ocr_image_digest, version=row.ocr_version,
                line=row.ocr_line, box=line.box, state=line.state, confidence=line.confidence,
            )
        result.append(FragmentView(
            start=row.start, end=row.end, quote=row.quote, document_ordinal=row.document_ordinal, ocr=ocr,
        ))
    return result


def idea_view(
    db: Session, idea: Idea, proposal: Proposal, current_version: int, content: ProposalContent
) -> IdeaView:
    snapshot = db.get(ProjectSnapshot, (idea.workspace_id, idea.project_id, idea.project_revision))
    project = db.get(Project, (idea.workspace_id, idea.project_id))
    if snapshot is None or project is None:
        raise RuntimeError("Confirmed project snapshot is missing")
    evidence = db.execute(
        select(Revision.occurred_at, Revision.observed_at).where(
            Revision.workspace_id == idea.workspace_id,
            Revision.source_id == content.source_id,
            Revision.id == content.revision_id,
        )
    ).one()
    decision = db.get(Decision, (idea.workspace_id, idea.id, proposal.version))
    return IdeaView(
        idea_id=idea.id,
        proposal_id=proposal.id,
        version=proposal.version,
        current_version=current_version,
        decision_id=decision.id if decision is not None else None,
        project_id=idea.project_id,
        project_revision=idea.project_revision,
        project_name=snapshot.name,
        project_question=snapshot.question,
        project_goal=snapshot.goal,
        project_archived=project.archived_at is not None,
        project_constraints=snapshot.constraints,
        source_id=content.source_id,
        revision_id=content.revision_id,
        title=content.title,
        summary=content.summary,
        next_step=content.next_step,
        missing_evidence=(
            content.missing_evidence if current_grounded_proposal(db, idea, content)
            else "Нужна проверка по текущему паспорту и редакции источника."
        ),
        published_at=proposal.published_at.astimezone(UTC),
        evidence_occurred_at=evidence.occurred_at.astimezone(UTC),
        evidence_observed_at=evidence.observed_at.astimezone(UTC),
        synthetic=content.analysis_provider in (None, "fixture"),
        counterargument=content.counterargument,
        uncertainty=content.uncertainty,
        analysis_provider=content.analysis_provider,
        analysis_model=content.analysis_model,
        analysis_schema=content.analysis_schema,
        fragments=proposal_fragments(db, content),
        revisit=(
            RevisitView(
                state=cast(RevisitState, content.revisit_state),
                previous_decision_id=content.previous_decision_id,
                return_proof_ordinal=content.return_proof_ordinal,
            ) if content.revisit_state is not None else None
        ),
    )


@router.get("/ideas/{idea_id}")
def get_idea(
    idea_id: UUID,
    db: Db,
    identity: OwnerIdentity,
    request: Request,
    response: Response,
    as_of: AwareDatetime | None = None,
    version: Annotated[int | None, Query(gt=0, le=2**31 - 1)] = None,
) -> IdeaView:
    if version is not None and as_of is not None:
        raise HTTPException(422, "Select a version or an observation time")
    idea = db.get(Idea, (identity.workspace_id, idea_id))
    if idea is None:
        raise HTTPException(404, "Idea unavailable")
    lock_source(db, idea.workspace_id, idea.source_id)
    latest = db.scalar(idea_proposals(idea).limit(1))
    historical = latest
    if version is not None:
        historical = db.get(Proposal, (idea.workspace_id, idea.id, version))
    if as_of is not None:
        historical = db.scalar(idea_proposals(idea).where(Proposal.published_at <= as_of).limit(1))
    if not latest or not historical:
        raise HTTPException(404, "Idea unavailable")
    content = readable_content(db, settings_for(request).revocations, idea, historical.version)
    if content is None:
        raise HTTPException(404, "Idea unavailable")
    response.headers["Cache-Control"] = "no-store"
    return idea_view(db, idea, historical, latest.version, content)


@router.get("/ideas/{idea_id}/documents/{ordinal}")
def get_document(
    idea_id: UUID,
    ordinal: Annotated[int, Path(gt=0, le=2**31 - 1)],
    version: Annotated[int, Query(gt=0, le=2**31 - 1)],
    db: Db, identity: OwnerIdentity, request: Request, response: Response,
) -> DocumentView:
    idea = db.get(Idea, (identity.workspace_id, idea_id))
    config = settings_for(request).revocations
    if idea is None or readable_content(db, config, idea, version) is None:
        raise HTTPException(404, "Document unavailable")
    document = db.get(ProposalDocument, (idea.workspace_id, idea.id, version, ordinal))
    if document is None:
        raise HTTPException(404, "Document unavailable")
    response.headers["Cache-Control"] = "no-store"
    return DocumentView.model_validate(document)


@router.post("/ideas/{idea_id}/recheck-documents")
def recheck_documents(
    idea_id: UUID,
    version: Annotated[int, Query(gt=0, le=2**31 - 1)],
    identity: MutationIdentity, request: Request, response: Response,
) -> list[DocumentCheck]:
    fetcher = cast(DocumentFetcher | None, request.app.state.document_fetcher)
    config = settings_for(request).revocations
    if fetcher is None or config is None:
        raise HTTPException(503, "Document recheck unavailable")
    factory = cast(sessionmaker[Session], request.app.state.session_factory)
    lock = cast(LockType, request.app.state.document_recheck_lock)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "Document recheck in progress")
    try:
        with factory.begin() as db:
            idea = db.get(Idea, (identity.workspace_id, idea_id))
            content = readable_content(db, config, idea, version) if idea is not None else None
            if idea is None or content is None:
                raise HTTPException(404, "Idea unavailable")
            ref = EvidenceRef(CaptureScope(idea.workspace_id, idea.source_id, content.policy_ref), content.revision_id)
            documents = tuple(db.scalars(select(ProposalDocument).where(
                ProposalDocument.workspace_id == idea.workspace_id,
                ProposalDocument.idea_id == idea.id, ProposalDocument.version == version,
            ).order_by(ProposalDocument.ordinal)))
            if not documents:
                raise HTTPException(404, "No linked citations")
            baseline = {url: row.generation for url, row in linked_observations(db, ref).items()}

        def recheck_allowed(db: Session) -> bool:
            scope = ref.scope
            if not can_analyze(db, config, ref):
                return False
            if active_owner_session(db, identity.token_digest).workspace_id != identity.workspace_id:
                raise HTTPException(401, "Owner session required")
            revision = db.get(Revision, (scope.workspace_id, scope.source_id, ref.revision_id))
            return (
                revision is not None and eligible_revision(db, revision)
                and db.scalar(idea_proposals(idea).with_only_columns(Proposal.version).limit(1)) == version
            )

        def still_readable() -> bool:
            with factory.begin() as db:
                return recheck_allowed(db)

        observed = {item.requested_url: item for item in fetcher.collect_urls(
            (document.requested_url for document in documents), still_readable,
        )}
        with factory.begin() as db:
            if not recheck_allowed(db):
                raise HTTPException(409, "Evidence no longer current")
            current = linked_observations(db, ref)
            if baseline != {url: row.generation for url, row in current.items()}:
                raise HTTPException(409, "Document observations changed during recheck")
            checks = []
            advanced = False
            for document in documents:
                fresh = observed.get(document.requested_url)
                if fresh is None:
                    checks.append(DocumentCheck(ordinal=document.ordinal, status="unavailable"))
                    continue
                latest = current.get(document.requested_url)
                changed = (fresh.digest, fresh.final_url) != (document.digest, document.final_url)
                if latest is not None:
                    advance = (fresh.digest, fresh.final_url) != (latest.digest, latest.final_url)
                else:
                    advance = changed or db.scalar(select(ProposalDocument.ordinal).join(ProposalContent, and_(
                        ProposalContent.workspace_id == ProposalDocument.workspace_id,
                        ProposalContent.idea_id == ProposalDocument.idea_id,
                        ProposalContent.version == ProposalDocument.version,
                    )).where(
                        ProposalContent.workspace_id == idea.workspace_id,
                        ProposalContent.source_id == ref.scope.source_id,
                        ProposalContent.revision_id == ref.revision_id,
                        ProposalContent.policy_ref == ref.scope.policy_ref,
                        ProposalDocument.requested_url == document.requested_url,
                        or_(ProposalDocument.digest != fresh.digest, ProposalDocument.final_url != fresh.final_url),
                    ).limit(1)) is not None
                already_stale = latest is not None and latest.generation > document.observation
                checks.append(DocumentCheck(ordinal=document.ordinal,
                                            status="changed" if changed or advance or already_stale else "unchanged"))
                if advance:
                    advanced = True
                    if latest is None:
                        latest = LinkedObservation(
                            workspace_id=idea.workspace_id, source_id=ref.scope.source_id,
                            revision_id=ref.revision_id, policy_ref=ref.scope.policy_ref,
                            requested_url=document.requested_url, generation=0,
                        )
                        db.add(latest)
                    latest.generation += 1
                    latest.final_url = fresh.final_url
                    latest.media_type = fresh.media_type
                    latest.fetched_at = fresh.fetched_at
                    latest.text = fresh.text
                    latest.digest = fresh.digest
            if advanced:
                enqueue_analysis_update(db, ref, LINKED_ANALYSIS, now=datetime.now(UTC))
            response.headers["Cache-Control"] = "no-store"
        return checks
    finally:
        lock.release()


@router.post(
    "/testing/proposals",
    status_code=201,
    dependencies=[Depends(allow_synthetic_proposals)],
    include_in_schema=False,
)
def publish_synthetic_proposal(
    body: SyntheticProposal, db: Db, identity: MutationIdentity, request: Request, response: Response
) -> IdeaView:
    workspace_id = identity.workspace_id
    config = settings_for(request).revocations
    capture_statement = select(Capture).where(
        Capture.workspace_id == workspace_id, Capture.id == body.capture_id
    )
    source_id = db.scalar(capture_statement.with_only_columns(Capture.source_id))
    if source_id is None:
        raise HTTPException(404, "Capture unavailable")
    lock_source(db, workspace_id, source_id)
    project = lock_project(db, workspace_id, body.project_id)
    require_active_project(project)
    if project.confirmed_revision is None:
        raise HTTPException(409, "Confirm the project first")

    capture = db.scalar(capture_statement)
    if capture is None or not can_publish(
        db,
        config,
        [EvidenceRef(CaptureScope(workspace_id, source_id, capture.policy_ref), capture.revision_id)],
        AccessMode.ANALYZE,
    ):
        raise HTTPException(404, "Capture unavailable")

    if body.idea_id is None:
        idea = Idea(
            workspace_id=workspace_id,
            id=uuid4(),
            project_id=project.id,
            project_revision=project.confirmed_revision,
            source_id=source_id,
            document_id=capture.document_id,
        )
        db.add(idea)
        db.flush()
        version = 1
    else:
        existing = db.get(Idea, (workspace_id, body.idea_id))
        if existing is None or (
            existing.project_id,
            existing.project_revision,
            existing.source_id,
            existing.document_id,
        ) != (project.id, project.confirmed_revision, source_id, capture.document_id):
            raise HTTPException(404, "Idea unavailable")
        idea = existing
        previous = db.scalar(idea_proposals(idea).limit(1))
        if previous is None or capture.source_order <= previous.source_order:
            raise HTTPException(409, "The captured edition does not replace the current one")
        version = previous.version + 1

    proposal, content = write_proposal(
        db, idea, version, revision_id=capture.revision_id, policy_ref=capture.policy_ref,
        source_order=capture.source_order,
        text=ProposalText(body.title, body.summary, body.next_step, body.missing_evidence),
    )
    view = idea_view(db, idea, proposal, version, content)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return view
