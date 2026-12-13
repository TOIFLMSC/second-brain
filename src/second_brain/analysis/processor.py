"""Ground and publish analysis under the existing capture job lease."""

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.budget import record_usage, remaining, reserve
from second_brain.analysis.extract import (
    SCHEMA_VERSION,
    AnalysisInput,
    AnalysisInvalid,
    Fragment,
    GroundedProposal,
    ProjectContext,
    source_fragments,
    verify_output,
)
from second_brain.analysis.fetch import MAX_DOCUMENTS, FetchedDocument, PdfPageSpan, canonical_url
from second_brain.analysis.linked import linked_observations, links_to_reanalyze
from second_brain.analysis.ocr_evidence import screenshot_fragments
from second_brain.analysis.pdf import PDF_TYPE
from second_brain.analysis.pdf_ocr import PdfOcrPage
from second_brain.analysis.provider import (
    AnalysisRuntime,
    OpenAIProvider,
    ProviderResult,
    SubmissionDenied,
)
from second_brain.analysis.revisit import revisit_decision
from second_brain.capture_models import Capture, Revision, Source
from second_brain.db import Project
from second_brain.decision_models import (
    Idea,
    Proposal,
    ProposalContent,
    ProposalDocument,
    ProposalFragment,
)
from second_brain.jobs import (
    LINKED_ANALYSIS,
    OCR_ANALYSIS,
    TELEGRAM_PDF_ANALYSIS_PREFIX,
    Lease,
    complete,
    job_operation_visible,
    owns_lease,
    retry,
    settle,
    telegram_job_message,
)
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.projects import active_confirmed_snapshots
from second_brain.proposal_store import ProposalText, eligible_revision, write_proposal
from second_brain.retention_policy import RetentionUse
from second_brain.revocation_journal import JournalConfig, JournalUnavailable
from second_brain.revoke import can_publish, checked_journal, evidence_available
from second_brain.source_access import current_binding, lock_source
from second_brain.telegram.media_jobs import media_scope
from second_brain.telegram.models import TelegramBinding, TelegramPdfSnapshot

logger = logging.getLogger(__name__)


def can_analyze(
    db: Session, config: JournalConfig, evidence: EvidenceRef, *, use: RetentionUse = "derived",
) -> bool:
    return can_publish(db, config, [evidence], AccessMode.ANALYZE, use=use) and current_binding(db, evidence.scope)


def analysis_use(request: AnalysisInput) -> RetentionUse:
    if request.ocr_fragments or any(document.snapshot.media_type == PDF_TYPE for document in request.documents):
        return "media_derived"
    return "derived"


def live_analysis_lease(db: Session, config: JournalConfig, lease: Lease) -> bool:
    if not owns_lease(db, lease):
        return False
    _, snapshot = checked_journal(db, config, lease.workspace_id)
    return job_operation_visible(db, lease, snapshot, now=datetime.now(UTC))


def defer_paused_linked_update(db: Session, lease: Lease, automatic: bool) -> bool:
    if not automatic:
        return False
    binding = db.get(TelegramBinding, (lease.workspace_id, lease.source_id), populate_existing=True)
    if binding is None or not binding.paused:
        return False
    settle(db, lease, state="ready", reason="linked_source_paused", delay=timedelta(minutes=1), refund_attempt=True)
    return True


