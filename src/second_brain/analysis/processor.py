"""Ground and publish analysis under the existing capture job lease."""

import logging
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.budget import record_usage, remaining, reserve
from second_brain.analysis.extract import (
    SCHEMA_VERSION,
    AnalysisInput,
    AnalysisInvalid,
    GroundedProposal,
    ProjectContext,
    source_fragments,
    verify_output,
)
from second_brain.analysis.provider import AnalysisRuntime, ProviderResult
from second_brain.capture_models import Capture, Job, Revision, Source
from second_brain.db import Project, ProjectSnapshot
from second_brain.decision_models import Idea, Proposal, ProposalDocument, ProposalFragment
from second_brain.jobs import Lease, complete, owns_lease, settle
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.proposal_store import ProposalText, current_evidence, write_proposal
from second_brain.revocation_journal import JournalConfig
from second_brain.revoke import can_publish

logger = logging.getLogger(__name__)


def eligible_revision(db: Session, revision: Revision) -> bool:
    if not current_evidence(db, revision.workspace_id, revision.source_id, revision.id):
        return False
    # An out-of-order duplicate can have another prepare job even with identical text.
    return db.scalar(select(Job.id).join(Revision, and_(
        Revision.workspace_id == Job.workspace_id, Revision.source_id == Job.source_id,
        Revision.id == Job.revision_id, Revision.policy_ref == Job.policy_ref,
    )).where(
        Job.workspace_id == revision.workspace_id, Job.source_id == revision.source_id,
        Job.stage == "prepare", Revision.document_id == revision.document_id,
        Revision.source_order > revision.source_order,
    ).limit(1)) is None


def confirmed_projects(db: Session, lease: Lease) -> tuple[ProjectContext, ...]:
    return tuple(ProjectContext(
        snapshot.project_id, snapshot.revision, snapshot.name,
        snapshot.question, snapshot.goal, tuple(snapshot.constraints),
    ) for snapshot in db.scalars(select(ProjectSnapshot).join(Project, and_(
        Project.workspace_id == ProjectSnapshot.workspace_id, Project.id == ProjectSnapshot.project_id,
        Project.confirmed_revision == ProjectSnapshot.revision,
    )).where(Project.workspace_id == lease.workspace_id, Project.archived_at.is_(None))
        .order_by(Project.id)))


def manual_selection(db: Session, lease: Lease) -> bool:
    return db.scalar(select(Capture.id).join(Source, and_(
        Source.workspace_id == Capture.workspace_id, Source.id == Capture.source_id,
    )).where(
        Capture.workspace_id == lease.workspace_id, Capture.source_id == lease.source_id,
        Capture.revision_id == lease.revision_id, Capture.owner_selected,
        Source.kind == "manual",
    ).limit(1)) is not None


def store_grounded(
    db: Session, revision: Revision, drafts: tuple[GroundedProposal, ...],
    runtime: AnalysisRuntime, result: ProviderResult, request: AnalysisInput,
) -> None:
    for candidate in drafts:
        draft = candidate.proposal
        idea_id = uuid5(NAMESPACE_URL, "/".join((
            "second-brain", "analysis", revision.workspace_id.hex, revision.source_id.hex,
            revision.document_id.hex, draft.project_id.hex, str(draft.project_revision),
        )))
        idea = db.get(Idea, (revision.workspace_id, idea_id))
        if idea is None:
            idea = Idea(
                workspace_id=revision.workspace_id, id=idea_id, project_id=draft.project_id,
                project_revision=draft.project_revision, source_id=revision.source_id,
                document_id=revision.document_id,
            )
            db.add(idea)
            db.flush()
        latest = db.scalar(select(Proposal).where(
            Proposal.workspace_id == idea.workspace_id, Proposal.idea_id == idea.id,
        ).order_by(Proposal.version.desc()).limit(1))
        if latest is not None and latest.source_order >= revision.source_order:
            continue
        version = latest.version + 1 if latest is not None else 1
        write_proposal(
            db, idea, version, revision_id=revision.id, policy_ref=revision.policy_ref,
            source_order=revision.source_order,
            text=ProposalText(
                draft.title, draft.benefit, draft.check, draft.missing_evidence,
                counterargument=draft.counterargument, uncertainty=draft.uncertainty,
                analysis_provider=runtime.provider.name, analysis_model=result.model, analysis_schema=SCHEMA_VERSION,
            ),
        )
        db.flush()
        document_ordinals = sorted({
            evidence.document for evidence in candidate.fragments if evidence.document is not None
        })
        for ordinal in document_ordinals:
            snapshot = request.documents[ordinal - 1].snapshot
            db.add(ProposalDocument(
                workspace_id=idea.workspace_id, idea_id=idea.id, version=version, ordinal=ordinal,
                requested_url=snapshot.requested_url, final_url=snapshot.final_url,
                media_type=snapshot.media_type, fetched_at=snapshot.fetched_at,
                text=snapshot.text, digest=snapshot.digest,
            ))
        if document_ordinals:
            db.flush()
        db.add_all(ProposalFragment(
            workspace_id=idea.workspace_id, idea_id=idea.id, version=version, ordinal=index,
            start=evidence.start, end=evidence.end, quote=evidence.quote,
            document_ordinal=evidence.document,
        ) for index, evidence in enumerate(candidate.fragments, 1))


