"""Run one explicitly approved joint analysis for an exact private batch version."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.budget import record_usage, reserve
from second_brain.analysis.extract import AnalysisInvalid, ProjectContext
from second_brain.analysis.provider import SubmissionDenied
from second_brain.pilot_approval import PilotSelection, PrivatePilotSourceScope
from second_brain.pilot_probe import PILOT_ERRORS, ProbeUnavailable
from second_brain.preflight import LocalPilot, recipient_ready
from second_brain.projects import active_confirmed_snapshots, lock_project, project_digest
from second_brain.retention_access import lock_retention_policy
from second_brain.revocation_journal import Journal
from second_brain.revoke import checked_journal
from second_brain.source_access import lock_source
from second_brain.telegram.batch_analysis_models import (
    BatchAnalysisAttempt,
    BatchAnalysisInput,
    BatchAnalysisResult,
)
from second_brain.telegram.batch_evidence import Evidence, analysis_members, build_evidence
from second_brain.telegram.batch_store import BatchScope, latest_versions, open_scope
from second_brain.telegram.bot import lock_bot

type AttemptKey = tuple[UUID, UUID, UUID, int, UUID, int]


@dataclass(frozen=True)
class Target:
    scope: BatchScope
    journal: Journal
    key: AttemptKey
    inputs: tuple[tuple[UUID, UUID], ...]
    evidence: Evidence


@dataclass(frozen=True)
class Outcome:
    state: str
    result_id: UUID | None
    repeated: bool = False


def load_target(db: Session, local: LocalPilot, batch_id: UUID, version: int) -> Target:
    approval, config = local.approval, local.settings.revocations
    budget = approval.hosted_budget
    selection, source_scope = approval.selection, approval.source_scope
    workspace, source_id = selection.workspace_id, selection.source_id
    if config is None or not isinstance(source_scope, PrivatePilotSourceScope):
        raise ProbeUnavailable("Batch analysis requires an approved private topic and a journal")
    if isinstance(selection, PilotSelection):
        lock_bot(db, workspace, selection.bot_id)
    lock_source(db, workspace, source_id)
    lock_retention_policy(db, workspace)
    lock_project(db, workspace, approval.project_id)
    journal, snapshot = checked_journal(db, config, workspace)
    scope = open_scope(db, workspace, source_id, snapshot)
    policy = snapshot.retention[-1] if snapshot.retention else None
    if (
        scope is None or (journal.journal_id, snapshot.epoch) != (local.identity.journal_id, local.identity.epoch)
        or local.identity.workspace_id != workspace or not approval.current(selection, journal.journal_id, scope.now)
        or isinstance(selection, PilotSelection) and not recipient_ready(db, selection, local.bot)
        or policy is None or (policy.version, policy.rules.digest) != (approval.retention_version, approval.retention_digest)
        or (local.provider.name, local.provider.model, local.runtime.daily_token_limit, local.runtime.hosted_sources)
        != (budget.provider, budget.model, budget.daily_token_limit, {source_id})
    ):
        raise ProbeUnavailable("Private batch analysis authority changed")
    grant = scope.grant
    if (
        grant.approval_digest != approval.digest or tuple(grant.message_ids) != approval.message_ids
        or (grant.policy_ref, grant.peer_id, grant.generation, scope.topic_id, grant.private_reader_id)
        != (selection.policy_ref, selection.peer_id, selection.generation, source_scope.topic_id, approval.reader_user_id)
        or (grant.project_id, grant.project_revision, grant.project_digest, grant.expires_at,
            grant.retention_version, grant.retention_digest)
        != (approval.project_id, approval.project_revision, approval.project_digest, approval.expires_at,
            approval.retention_version, approval.retention_digest)
    ):
        raise ProbeUnavailable("The approved batch scope changed")
    projects = active_confirmed_snapshots(db, workspace)
    if tuple((row.project_id, row.revision, project_digest(row)) for row in projects) != (
        (approval.project_id, approval.project_revision, approval.project_digest),
    ):
        raise ProbeUnavailable("The approved project snapshot changed")
    row = latest_versions(db, scope).get(batch_id)
    members = analysis_members(db, scope, row, current=True) if row is not None and row.version == version else None
    if not members:
        raise ProbeUnavailable("The exact batch version is no longer available for joint analysis")
    project = projects[0]
    context = ProjectContext(project.project_id, project.revision, project.name, project.question, project.goal,
                             tuple(project.constraints))
    key = workspace, source_id, batch_id, version, project.project_id, project.revision
    return Target(scope, journal, key, tuple((item.message.capture_id, item.message.revision_id) for item in members),
                  build_evidence(members, context))


def analyze_approved_batch(
    local: LocalPilot, factory: sessionmaker[Session], batch_id: UUID, version: int, require: Callable[[], None],
    *, authorize: Callable[[Session], None] | None = None, on_submission: Callable[[], None] | None = None,
) -> Outcome:
    approval = local.approval
    require()
    with factory.begin() as db:
        if authorize is not None:
            authorize(db)
        target = load_target(db, local, batch_id, version)
        existing = db.get(BatchAnalysisAttempt, target.key, with_for_update=True)
        if existing is not None and existing.state != "retryable":
            saved = db.get(BatchAnalysisResult, (*target.scope.key, existing.attempt_id)) if existing.state == "ready" else None
            if existing.state == "ready" and (saved is None or saved.retained_until <= target.scope.now):
                return Outcome("discarded", None, repeated=True)
            return Outcome(existing.state, saved.id if saved is not None else None, repeated=True)
        request = target.evidence.request
        reservation = reserve(
            db, target.key[0], datetime.now(UTC).date(), tokens=local.provider.estimate(request),
            limit=approval.hosted_budget.daily_token_limit, background=True,
        )
        if reservation is None:
            raise ProbeUnavailable("The pilot has insufficient token budget")
        attempt_id = uuid4()
        if existing is None:
            workspace, source_id, _, _, project_id, revision = target.key
            db.add(BatchAnalysisAttempt(
                workspace_id=workspace, source_id=source_id, batch_id=batch_id, version=version,
                project_id=project_id, project_revision=revision, approval_digest=approval.digest,
                attempt_id=attempt_id, state="unknown",
            ))
        else:
            existing.attempt_id, existing.approval_digest, existing.state = attempt_id, approval.digest, "unknown"

    def active_attempt(db: Session) -> BatchAnalysisAttempt | None:
        attempt = db.get(BatchAnalysisAttempt, target.key, with_for_update=True)
        if attempt is None or (attempt.attempt_id, attempt.approval_digest, attempt.state) != (attempt_id, approval.digest, "unknown"):
            return None
        return attempt

    def check_target(db: Session) -> Target:
        if authorize is not None:
            authorize(db)
        current = load_target(db, local, batch_id, version)
        if current.key != target.key or current.inputs != target.inputs or current.evidence != target.evidence:
            raise ProbeUnavailable("The selected batch changed during analysis")
        return current

    def check_deadline(db: Session, current: Target) -> None:
        if authorize is not None:
            authorize(db)
        if datetime.now(UTC) >= current.scope.read_until:
            raise ProbeUnavailable("The private batch expired during analysis")

    @contextmanager
    def permit() -> Iterator[None]:
        with ExitStack() as stack:
            try:
                require()
                db = stack.enter_context(factory.begin())
                current = check_target(db)
                stack.enter_context(current.journal.guard_epoch(current.scope.snapshot.epoch))
                require()
                current = check_target(db)
                if active_attempt(db) is None or datetime.now(UTC).date() != reservation.day:
                    raise ProbeUnavailable("The analysis attempt or token reservation changed")
                check_deadline(db, current)
                if on_submission is not None:
                    on_submission()
            except PILOT_ERRORS:
                raise SubmissionDenied("batch_approval_changed") from None
            yield

    def finish(state: str, tokens: int | None = None) -> None:
        with factory.begin() as db:
            attempt = active_attempt(db)
            if attempt is not None:
                if tokens is not None:
                    record_usage(db, reservation, tokens)
                attempt.state = state

    try:
        result = local.provider.analyze(request, permit=permit)
    except SubmissionDenied:
        finish("retryable", 0)
        raise
    except AnalysisInvalid:
        finish("discarded")
        raise

    if result.used_tokens is not None:
        with factory.begin() as db:
            if active_attempt(db) is not None:
                record_usage(db, reservation, result.used_tokens)
    try:
        finding = target.evidence.ground(result.output)
        require()
        with ExitStack() as guard, factory.begin() as db:
            current = check_target(db)
            attempt = active_attempt(db)
            if attempt is None:
                raise ProbeUnavailable("The analysis attempt changed before saving")
            guard.enter_context(current.journal.guard_epoch(current.scope.snapshot.epoch))
            require()
            current = check_target(db)
            if finding is None:
                attempt.state = "empty"
                db.flush()
                check_deadline(db, current)
                return Outcome("empty", None)
            workspace, source_id, _, _, project_id, revision = current.key
            db.add(BatchAnalysisResult(
                workspace_id=workspace, source_id=source_id, id=attempt_id, batch_id=batch_id, version=version,
                project_id=project_id, project_revision=revision, created_at=current.scope.now,
                retained_until=current.scope.read_until, model=result.model, body=finding.model_dump(mode="json"),
            ))
            db.flush()
            db.add_all(BatchAnalysisInput(workspace_id=workspace, source_id=source_id, result_id=attempt_id, capture_id=capture)
                       for capture, _ in current.inputs)
            attempt.state = "ready"
            db.flush()
            check_deadline(db, current)
            return Outcome("ready", attempt_id)
    except PILOT_ERRORS:
        finish("discarded")
        raise
