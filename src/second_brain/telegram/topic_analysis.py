"""Use the existing grounded provider for bounded batches from one opted-in topic."""

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from second_brain import relevance
from second_brain.analysis.extract import (
    NUMBERS,
    AnalysisInput,
    AnalysisInvalid,
    AnalysisOutput,
    Fragment,
    Paragraph,
    ProjectContext,
    ProposalDraft,
    ProtectedText,
    safe_output,
    source_fragments,
    verify_output,
)
from second_brain.analysis.provider import OpenAIProvider, ProviderUnavailable, SubmissionDenied
from second_brain.analysis.redaction import redacted
from second_brain.codex_projects import CodexDiscovery
from second_brain.codex_usage import budget_reached, recorder
from second_brain.db import CodexProjectLink, Project
from second_brain.project_research import stems
from second_brain.projects import active_confirmed_snapshots
from second_brain.research_library import fingerprint, library, preferences, proposal_text, recall
from second_brain.revocation_journal import Journal, JournalSnapshot, JournalUnavailable
from second_brain.revoke import checked_journal
from second_brain.settings import Settings
from second_brain.telegram import opportunities, practices, publication, topic_assets, topic_photos
from second_brain.telegram.catalog import CatalogError, PrivateHistory, PrivateHistoryMessage
from second_brain.telegram.local_research import (
    CodexResearch,
    HostedResearch,
    InvalidAssessment,
    research,
)
from second_brain.telegram.publication_media import mask_parts
from second_brain.telegram.topic_blocks import archive_entry, visible_items
from second_brain.telegram.topic_watch import (
    WatchTarget,
    configured_watch,
    lock_watch,
    watch_state,
    watch_target,
)
from second_brain.telegram.topic_watch_models import (
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicMessage,
    TopicRecheck,
    TopicWatch,
    latest_edition,
)
from second_brain.telegram_catalog import visible_history

logger = logging.getLogger(__name__)
DAILY_REQUESTS = 300
RETRY_DELAY = timedelta(minutes=3)


@dataclass(frozen=True)
class Job:
    target: WatchTarget
    reader_id: int
    previous: int
    anchor: int
    message_ids: tuple[int, ...]
    request: AnalysisInput
    budget_day: date
    lease: datetime
    edition: int | None
    prior_ids: tuple[int, ...]
    reserved: int
    revisit: tuple[UUID, ...]
    entry_ids: tuple[int, ...]
    memory: dict[UUID, list[str]]
    ocr: bool
    epoch: int
    codex_limit: int = 0
    codex_attempt: int = 0
    publication_key: str = ""


class TopicReviewOutput(AnalysisOutput):
    conclusion: Paragraph


class PortfolioOutput(TopicReviewOutput):
    # An aggregate of individually verified turns. The provider response schema stays bounded.
    proposals: list[ProposalDraft]


class ResearchBudgetExhausted(SubmissionDenied):
    pass


class BudgetExhausted(SubmissionDenied):
    pass


class TopicReviewProvider(OpenAIProvider):
    output_type: type[AnalysisOutput] = TopicReviewOutput
    task_instructions = (
        "\nEvaluate the last numbered message as the one entry under review. Older messages are reply context. "
        "Write a concise Russian conclusion even if no confirmed project is an appropriate match. "
        "Ground the conclusion in the reviewed entry. A forwarded message is still the reviewed entry. "
        "Propose a practical experiment only when its applicability to the particular project is justified."
    )


def project_context(db: Session, workspace_id: UUID) -> tuple[ProjectContext, ...]:
    return tuple(
        ProjectContext(row.project_id, row.revision, row.name, row.question, row.goal, tuple(row.constraints))
        for row in active_confirmed_snapshots(db, workspace_id)
    )


def build_request(messages: list[PrivateHistoryMessage], projects: tuple[ProjectContext, ...], *,
                  focus_from: int | None = None, transcripts: dict[int, str] | None = None,
                  observations: dict[int, list[tuple[str, str]]] | None = None) -> AnalysisInput:
    fragments: list[Fragment] = []
    offset = 0
    bodies = mask_parts([m.body for m in messages]) if observations is not None else [m.body for m in messages]
    for number, item in enumerate(messages, 1):
        body = bodies[number-1]
        if text := (transcripts or {}).get(item.id):
            body += "\n\n" + text
        fragments.extend(
            replace(fragment, message_number=number) for fragment in source_fragments(
                body, first_number=len(fragments) + 1, first_offset=offset,
            )
        )
        offset += len(body) + 1
        for label, line in (observations or {}).get(item.id, ()):
            fragments.append(publication.MediaFragment(len(fragments)+1, offset, line, message_number=number,
                                                       sample=label))
            offset += len(line) + 1
    return AnalysisInput(messages[focus_from - 1 if focus_from else -1].origin, tuple(fragments), projects,
                         focus_from=focus_from)


def selected_messages(
    db: Session, settings: Settings, target: WatchTarget, items: list[PrivateHistoryMessage],
) -> list[PrivateHistoryMessage]:
    _, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
    return visible_items(items, target, snapshot)