def confirmed_projects(db: Session, lease: Lease) -> tuple[ProjectContext, ...]:
    return tuple(ProjectContext(
        snapshot.project_id, snapshot.revision, snapshot.name,
        snapshot.question, snapshot.goal, tuple(snapshot.constraints),
    ) for snapshot in active_confirmed_snapshots(db, lease.workspace_id))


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
    provider_name: str, result: ProviderResult, request: AnalysisInput,
    config: JournalConfig, observations: dict[str, int], *, stage: str = "prepare", job_generation: int = 0,
) -> tuple[Proposal, ...]:
    linked_update = stage == LINKED_ANALYSIS
    native_pdf = stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX)
    generation = job_generation if stage == OCR_ANALYSIS else 0
    published = []
    for candidate in drafts:
        document_ordinals = sorted({
            evidence.document for evidence in candidate.fragments if evidence.document is not None
        })
        documents = [request.documents[ordinal - 1].snapshot for ordinal in document_ordinals]
        cited_links = {item.requested_url for item in documents if item.telegram_message_id is None}
        cited_pdfs = {item.telegram_message_id for item in documents if item.telegram_message_id is not None}
        if linked_update and not cited_links:
            continue
        if native_pdf and not cited_pdfs:
            continue
        cited_ocr = {
            (item.ocr.image_digest, item.ocr.version, item.ocr.line)
            for item in candidate.fragments if item.ocr is not None
        }
        if generation and not cited_ocr:
            continue
        draft = candidate.proposal
        idea_id = uuid5(NAMESPACE_URL, "/".join((
            "second-brain", "analysis", revision.workspace_id.hex, revision.source_id.hex,
            revision.document_id.hex, draft.project_id.hex, str(draft.project_revision),
        )))
        idea = db.get(Idea, (revision.workspace_id, idea_id))
        if idea is None:
            if linked_update:
                continue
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
        published_ocr_generation = generation
        if linked_update and (latest is None or latest.source_order != revision.source_order):
            continue
        if latest is not None:
            if latest.source_order > revision.source_order:
                continue
            if latest.source_order == revision.source_order:
                previous = db.get(ProposalContent, (idea.workspace_id, idea.id, latest.version))
                if (
                    previous is None or previous.revision_id != revision.id
                    or previous.policy_ref != revision.policy_ref
                ):
                    continue
                if linked_update:
                    outdated = db.scalars(select(ProposalDocument).where(
                        ProposalDocument.workspace_id == idea.workspace_id,
                        ProposalDocument.idea_id == idea.id, ProposalDocument.version == latest.version,
                        ProposalDocument.requested_url.in_(cited_links),
                        ProposalDocument.telegram_message_id.is_(None),
                    ))
                    if not any(observations.get(row.requested_url, 0) > row.observation for row in outdated):
                        continue
                    published_ocr_generation = previous.ocr_generation
                elif native_pdf:
                    old_pdfs = set(db.scalars(select(ProposalDocument.telegram_message_id).where(
                        ProposalDocument.workspace_id == idea.workspace_id,
                        ProposalDocument.idea_id == idea.id, ProposalDocument.version == latest.version,
                        ProposalDocument.telegram_message_id.is_not(None),
                    )))
                    if cited_pdfs <= old_pdfs:
                        continue
                    published_ocr_generation = previous.ocr_generation
                else:
                    if previous.ocr_generation >= generation:
                        continue
                    previous_ocr = {tuple(row) for row in db.execute(select(
                        ProposalFragment.ocr_image_digest, ProposalFragment.ocr_version, ProposalFragment.ocr_line,
                    ).where(
                        ProposalFragment.workspace_id == idea.workspace_id,
                        ProposalFragment.idea_id == idea.id, ProposalFragment.version == latest.version,
                        ProposalFragment.ocr_image_digest.is_not(None),
                    ))}
                    if previous_ocr == cited_ocr:
                        continue
        version = latest.version + 1 if latest is not None else 1
        revisit = revisit_decision(db, config, revision, request, candidate)
        reference_only = revisit is not None and revisit.state != "condition_observed"
        missing = draft.missing_evidence
        if reference_only:
            missing = (
                "Ограничение из прежнего решения действует в текущем паспорте."
                if revisit is not None and revisit.state == "constraint_active"
                else "Новые данные требуют сверки с условием возврата."
            )
        proposal, _ = write_proposal(
            db, idea, version, revision_id=revision.id, policy_ref=revision.policy_ref,
            source_order=revision.source_order,
            text=ProposalText(
                "Обновление материала по проекту" if reference_only else draft.title,
                ("Новая редакция сохранена с цитатами." if reference_only else draft.benefit),
                "Сверить новые данные с предыдущим решением." if reference_only else draft.check,
                missing,
                counterargument=None if reference_only else draft.counterargument,
                uncertainty=None if reference_only else draft.uncertainty,
                analysis_provider=provider_name, analysis_model=result.model, analysis_schema=SCHEMA_VERSION,
                media_input=analysis_use(request) == "media_derived",
                ocr_generation=published_ocr_generation,
                revisit_state=revisit.state if revisit is not None else None,
                previous_decision_id=revisit.decision_id if revisit is not None else None,
                return_proof_ordinal=revisit.proof_ordinal if revisit is not None else None,
            ),
        )
        db.flush()
        for ordinal in document_ordinals:
            snapshot = request.documents[ordinal - 1].snapshot
            db.add(ProposalDocument(
                workspace_id=idea.workspace_id, idea_id=idea.id, version=version, ordinal=ordinal,
                requested_url=snapshot.requested_url, final_url=snapshot.final_url,
                media_type=snapshot.media_type, fetched_at=snapshot.fetched_at,
                text=snapshot.text, digest=snapshot.digest,
                observation=observations.get(snapshot.requested_url, 0),
                pdf_pages=snapshot.stored_pdf_pages(),
                pdf_ocr_pages=snapshot.stored_pdf_ocr(),
                telegram_message_id=snapshot.telegram_message_id,
            ))
        if document_ordinals:
            db.flush()
        db.add_all(ProposalFragment(
            workspace_id=idea.workspace_id, idea_id=idea.id, version=version, ordinal=index,
            start=evidence.start, end=evidence.end, quote=evidence.quote,
            document_ordinal=evidence.document,
            ocr_source_id=revision.source_id if evidence.ocr else None,
            ocr_revision_id=revision.id if evidence.ocr else None,
            ocr_image_digest=evidence.ocr.image_digest if evidence.ocr else None,
            ocr_version=evidence.ocr.version if evidence.ocr else None,
            ocr_line=evidence.ocr.line if evidence.ocr else None,
        ) for index, evidence in enumerate(candidate.fragments, 1))
        published.append(proposal)
    return tuple(published)