def analyze_lease(
    factory: sessionmaker[Session], lease: Lease, config: JournalConfig, runtime: AnalysisRuntime,
) -> None:
    scope = CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref)
    evidence = EvidenceRef(scope, lease.revision_id)
    revision_key = (lease.workspace_id, lease.source_id, lease.revision_id)
    reservation = None
    fetch_documents = runtime.fetcher is not None
    with factory.begin() as db:
        if not owns_lease(db, lease):
            return
        if not can_publish(db, config, [evidence], AccessMode.ANALYZE):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        revision = db.get(Revision, revision_key)
        if revision is None or revision.body is None or not eligible_revision(db, revision):
            complete(db, lease)
            return
        fragments = source_fragments(revision.body)
        if not fragments:
            complete(db, lease)
            return
        projects = confirmed_projects(db, lease)
        if not projects:
            settle(db, lease, state="ready", reason="project_unconfirmed", delay=timedelta(minutes=1), refund_attempt=True)
            return
        inline = AnalysisInput(revision.origin, fragments, projects)
        body = revision.body
        if fetch_documents and runtime.daily_token_limit is not None:
            fetch_documents = remaining(
                db, lease.workspace_id, datetime.now(UTC).date(), limit=runtime.daily_token_limit,
                background=not manual_selection(db, lease),
            ) >= runtime.provider.estimate(inline)

    request = inline
    if fetch_documents and runtime.fetcher is not None:
        def capture_still_readable() -> bool:
            with factory.begin() as db:
                if not can_publish(db, config, [evidence], AccessMode.ANALYZE):
                    return False
                current = db.get(Revision, revision_key)
                return current is not None and eligible_revision(db, current) and owns_lease(db, lease)

        request = request.with_documents(runtime.fetcher.collect(body, capture_still_readable))

    with factory.begin() as db:
        if not can_publish(db, config, [evidence], AccessMode.ANALYZE):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        revision = db.get(Revision, revision_key)
        if revision is None or not eligible_revision(db, revision):
            complete(db, lease)
            return
        if runtime.daily_token_limit is not None:
            now = datetime.now(UTC)
            background = not manual_selection(db, lease)
            try:
                estimate = runtime.provider.estimate(request)
            except AnalysisInvalid:
                if not request.documents:
                    raise
                request = inline
                estimate = runtime.provider.estimate(inline)
            reservation = reserve(
                db, lease.workspace_id, now.date(), tokens=estimate,
                limit=runtime.daily_token_limit, background=background,
            )
            if reservation is None and request.documents:
                request = inline
                reservation = reserve(
                    db, lease.workspace_id, now.date(), tokens=runtime.provider.estimate(inline),
                    limit=runtime.daily_token_limit, background=background,
                )
            if reservation is None:
                tomorrow = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC)
                settle(db, lease, state="ready", reason="analysis_budget", delay=tomorrow-now, refund_attempt=True)
                return
        same_projects = confirmed_projects(db, lease) == request.projects
        granted = can_publish(db, config, [evidence], AccessMode.ANALYZE)
        lease_current = owns_lease(db, lease)
        if not lease_current or not granted or not same_projects:
            if reservation is not None:
                record_usage(db, reservation, 0)
            if lease_current and not granted:
                settle(db, lease, state="failed", reason="grant_unavailable")
            elif lease_current:
                settle(db, lease, state="ready", reason="project_changed", delay=timedelta(seconds=5), refund_attempt=True)
            return

    if reservation is not None and reservation.warn:
        logger.warning("Analysis has reserved 80 percent of its daily token budget")
    result = runtime.provider.analyze(request)
    if reservation is not None and result.used_tokens is not None:
        with factory.begin() as db:
            record_usage(db, reservation, result.used_tokens)
    drafts = verify_output(request, result.output)

    with factory.begin() as db:
        if not owns_lease(db, lease):
            return
        if not can_publish(db, config, [evidence], AccessMode.ANALYZE):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        revision = db.get(Revision, revision_key)
        if revision is None or not eligible_revision(db, revision):
            complete(db, lease)
            return
        db.execute(select(Project.id).where(
            Project.workspace_id == lease.workspace_id, Project.id.in_([project.id for project in request.projects]),
        ).order_by(Project.id).with_for_update()).all()
        if not can_publish(db, config, [evidence], AccessMode.ANALYZE):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        current = confirmed_projects(db, lease)
        if current != request.projects:
            settle(db, lease, state="ready", reason="project_changed", delay=timedelta(seconds=5), refund_attempt=True)
            return
        if complete(db, lease):
            store_grounded(db, revision, drafts, runtime, result, request)