def latest_feedback(db: Session, target: WatchTarget, snapshot: JournalSnapshot) -> str | None:
    review = db.scalar(select(TopicFinding).where(
        TopicFinding.workspace_id == target.workspace_id, TopicFinding.source_id == target.source_id,
        TopicFinding.reviewed_at.is_not(None), TopicFinding.feedback.is_not(None),
    ).order_by(TopicFinding.anchor_id.desc()).limit(1))
    if review is None or not review.feedback:
        return None
    _, content = latest_edition(db, review)
    rows = [db.get(TopicMessage, (target.workspace_id, target.source_id, key)) for key in content["message_ids"]]
    items = [PrivateHistoryMessage.model_validate(row.body) for row in rows if row is not None]
    if len(visible_items(items, target, snapshot)) != len(rows):
        return None
    return review.feedback


def project_memory(db: Session, target: WatchTarget, snapshot: JournalSnapshot,
                   projects: tuple[ProjectContext, ...]) -> dict[UUID, list[str]]:
    confirmed = {str(p.id): p.id for p in projects}
    history: dict[UUID, list[str]] = {}
    reviews = db.scalars(select(TopicFinding).where(
        TopicFinding.workspace_id == target.workspace_id, TopicFinding.source_id == target.source_id,
        TopicFinding.reviewed_at.is_not(None),
    ).order_by(TopicFinding.anchor_id.desc()))
    for review in reviews:
        _, body = latest_edition(db, review)
        if not body["results"]:
            continue
        rows = db.scalars(select(TopicMessage).where(
            TopicMessage.workspace_id == target.workspace_id, TopicMessage.source_id == target.source_id,
            TopicMessage.message_id.in_(body["message_ids"]),
        ))
        items = [PrivateHistoryMessage.model_validate(row.body) for row in rows]
        if len(visible_items(items, target, snapshot)) != len(set(body["message_ids"])):
            continue
        for item in body["results"]:
            key = confirmed.get(item["project_id"])
            if key:
                history.setdefault(key, [])
                history[key].append(proposal_text(item["title"], item["benefit"], item["check"]))
    return history


def earlier_notes(
    db: Session, target: WatchTarget, snapshot: JournalSnapshot, message: PrivateHistoryMessage,
) -> list[PrivateHistoryMessage]:
    rows = db.scalars(select(TopicMessage).join(TopicFinding, (
        (TopicFinding.workspace_id == TopicMessage.workspace_id)
        & (TopicFinding.source_id == TopicMessage.source_id)
        & (TopicFinding.anchor_id == TopicMessage.message_id)
    )).where(
        TopicMessage.workspace_id == target.workspace_id, TopicMessage.source_id == target.source_id,
        TopicMessage.message_id < message.id, TopicFinding.reviewed_at.is_not(None),
    ).order_by(TopicMessage.message_id.desc()).limit(200))
    query = stems(message.body)
    candidates = []
    for row in rows:
        if row.message_id == message.reply_to:
            continue
        item = PrivateHistoryMessage.model_validate(row.body)
        score = len(query & stems(item.body[:800]))
        if score >= 2 and visible_history(PrivateHistory(items=[item]), target.scope, snapshot).items:
            candidates.append((score, item))
    return [item for _, item in sorted(candidates, key=lambda pair: -pair[0])[:3]]