def analyze_lease(
    factory: sessionmaker[Session], lease: Lease, config: JournalConfig, runtime: AnalysisRuntime,
) -> None:
    scope = CaptureScope(lease.workspace_id, lease.source_id, lease.policy_ref)
    evidence = EvidenceRef(scope, lease.revision_id)
    revision_key = (lease.workspace_id, lease.source_id, lease.revision_id)
    reservation = None
    linked_update = lease.stage == LINKED_ANALYSIS
    native_pdf = lease.stage.startswith(TELEGRAM_PDF_ANALYSIS_PREFIX)
    fetch_documents = runtime.fetcher is not None and not linked_update and not native_pdf
    observations: dict[str, int] = {}
    saved_documents: dict[str, FetchedDocument] = {}
    pending: set[str] = set()
    automatic = False
    allow_pdf_ocr = lease.source_id in runtime.pdf_ocr_sources
    native_generation: int | None = None
    native_documents: tuple[FetchedDocument, ...] = ()
    with factory.begin() as db:
        if not live_analysis_lease(db, config, lease):
            return
        if not can_analyze(
            db, config, evidence, use="media_derived" if native_pdf or lease.stage == OCR_ANALYSIS else "derived",
        ):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        revision = db.get(Revision, revision_key)
        if revision is None or revision.body is None or revision.local_only or not eligible_revision(db, revision):
            complete(db, lease)
            return
        if fetch_documents:
            source = db.get(Source, (lease.workspace_id, lease.source_id))
            fetch_documents = source is not None and source.kind != "rss"
        if native_pdf:
            message_id = telegram_job_message(lease.stage, TELEGRAM_PDF_ANALYSIS_PREFIX)
            snapshot = db.get(TelegramPdfSnapshot, (*revision_key, message_id)) if message_id is not None else None
            if snapshot is None or lease.source_id not in runtime.native_pdf_sources:
                complete(db, lease)
                return
            if snapshot.pdf_ocr_pages and not allow_pdf_ocr:
                postpone_pdf_ocr_scope(db, lease)
                return
            media = media_scope(db, config, lease, runtime.native_pdf_sources)
            if media is None:
                postpone_native_scope(db, lease)
                return
            native_generation = media.generation
            native_documents = (FetchedDocument(
                snapshot.origin, snapshot.origin, PDF_TYPE, snapshot.fetched_at, snapshot.text,
                tuple(PdfPageSpan.model_validate(page) for page in snapshot.pdf_pages), snapshot.message_id,
                pdf_ocr_pages=tuple(PdfOcrPage.model_validate(page) for page in snapshot.pdf_ocr_pages or ()),
            ),)
        fragments = source_fragments(revision.body)
        ocr: tuple[Fragment, ...] = ()
        if lease.stage == OCR_ANALYSIS and lease.source_id in runtime.ocr_sources:
            ocr = screenshot_fragments(db, evidence, first_number=len(fragments) + 1)
            if not ocr:
                complete(db, lease)
                return
        if not fragments and not ocr and not linked_update and not native_documents:
            complete(db, lease)
            return
        projects = confirmed_projects(db, lease)
        if not projects:
            settle(db, lease, state="ready", reason="project_unconfirmed", delay=timedelta(minutes=1), refund_attempt=True)
            return
        inline = AnalysisInput(revision.origin, fragments, projects, ocr_fragments=ocr)
        body = revision.body
        rows = {}
        if runtime.fetcher is not None and not native_pdf:
            rows = linked_observations(db, evidence)
            observations = {url: row.generation for url, row in rows.items()}
            hosts = runtime.fetcher.hosts
            latest = sorted(rows.values(), key=lambda row: row.fetched_at, reverse=True)
            saved_documents = {row.requested_url: FetchedDocument(
                row.requested_url, row.final_url, row.media_type, row.fetched_at, row.text,
                tuple(PdfPageSpan.model_validate(page) for page in row.pdf_pages or ()),
                pdf_ocr_pages=tuple(PdfOcrPage.model_validate(page) for page in row.pdf_ocr_pages or ()),
            ) for row in latest
                if canonical_url(row.requested_url, hosts) == row.requested_url
                and canonical_url(row.final_url, hosts) == row.final_url
                and runtime.fetcher.supports(row.media_type)}
        if linked_update:
            pending = links_to_reanalyze(db, evidence)
            if not pending:
                complete(db, lease)
                return
            saved_documents = {url: item for url, item in saved_documents.items() if url in pending}
            if not saved_documents:
                settle(db, lease, state="ready", reason="linked_hosts_unavailable",
                       delay=timedelta(minutes=1), refund_attempt=True)
                return
            saved_documents = {url: item for url, item in saved_documents.items() if allow_pdf_ocr or not item.pdf_ocr_pages}
            if not saved_documents:
                postpone_pdf_ocr_scope(db, lease)
                return
            manual = {url: item for url, item in saved_documents.items() if not rows[url].background}
            automatic = not manual
            if manual:
                saved_documents = manual
            if defer_paused_linked_update(db, lease, automatic):
                return
        if fetch_documents and runtime.daily_token_limit is not None:
            fetch_documents = remaining(
                db, lease.workspace_id, datetime.now(UTC).date(), limit=runtime.daily_token_limit,
                background=not manual_selection(db, lease),
            ) >= runtime.provider.estimate(inline)

    request = inline
    linked_batch: set[str] = set()
    if native_documents:
        request = inline.with_documents(native_documents, allow_pdf_ocr=allow_pdf_ocr)
    if linked_update:
        selected = tuple(saved_documents.values())[:MAX_DOCUMENTS]
        linked_batch = {document.requested_url for document in selected}
        request = inline.with_documents(selected, allow_pdf_ocr=allow_pdf_ocr)
    if fetch_documents and runtime.fetcher is not None:
        def capture_still_readable(*, use: RetentionUse = "derived") -> bool:
            with factory.begin() as db:
                lock_source(db, lease.workspace_id, lease.source_id)
                if not current_binding(db, evidence.scope):
                    return False
                current = db.get(Revision, revision_key)
                if current is None or not eligible_revision(db, current):
                    return False
                _, snapshot = checked_journal(db, config, lease.workspace_id)
                return evidence_available(
                    db, snapshot, [evidence], AccessMode.ANALYZE, now=datetime.now(UTC), use=use,
                ) and owns_lease(db, lease, snapshot)

        urls = runtime.fetcher.note_urls(body)
        fetched = runtime.fetcher.collect_urls(
            (url for url in urls if url not in observations), capture_still_readable,
            source_id=lease.source_id,
            pdf_allowed=lambda: capture_still_readable(use="media_derived"),
        )
        snapshots = saved_documents | {item.requested_url: item for item in fetched}
        request = request.with_documents(tuple(snapshots[url] for url in urls if url in snapshots),
                                         allow_pdf_ocr=allow_pdf_ocr)

    with factory.begin() as db:
        if not can_analyze(db, config, evidence):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        if analysis_use(request) == "media_derived" and not can_analyze(db, config, evidence, use="media_derived"):
            if linked_update or native_pdf or request.ocr_fragments:
                settle(db, lease, state="failed", reason="grant_unavailable")
                return
            request = inline.with_documents(tuple(
                item.snapshot for item in request.documents if item.snapshot.media_type != PDF_TYPE
            ))
        if defer_paused_linked_update(db, lease, automatic):
            return
        if not native_scope_current(db, config, lease, runtime, native_generation):
            postpone_native_scope(db, lease)
            return
        revision = db.get(Revision, revision_key)
        if revision is None or not eligible_revision(db, revision):
            complete(db, lease)
            return
        if (request.documents or linked_update) and not native_pdf and not documents_still_current(
            db, evidence, observations,
        ):
            postpone_linked_change(db, lease)
            return
        if (native_pdf or linked_update) and not request.documents:
            if linked_update:
                settle_linked_batch(db, lease, evidence, pending, linked_batch)
            else:
                complete(db, lease)
            return
        if runtime.daily_token_limit is not None:
            now = datetime.now(UTC)
            background = automatic or not manual_selection(db, lease)
            try:
                estimate = runtime.provider.estimate(request)
            except AnalysisInvalid:
                if not request.documents or linked_update or native_pdf:
                    raise
                request = inline
                estimate = runtime.provider.estimate(inline)
            reservation = reserve(
                db, lease.workspace_id, now.date(), tokens=estimate,
                limit=runtime.daily_token_limit, background=background,
            )
            if reservation is None and request.documents and not linked_update and not native_pdf:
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
        granted = can_analyze(db, config, evidence, use=analysis_use(request))
        lease_current = live_analysis_lease(db, config, lease)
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

    @contextmanager
    def permit_submission() -> Iterator[None]:
        with factory.begin() as db, ExitStack() as stack:
            try:
                lock_source(db, scope.workspace_id, scope.source_id)
                db.execute(select(Project.id).where(
                    Project.workspace_id == lease.workspace_id, Project.id.in_([project.id for project in request.projects]),
                ).order_by(Project.id).with_for_update()).all()
                journal, snapshot = checked_journal(db, config, scope.workspace_id)
                stack.enter_context(journal.guard_epoch(snapshot.epoch))
                binding = db.get(TelegramBinding, (scope.workspace_id, scope.source_id), populate_existing=True)
                if binding is not None and (
                    binding.policy_ref != scope.policy_ref
                    or (automatic or native_generation is not None) and binding.paused
                    or native_generation is not None and binding.generation != native_generation
                ):
                    raise SubmissionDenied("scope_changed")
                revision = db.get(Revision, revision_key)
                if revision is None or not eligible_revision(db, revision):
                    raise SubmissionDenied("edition_changed")
                if confirmed_projects(db, lease) != request.projects:
                    raise SubmissionDenied("project_changed")
                if request.documents and not native_pdf and not documents_still_current(db, evidence, observations):
                    raise SubmissionDenied("linked_evidence_changed")
                if not evidence_available(
                    db, snapshot, [evidence], AccessMode.ANALYZE, now=datetime.now(UTC), use=analysis_use(request),
                ):
                    raise SubmissionDenied("grant_unavailable")
                if not owns_lease(db, lease, snapshot, now=datetime.now(UTC)):
                    raise SubmissionDenied("lease_expired")
            except JournalUnavailable:
                raise SubmissionDenied("journal_unavailable") from None
            except OperationalError:
                raise SubmissionDenied("submission_unavailable") from None
            yield

    try:
        if isinstance(runtime.provider, OpenAIProvider):
            result = runtime.provider.analyze(request, permit=permit_submission)
        else:
            result = runtime.provider.analyze(request)
    except SubmissionDenied as error:
        reason = str(error)
        with factory.begin() as db:
            if reservation is not None:
                record_usage(db, reservation, 0)
            if reason in ("grant_unavailable", "analysis_invalid"):
                settle(db, lease, state="failed", reason=reason)
            elif reason == "connection_unavailable":
                retry(db, lease)
            elif reason == "edition_changed":
                complete(db, lease)
            elif reason != "lease_expired":
                settle(db, lease, state="ready", reason=reason, delay=timedelta(seconds=5), refund_attempt=True)
        return
    if reservation is not None and result.used_tokens is not None:
        with factory.begin() as db:
            record_usage(db, reservation, result.used_tokens)
    drafts = verify_output(request, result.output)

    with factory.begin() as db:
        if not live_analysis_lease(db, config, lease):
            return
        if not can_analyze(db, config, evidence, use=analysis_use(request)) or not live_analysis_lease(db, config, lease):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        if defer_paused_linked_update(db, lease, automatic):
            return
        if not native_scope_current(db, config, lease, runtime, native_generation):
            postpone_native_scope(db, lease)
            return
        revision = db.get(Revision, revision_key)
        if revision is None or not eligible_revision(db, revision):
            complete(db, lease)
            return
        db.execute(select(Project.id).where(
            Project.workspace_id == lease.workspace_id, Project.id.in_([project.id for project in request.projects]),
        ).order_by(Project.id).with_for_update()).all()
        if not can_analyze(db, config, evidence, use=analysis_use(request)):
            settle(db, lease, state="failed", reason="grant_unavailable")
            return
        current = confirmed_projects(db, lease)
        if current != request.projects:
            settle(db, lease, state="ready", reason="project_changed", delay=timedelta(seconds=5), refund_attempt=True)
            return
        if request.documents and not native_pdf and not documents_still_current(db, evidence, observations):
            postpone_linked_change(db, lease)
            return
        if not live_analysis_lease(db, config, lease):
            return
        settled = settle_linked_batch(db, lease, evidence, pending, linked_batch) if linked_update else complete(db, lease)
        if settled:
            store_grounded(
                db, revision, drafts, runtime.provider.name, result, request, config, observations,
                stage=lease.stage, job_generation=lease.generation,
            )