def claim(db: Session, settings: Settings, source_id: UUID, recheck: int | None = None,
          *, deep_hosted: bool = False, local: bool = False, codex_limit: int = 0,
          review_publication: bool = False) -> Job | None:
    target = watch_target(db, settings, source_id)
    lock_watch(db, settings, target)
    row = watch_state(db, target)
    now = datetime.now(UTC)
    if row is None or not row.history_ready or (
        row.retry_after and row.retry_after > now
    ):
        return None
    review = db.scalar(select(TopicFinding).where(
        TopicFinding.workspace_id == target.workspace_id, TopicFinding.source_id == target.source_id,
        TopicFinding.reviewed_at.is_(None),
    ).limit(1))
    edition = None
    if review is not None:
        edition, content = latest_edition(db, review)
        rows = [db.get(TopicMessage, (target.workspace_id, source_id, key)) for key in content["message_ids"]]
        available = selected_messages(db, settings, target, [
            PrivateHistoryMessage.model_validate(item.body) for item in rows if item is not None
        ])
        if len(available) != len(rows):
            if row.analysis_state != "source_changed":
                row.analysis_state = "source_changed"
                db.commit()
            return None
        if recheck != review.anchor_id or content.get("entry_ids", [review.anchor_id])[-1] != row.analyzed_through:
            return None
        pending = db.get(TopicMessage, (target.workspace_id, source_id, recheck))
        if pending is None or (not pending.body.get("body", "").strip() and not deep_hosted):
            return None
    else:
        if recheck is not None or row.analyzed_through >= row.through_id:
            return None
        pending = db.scalar(select(TopicMessage).where(
            TopicMessage.workspace_id == target.workspace_id, TopicMessage.source_id == target.source_id,
            TopicMessage.message_id > row.analyzed_through, TopicMessage.message_id <= row.through_id,
        ).order_by(TopicMessage.message_id).limit(1))
    if pending is None:
        row.analyzed_through = row.through_id
        row.analysis_state = "idle"
        db.commit()
        return None
    message = PrivateHistoryMessage.model_validate(pending.body)
    anchor = message.id
    grouped = deep_hosted or local
    ocr = deep_hosted and not review_publication and topic_photos.enabled(source_id)
    context = archive_entry(db, target, anchor, row.through_id) if grouped else [message]
    ocr = ocr and any(item.photo_id != 0 for item in context)
    if message.reply_to:
        parent = db.get(TopicMessage, (target.workspace_id, source_id, message.reply_to))
        if parent is not None:
            context.insert(0, PrivateHistoryMessage.model_validate(parent.body))
    available = selected_messages(db, settings, target, context)
    if not any(item.id == anchor for item in available):
        row.analyzed_through = anchor
        db.commit()
        return None
    entry_ids = tuple(item.id for item in available if item.id >= anchor)
    if review is not None and entry_ids[-1] < row.analyzed_through:
        return None
    automatic = bool(codex_limit and review is None and all(os.getenv(k) == str(source_id) for k in (
        "SECOND_BRAIN_RELEVANCE_SOURCE", "SECOND_BRAIN_AUTO_ADVANCE_SOURCE")))
    if automatic:
        from second_brain.telegram.research_archive import already_analyzed

        batch = [m for m in context if m.id >= anchor]
        journal, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
        with journal.guard_epoch(snapshot.epoch):
            if (entry_ids == tuple(m.id for m in batch)
                    and already_analyzed(db, target, snapshot, batch, relevance.VERSION)):
                row.analyzed_through = entry_ids[-1]
                row.analysis_state = "idle"
                db.commit()
                return None
    if not review_publication and not ocr and not any(item.body.strip() for item in available if item.id in entry_ids):
        if review is not None:
            return None
        db.add(TopicFinding(
            workspace_id=target.workspace_id, source_id=source_id, anchor_id=anchor,
            body={"results": [], "message_ids": list(entry_ids), "entry_ids": list(entry_ids),
                  "conclusion": "В записи только вложение. Его можно открыть в Telegram."},
            reviewed_at=now if automatic else None, feedback=None,
        ))
        row.analyzed_through = entry_ids[-1]
        row.analysis_state = "idle" if automatic else "review"
        db.commit()
        return None
    available = [item for item in available if item.body.strip() or item.id in entry_ids]
    projects = project_context(db, target.workspace_id)
    if not projects:
        row.analysis_state = "no_projects"
        db.commit()
        return None
    if row.budget_day != now.date():
        row.budget_day, row.requests_today = now.date(), 0
    revisit: tuple[UUID, ...] = ()
    if (deep_hosted or local) and review is not None and os.environ.get("SECOND_BRAIN_RECHECK_SAME_PROJECTS") == "1":
        previous = {(r["project_id"], r["project_revision"]) for r in content["results"]}
        if codex_limit:
            _, current = checked_journal(db, settings.revocations, target.workspace_id)
            visible = library(db, target, current, {(str(p.id), p.revision) for p in projects})
            history = recall(visible)
            previous.update((str(p.id), p.revision) for p in projects
                            if any(anchor in s["anchors"] and not s["prior_revision"]
                                   and s["state"] in ("open", "uncertain", "prospective")
                                   for item in history.get(p.id, []) for s in item["scenarios"]))
        revisit = tuple(p.id for p in projects if (str(p.id), p.revision) in previous)
        if not revisit or len(revisit) != len(previous) or (not codex_limit and len(previous) > 2):
            return None
    reserve = 0 if local else 1
    codex_attempt = 0
    if deep_hosted:
        reserve = (len(revisit) or (1 + min(2, len(projects)))) + int(ocr)
    if codex_limit:
        needed = 1
        reserve = int(ocr)
        _, caps = preferences(db, target.workspace_id)
        if budget_reached(db, target.workspace_id, source_id, target.generation, anchor,
                          edition + 1 if edition is not None else 0, caps.call_budget, caps.token_budget):
            row.analysis_state = "research_budget"
            db.commit()
            return None
        if spent(db, target.workspace_id, now.date()) + needed > codex_limit:
            row.analysis_state = "limit"
            db.commit()
            return None
        receipts = db.execute(select(ResearchTurn, ResearchStep).outerjoin(ResearchStep).where(
            ResearchTurn.workspace_id == target.workspace_id, ResearchTurn.source_id == source_id,
            ResearchTurn.generation == target.generation, ResearchTurn.anchor_id == anchor,
            ResearchTurn.edition == (edition + 1 if edition is not None else 0),
        ).order_by(ResearchTurn.attempt.desc(), ResearchTurn.thread_id.desc())).all()
        if receipts:
            codex_attempt = receipts[0][0].attempt + 1
            unresolved = next((turn for turn, done in receipts if turn.attempt == codex_attempt - 1
                               and turn.project_id is not None and done is None), None)
            if unresolved and os.getenv("SECOND_BRAIN_RECOVER_CODEX_THREAD") != str(unresolved.thread_id):
                row.analysis_state = "codex_interrupted" if edition is None else "review"
                db.commit()
                return None
    if row.requests_today + reserve > DAILY_REQUESTS:
        row.analysis_state = "limit"
        db.commit()
        return None
    _, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
    prior = earlier_notes(db, target, snapshot, message)
    focus = len(available) - len(entry_ids) + 1
    request = replace(build_request(available, projects, focus_from=focus),
                      review_notes=latest_feedback(db, target, snapshot),
                      previous_notes=tuple(redacted(item.body)[:800] for item in prior))
    job = Job(target, row.reader_id, row.analyzed_through, anchor, tuple(item.id for item in available),
              request, now.date(), now + (timedelta(minutes=14) if deep_hosted or local else RETRY_DELAY),
              edition, tuple(item.id for item in prior), reserve, revisit, entry_ids,
              project_memory(db, target, snapshot, projects) if grouped else {}, ocr, snapshot.epoch,
              codex_limit, codex_attempt,
              fingerprint([m.model_dump(mode="json") for m in available]) if review_publication else "")
    row.requests_today += reserve
    row.research_progress = ({
        "phase": "publication", "lease": job.lease.astimezone(UTC).isoformat(), "epoch": job.epoch,
        "attempt": job.codex_attempt, "anchor": job.anchor, "projects": [],
        "edition": 0 if job.edition is None else job.edition + 1,
    } if review_publication else None)
    row.retry_after = job.lease
    row.analysis_state = "processing"
    db.commit()
    return job


def current_job(db: Session, settings: Settings, job: Job) -> tuple[TopicWatch, Journal, JournalSnapshot]:
    lock_watch(db, settings, job.target)
    row = watch_state(db, job.target)
    if row is None or row.reader_id != job.reader_id or row.analyzed_through != job.previous:
        raise SubmissionDenied("topic_watch_changed")
    if row.retry_after != job.lease or job.lease <= datetime.now(UTC) or row.analysis_state != "processing":
        raise SubmissionDenied("lease_changed")
    if job.edition is not None:
        review = db.get(TopicFinding, (job.target.workspace_id, job.target.source_id, job.anchor))
        if review is None or review.reviewed_at is not None or latest_edition(db, review)[0] != job.edition:
            raise SubmissionDenied("review_changed")
    keys = job.message_ids + job.prior_ids
    messages = [db.get(TopicMessage, (job.target.workspace_id, job.target.source_id, key)) for key in keys]
    journal, snapshot = checked_journal(db, settings.revocations, job.target.workspace_id)
    if job.publication_key and not topic_photos.media_enabled(job.target.source_id):
        raise SubmissionDenied("Publication scope changed")
    if job.ocr and not topic_photos.enabled(job.target.source_id):
        raise SubmissionDenied("Photo scope changed")
    if (job.memory or job.codex_limit) and snapshot.epoch != job.epoch:
        raise SubmissionDenied("archive_history_changed")
    available = visible_items([
        PrivateHistoryMessage.model_validate(message.body) for message in messages if message is not None
    ], job.target, snapshot)
    if tuple(item.id for item in available) != keys:
        raise SubmissionDenied("topic_messages_changed")
    if job.publication_key and job.publication_key != fingerprint([
        m.model_dump(mode="json") for m in available[:len(job.message_ids)]
    ]):
        raise SubmissionDenied("Publication snapshot changed")
    if job.reserved > 1 or job.revisit or job.codex_limit:
        db.execute(select(Project.id).where(
            Project.workspace_id == job.target.workspace_id,
            Project.id.in_([p.id for p in job.request.projects]),
        ).order_by(Project.id).with_for_update()).all()
    if project_context(db, job.target.workspace_id) != job.request.projects:
        raise SubmissionDenied("project_snapshots_changed")
    if latest_feedback(db, job.target, snapshot) != job.request.review_notes:
        raise SubmissionDenied("review_notes_changed")
    return row, journal, snapshot


def spent(db: Session, workspace_id: UUID, day: date) -> int:
    return db.scalar(select(func.count()).select_from(ResearchTurn).where(
        ResearchTurn.workspace_id == workspace_id, ResearchTurn.budget_day == day,
    )) or 0