def settle_linked_batch(db: Session, lease: Lease, evidence: EvidenceRef, pending: set[str], reviewed: set[str]) -> bool:
    settled = settle(db, lease, state="ready", refund_attempt=True) if pending - reviewed else complete(db, lease)
    if settled:
        for url, row in linked_observations(db, evidence).items():
            if url in reviewed:
                row.reviewed_generation = row.generation
    return settled


def documents_still_current(db: Session, evidence: EvidenceRef, observations: dict[str, int]) -> bool:
    return observations == {url: row.generation for url, row in linked_observations(db, evidence).items()}


def postpone_linked_change(db: Session, lease: Lease) -> None:
    settle(db, lease, state="ready", reason="linked_evidence_changed", refund_attempt=True)


def native_scope_current(
    db: Session, config: JournalConfig, lease: Lease, runtime: AnalysisRuntime, generation: int | None,
) -> bool:
    if generation is None:
        return True
    current = media_scope(db, config, lease, runtime.native_pdf_sources)
    return current is not None and current.generation == generation


def postpone_native_scope(db: Session, lease: Lease) -> None:
    settle(db, lease, state="ready", reason="pdf_scope_changed", delay=timedelta(seconds=5), refund_attempt=True)


def postpone_pdf_ocr_scope(db: Session, lease: Lease) -> None:
    settle(db, lease, state="ready", reason="pdf_ocr_scope_unavailable", delay=timedelta(minutes=1), refund_attempt=True)