def verified_results(
    request: AnalysisInput, output: AnalysisOutput, message_ids: tuple[int, ...],
    entry_ids: tuple[int, ...], sources: dict[UUID, str],
) -> list[dict]:
    approved: list[dict] = []
    snapshots = {project.id: project for project in request.projects}
    masked = redacted(request.source_text())
    if isinstance(output, TopicReviewOutput) and (
        "\0" in output.conclusion or set(NUMBERS.findall(output.conclusion))
        - set(NUMBERS.findall(masked))
    ):
        raise AnalysisInvalid("Unsupported conclusion")
    unsafe = False
    for proposal in output.proposals:
        single = output.model_copy(update={"proposals": [proposal]})
        if not safe_output(single):
            unsafe = True
            continue
        try:
            grounded, = verify_output(request, single)
        except ProtectedText:
            unsafe = True
            continue
        except AnalysisInvalid:
            continue
        if any(masked[f.start:f.end] != f.quote for f in grounded.fragments):
            unsafe = True
            continue
        if any(item["project_id"] == str(proposal.project_id) for item in approved):
            continue
        if not any(fragment.message_number and message_ids[fragment.message_number - 1] in entry_ids
                   for fragment in request.fragments
                   if any(q.fragment == fragment.number for q in proposal.evidence)):
            continue
        benefit = proposal.benefit
        if proposal.project_id in sources:
            benefit += f" Основания — {sources[proposal.project_id]}."
        approved.append({
            "project_id": str(proposal.project_id), "project_revision": proposal.project_revision,
            "project": snapshots[proposal.project_id].name, "title": proposal.title,
            "benefit": benefit, "check": proposal.check,
            "uncertainty": proposal.missing_evidence or proposal.uncertainty,
            "citations": [
                {"message_id": message_ids[fragment.message_number - 1], "quote": proof.quote,
                 **({"kind": ("linked_document" if isinstance(fragment.sample, publication.ReferenceLabel)
                              else "media_observation"), "sample": str(fragment.sample)}
                    if isinstance(fragment, publication.MediaFragment) else {})}
                for claim_quote, proof in zip(proposal.evidence, grounded.fragments, strict=True)
                for fragment in request.fragments
                if claim_quote.fragment == fragment.number and fragment.message_number is not None
            ],
        })
    if unsafe and not approved:
        raise AnalysisInvalid("Unsafe proposal text")
    return approved


def process_once(
    factory: sessionmaker[Session], settings: Settings, source_id: UUID, provider: OpenAIProvider | None,
    *, recheck: int | None = None, codex_limit: int = 0,
) -> bool:
    if provider is None and settings.codex_discovery is None:
        raise ValueError("Missing offline research configuration")
    if provider is not None and str(source_id) != os.environ.get("SECOND_BRAIN_TOPIC_HOSTED_SOURCE"):
        return False
    use_media = bool(codex_limit and topic_photos.media_enabled(source_id))
    if use_media and provider is not None:
        return False
    if codex_limit and (not 3 <= codex_limit <= 300 or settings.codex_discovery is None
                        or str(source_id) != os.getenv("SECOND_BRAIN_TOPIC_HOSTED_SOURCE")
                        or (not use_media and topic_photos.enabled(source_id) and provider is None)):
        return False
    deep_hosted = (provider is not None or bool(codex_limit)) and settings.codex_discovery is not None
    if deep_hosted and str(source_id) != os.environ.get("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE"):
        return False
    with factory() as db:
        claimed = claim(db, settings, source_id, recheck, deep_hosted=deep_hosted,
                        local=provider is None and not codex_limit, codex_limit=codex_limit,
                        review_publication=use_media)
    if claimed is None:
        return False
    job: Job = claimed

    adaptive = bool(codex_limit and os.getenv('SECOND_BRAIN_RELEVANCE_SOURCE') == str(source_id))
    automatic = adaptive and os.getenv('SECOND_BRAIN_AUTO_ADVANCE_SOURCE') == str(source_id) and recheck is None
    attempts = 0

    @contextmanager
    def codex_guard() -> Iterator[None]:
        with factory() as db:
            _, journal, snapshot = current_job(db, settings, job)
            with journal.guard_epoch(snapshot.epoch):
                if (datetime.now(UTC).date() != job.budget_day or any(os.getenv(k) != str(source_id)
                        for k in ("SECOND_BRAIN_TOPIC_HOSTED_SOURCE", "SECOND_BRAIN_PROJECT_RESEARCH_SOURCE"))):
                    raise SubmissionDenied("Codex scope changed")
                yield

    @contextmanager
    def codex_permit(project: UUID | None, thread_id: str) -> Iterator[None]:
        if not job.codex_limit or (project and not any(p.id == project for p in job.request.projects)):
            raise SubmissionDenied("Unexpected research project")
        with factory() as db:
            _, journal, snapshot = current_job(db, settings, job)
            with journal.guard_epoch(snapshot.epoch):
                db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": f"codex-turns:{job.target.workspace_id}"})
                now = datetime.now(UTC)
                if (any(os.getenv(k) != str(source_id) for k in (
                    "SECOND_BRAIN_TOPIC_HOSTED_SOURCE", "SECOND_BRAIN_PROJECT_RESEARCH_SOURCE",
                )) or now >= job.lease or now.date() != job.budget_day
                        or spent(db, job.target.workspace_id, job.budget_day) >= job.codex_limit):
                    raise SubmissionDenied("Codex scope or budget expired")
                _, limits = preferences(db, job.target.workspace_id)
                if budget_reached(db, job.target.workspace_id, source_id, job.target.generation,
                                  job.anchor, job.edition + 1 if job.edition is not None else 0,
                                  limits.call_budget, limits.token_budget):
                    raise ResearchBudgetExhausted("Research budget reached")
                db.add(ResearchTurn(
                    thread_id=UUID(thread_id), workspace_id=job.target.workspace_id, source_id=source_id,
                    generation=job.target.generation, anchor_id=job.anchor,
                    edition=job.edition + 1 if job.edition is not None else 0, project_id=project,
                    budget_day=job.budget_day, attempt=job.codex_attempt,
                ))
                db.commit()
        with codex_guard():
            yield

    def build_codex() -> CodexResearch:
        workspace = job.target.workspace_id
        with factory() as db:
            _, journal, snapshot = current_job(db, settings, job)
            with journal.guard_epoch(snapshot.epoch):
                _, prefs = preferences(db, workspace)
                decisions = recall(library(db, job.target, snapshot,
                                           {(str(p.id), p.revision) for p in job.request.projects}))
                signature = fingerprint([asdict(job.request), job.epoch, job.ocr, prefs.model_dump(exclude={"call_budget", "token_budget"}), job.revisit,
                                         {str(k): v for k, v in decisions.items()}])
                if adaptive:
                    signature = fingerprint([opportunities.VERSION, relevance.VERSION, signature])
                if job.publication_key:
                    signature = fingerprint([publication.PROFILE, job.publication_key, signature])
                steps = db.scalars(select(ResearchStep).join(ResearchTurn).where(
                    ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == source_id,
                    ResearchTurn.generation == job.target.generation, ResearchTurn.anchor_id == job.anchor,
                    ResearchTurn.edition == (job.edition + 1 if job.edition is not None else 0),
                    ResearchStep.fingerprint == signature,
                ).order_by(ResearchTurn.attempt))
                cached = {step.slot: step.body for step in steps}
                if cached and job.ocr:
                    transcripts.update({int(k): v for k, v in next(iter(cached.values()))["transcripts"].items()})

        def checkpoint(tid: str, slot: str, body: dict) -> None:
            with factory() as db:
                _, journal, current = current_job(db, settings, job)
                with journal.guard_epoch(current.epoch):
                    db.add(ResearchStep(thread_id=UUID(tid), fingerprint=signature, slot=slot,
                                        body={**body, "transcripts": transcripts}))
                    db.commit()

        def selection_ready(projects: list[dict]) -> None:
            if adaptive:
                return
            # Runs after resolving both fresh and restored candidates to confirmed project UUIDs.
            with factory() as db:
                row, journal, current = current_job(db, settings, job)
                with journal.guard_epoch(current.epoch):
                    row.research_progress = {
                        "lease": job.lease.astimezone(UTC).isoformat(), "epoch": job.epoch,
                        "attempt": job.codex_attempt, "anchor": job.anchor, "projects": projects,
                        "edition": 0 if job.edition is None else job.edition + 1,
                    }
                    db.commit()

        def before_turn() -> None:
            with factory() as db:
                current_job(db, settings, job)
                now = datetime.now(UTC)
                if now.date() != job.budget_day or spent(db, workspace, now.date()) >= job.codex_limit:
                    raise BudgetExhausted("Daily Codex limit")
                _, caps = preferences(db, workspace)
                if budget_reached(db, workspace, source_id, job.target.generation, job.anchor,
                                  job.edition + 1 if job.edition is not None else 0, caps.call_budget, caps.token_budget):
                    raise ResearchBudgetExhausted("Research budget reached")
                if job.lease - now < timedelta(seconds=505 if adaptive else 205):
                    raise SubmissionDenied("Resume in a fresh lease")

        return CodexResearch(codex_permit, codex_guard, preferences=prefs, decisions=decisions,
                             usage=recorder(factory),
                             cached=cached, checkpoint=checkpoint, before_turn=before_turn, selection_ready=selection_ready,
                             recheck=job.edition is not None, anchor=job.anchor,
                             adaptive=adaptive, transient=adaptive, hybrid=adaptive,
                             public_links=adaptive and os.getenv("SECOND_BRAIN_PUBLIC_LINKS_SOURCE") == str(source_id))

    @contextmanager
    def permit() -> Iterator[None]:
        nonlocal attempts
        if job.ocr and not topic_photos.enabled(source_id):
            raise SubmissionDenied("Photo scope changed")
        if deep_hosted and (str(source_id) != os.environ.get("SECOND_BRAIN_PROJECT_RESEARCH_SOURCE")
                            or attempts >= job.reserved or datetime.now(UTC).date() != job.budget_day):
            raise SubmissionDenied("Research scope or budget changed")
        if str(source_id) != os.environ.get("SECOND_BRAIN_TOPIC_HOSTED_SOURCE"):
            raise SubmissionDenied("Hosted source changed")
        with factory() as db:
            _, journal, snapshot = current_job(db, settings, job)
            with journal.guard_epoch(snapshot.epoch):
                now = datetime.now(UTC)
                if now >= job.lease or now.date() != job.budget_day or (
                    job.ocr and not topic_photos.enabled(source_id)
                ):
                    raise SubmissionDenied("Research scope or budget expired")
                attempts += 1
                try:
                    yield
                except SubmissionDenied:
                    attempts -= 1
                    raise

    try:
        transcripts: dict[int, str] = {}
        sources: dict[UUID, str] = {}
        codex = None
        practice_results: list[dict] | None = None
        if settings.codex_discovery is not None:
            with factory() as db:
                current_job(db, settings, job)
                originals = [PrivateHistoryMessage.model_validate(db.get_one(
                    TopicMessage, (job.target.workspace_id, source_id, key),
                ).body) for key in job.message_ids]
                links = {link.codex_id: link.project_id for link in db.scalars(
                    select(CodexProjectLink).where(CodexProjectLink.workspace_id == job.target.workspace_id)
                )}
            hosted = HostedResearch(provider, permit) if provider is not None else None
            codex = build_codex() if codex_limit else None
            media_unavailable = False
            if hosted and job.ocr and (not codex or not codex.cached):
                photos = topic_photos.fetch_photos(topic_photos.PhotoRequest(
                    source_id=source_id, generation=job.target.generation,
                    lease=job.lease, message_ids=list(job.entry_ids),
                ))
                media_unavailable = photos is None
                if media_unavailable and codex and job.codex_attempt:
                    raise SubmissionDenied("Media changed during Codex research")
                transcripts = topic_photos.recognize(hosted, photos or {})
            observations = None
            if codex and not media_unavailable and (job.publication_key or codex.hybrid):
                # Revalidate every message, including text-only items in mixed albums.
                assets = topic_assets.fetch_assets(topic_photos.PhotoRequest(
                    source_id=source_id, generation=job.target.generation,
                    lease=job.lease, message_ids=list(job.entry_ids),
                )) if job.publication_key else []
                codex.publication = publication.analyze(
                    settings.codex_discovery, codex, originals, job.entry_ids, assets,
                )
                observations = publication.evidence(codex.publication)
            if observations is not None or (hosted and job.ocr):
                replacement = build_request(originals, job.request.projects, focus_from=job.request.focus_from,
                                            transcripts=transcripts, observations=observations)
                job = replace(job, request=replace(job.request, fragments=replacement.fragments))
            drafts: list[ProposalDraft]
            if media_unavailable:
                conclusion, drafts = "Вложение изменилось или недоступно для разбора. Открой оригинал в Telegram.", []
            elif codex and codex.hybrid and codex.publication.get("mechanism"):
                conclusion, drafts = "Разбор по приёмам завершён.", []
                documents = codex.practice_inputs + [
                    {"path": note["label"], "text": note["finding"]}
                    for note in codex.publication["observations"] if note["message"] in job.entry_ids
                ]
                try:
                    actions = practices.extract(settings.codex_discovery, codex, documents)
                    practice_results = opportunities.run(settings.codex_discovery, codex, job.request, links,
                                                         actions, job.message_ids, job.entry_ids, job.revisit)
                except (OSError, ValueError, InvalidAssessment) as error:
                    raise ProviderUnavailable("Practice investigation unavailable") from error
            elif any(f.message_number and job.message_ids[f.message_number - 1] in job.entry_ids
                   for f in job.request.fragments):
                conclusion, drafts, sources = research(
                    settings.codex_discovery, job.request, links, hosted=hosted, revisit=job.revisit,
                    memory=job.memory, **({"codex": codex} if codex else {}),
                )
            else:
                conclusion, drafts = "В записи нет доступного текста. Вложение можно открыть в Telegram.", []
            output: AnalysisOutput = (PortfolioOutput if codex else TopicReviewOutput)(
                conclusion=conclusion, proposals=drafts)
        else:
            assert provider is not None
            output = provider.analyze(job.request, permit=permit).output
        approved = (practice_results if practice_results is not None else
                    verified_results(job.request, output, job.message_ids, job.entry_ids, sources))
        if settings.codex_discovery is not None and output.proposals and not approved:
            raise AnalysisInvalid("Ungrounded offline research")
        if adaptive and codex and settings.codex_discovery:
            if practice_results is None:
                relevance.decide(settings.codex_discovery, codex, approved, codex.publication or {
                    "post": redacted(job.request.source_text())[:8000]})
            relevance.revalidate(settings.codex_discovery, codex, links)
        with factory() as db:
            row, journal, snapshot = current_job(db, settings, job)
            with journal.guard_epoch(snapshot.epoch):
                conclusion = redacted(output.conclusion) if isinstance(output, TopicReviewOutput) else (
                    "Найдены применения для подтверждённых проектов." if approved
                    else "Прямого применения в текущих проектах не найдено."
                )
                body = {"results": approved, "message_ids": list(job.message_ids + job.prior_ids),
                        "entry_ids": list(job.entry_ids), "transcripts": {str(k): v for k, v in transcripts.items()},
                        "conclusion": conclusion}
                if codex_limit and codex:
                    if codex.publication:
                        body["publication"] = codex.publication
                    if adaptive:
                        body["policy"] = relevance.VERSION
                        body["auto_completed"] = automatic
                        visible = [r for r in approved if codex.investigations[r["project_id"]].get(
                            "relevance", {}).get("level") == "review"]
                        body["conclusion"] = ("Есть предложения для ревью." if visible else
                                              "Разбор завершён. Решений от вас не требуется.")
                        for info in codex.investigations.values():
                            info.pop("verification", None)
                            info.pop("project_outcomes", None)
                    if practice_results is not None:
                        body["ideas"] = opportunities.export(codex.ideas)
                    body["profiles"] = codex.preferences.model_dump()
                    body["investigations"] = codex.investigations
                    body["research_threads"] = {str(k): v for k, v in codex.threads.items()}
                if job.edition is None:
                    db.add(TopicFinding(
                        workspace_id=job.target.workspace_id, source_id=source_id, anchor_id=job.anchor,
                        body=body, reviewed_at=datetime.now(UTC) if automatic else None, feedback=None,
                    ))
                else:
                    db.add(TopicRecheck(
                        workspace_id=job.target.workspace_id, source_id=source_id, anchor_id=job.anchor,
                        edition=job.edition + 1, body=body,
                    ))
                row.research_progress = None
                row.analyzed_through = job.entry_ids[-1]
                row.analysis_state = "idle" if automatic else "review"
                row.retry_after = None
                if deep_hosted and row.budget_day == job.budget_day:
                    row.requests_today -= job.reserved - attempts
                db.commit()
        return True
    except (ProviderUnavailable, SubmissionDenied, AnalysisInvalid, JournalUnavailable) as error:
        logger.warning("Topic investigation failed (%s, %d submissions)", type(error).__name__, attempts)
        with factory() as db:
            lock_watch(db, settings, job.target)
            current = watch_state(db, job.target)
            if (current is not None and current.analyzed_through == job.previous
                    and current.retry_after == job.lease and current.analysis_state == "processing"):
                current.research_progress = None
                current.analysis_state = "retry" if job.edition is None else "review"
                if isinstance(error, ResearchBudgetExhausted):
                    current.analysis_state = "research_budget"
                    current.retry_after = None
                elif isinstance(error, BudgetExhausted):
                    current.analysis_state = "limit"
                    current.retry_after = None
                elif codex_limit and job.edition is None:
                    current.retry_after = datetime.now(UTC) + RETRY_DELAY
                if job.edition is not None:
                    current.retry_after = None
                if current.budget_day == job.budget_day:
                    if deep_hosted:
                        current.requests_today -= job.reserved - attempts
                    elif provider is not None and not attempts:
                        current.requests_today = max(0, current.requests_today - 1)
                db.commit()
        return False


def run_worker() -> None:
    source_id = configured_watch()
    if source_id is None:
        raise ValueError("An exact Telegram source must be configured")
    mode = os.environ.get("SECOND_BRAIN_TOPIC_RESEARCH", "off")
    if mode not in {"off", "local", "openai", "codex"}:
        raise ValueError("Unknown investigation mode")
    config = CodexDiscovery.from_env() if mode != "off" else None
    if mode != "off" and config is None:
        raise ValueError("Project discovery required")
    if mode in {"openai", "codex"} and any(os.environ.get(name) != str(source_id) for name in (
        "SECOND_BRAIN_TOPIC_HOSTED_SOURCE", "SECOND_BRAIN_PROJECT_RESEARCH_SOURCE",
    )):
        raise ValueError("Exact source authorization required for hosted research")
    limit = int(os.environ["SECOND_BRAIN_CODEX_DAILY_TURNS"]) if mode == "codex" else 0
    if mode == "codex" and not 3 <= limit <= 300:
        raise ValueError("Set an explicit Codex turn budget between 3 and 300")
    if limit and os.getenv("SECOND_BRAIN_TOPIC_MEDIA_SOURCE") and not topic_photos.media_enabled(source_id):
        raise ValueError("Media configuration does not match the watched source")
    codex_only = limit and (topic_photos.media_enabled(source_id) or not topic_photos.enabled(source_id))
    provider = None if mode == "local" or codex_only else TopicReviewProvider(
        os.environ["OPENAI_API_KEY"], os.environ["SECOND_BRAIN_TOPIC_ANALYSIS_MODEL"],
    )
    settings = replace(Settings.from_env(), codex_discovery=config)
    engine = create_engine(settings.database_url, hide_parameters=True, pool_pre_ping=True)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        if anchor := os.environ.get("SECOND_BRAIN_RECHECK_ANCHOR"):
            if not process_once(factory, settings, source_id, provider, recheck=int(anchor), codex_limit=limit):
                raise RuntimeError("Recheck unavailable")
            return
        from second_brain.telegram.research_return import check_returns

        due = 0.0
        while True:
            if limit and os.getenv("SECOND_BRAIN_RELEVANCE_SOURCE") == str(source_id) and time.monotonic() >= due:
                due = time.monotonic() + 300
                try:
                    check_returns(factory, settings, source_id, limit)
                except (CatalogError, HTTPException, JournalUnavailable, SQLAlchemyError, OSError,
                        ValueError, ProviderUnavailable, SubmissionDenied, TimeoutError) as error:
                    logger.warning("Deferred check paused (%s)", type(error).__name__)
            try:
                worked = process_once(factory, settings, source_id, provider, codex_limit=limit)
            except (CatalogError, HTTPException, JournalUnavailable, SQLAlchemyError, OSError) as error:
                logger.warning("Telegram topic analysis is temporarily unavailable (%s)", type(error).__name__)
                worked = False
            time.sleep(2 if worked else 15)
    finally:
        engine.dispose()


if __name__ == "__main__":
    run_worker()
