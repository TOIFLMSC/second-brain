"""Analyze one exact Telegram pilot edition with the approved project."""

import argparse
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import and_, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from second_brain.analysis.budget import record_usage, reserve
from second_brain.analysis.extract import (
    AnalysisInput,
    AnalysisInvalid,
    ProjectContext,
    safe_output,
    source_fragments,
    verify_output,
)
from second_brain.analysis.processor import store_grounded
from second_brain.analysis.provider import SubmissionDenied
from second_brain.analysis.redaction import redacted
from second_brain.capture_models import Capture, Document, PilotSourceGrant, Revision
from second_brain.decision_models import PilotAnalysisAttempt
from second_brain.pilot_endpoint_proof import EndpointCredentials
from second_brain.pilot_import import require_endpoint
from second_brain.pilot_probe import (
    PILOT_ERRORS,
    ProbeInputs,
    ProbeUnavailable,
    configure_pilot_logging,
    locked_pilot_connection,
)
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef, admit
from second_brain.preflight import LocalPilot, inspect_local_pilot, recipient_ready
from second_brain.projects import active_confirmed_snapshots, lock_project, project_digest
from second_brain.proposal_store import current_evidence
from second_brain.retention_access import lock_retention_policy
from second_brain.retention_policy import RemovalKey
from second_brain.revocation_journal import Journal, JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available, publication_deleted
from second_brain.source_access import PilotIntake, load_telegram_intake_grant, lock_source
from second_brain.telegram.batch_analysis import analyze_approved_batch
from second_brain.telegram.bot import lock_bot

type AttemptKey = tuple[UUID, UUID, UUID, str, int, UUID, int]


@dataclass(frozen=True)
class AnalysisTarget:
    revision: Revision
    key: AttemptKey
    request: AnalysisInput
    journal: Journal
    snapshot: JournalSnapshot


@dataclass(frozen=True)
class AnalysisOutcome:
    state: str
    proposal_id: UUID | None
    repeated: bool = False


def load_target(db: Session, local: LocalPilot, message_id: int) -> AnalysisTarget:
    approval, config = local.approval, local.settings.revocations
    selection = local.delivery_selection
    workspace, source = selection.workspace_id, selection.source_id
    if config is None or message_id not in approval.message_ids:
        raise ProbeUnavailable("The message is outside the approved pilot")
    lock_bot(db, workspace, selection.bot_id)
    lock_source(db, workspace, source)
    lock_retention_policy(db, workspace)
    lock_project(db, workspace, approval.project_id)
    journal, snapshot = checked_journal(db, config, workspace)
    now = datetime.now(UTC)
    retained = snapshot.retention[-1] if snapshot.retention else None
    pilot = db.get(PilotSourceGrant, (workspace, source), populate_existing=True)
    scope = CaptureScope(workspace, source, selection.policy_ref)
    grant = load_telegram_intake_grant(
        db, scope, pilot=PilotIntake(message_id, approval.digest), project_id=approval.project_id,
    )
    if (
        snapshot.epoch != local.identity.epoch or not approval.current(selection, journal.journal_id, now)
        or not recipient_ready(db, selection, local.bot)
        or retained is None or (retained.version, retained.rules.digest) != (approval.retention_version, approval.retention_digest)
        or pilot is None or (
            pilot.project_revision, pilot.project_digest, pilot.expires_at, pilot.retention_version, pilot.retention_digest,
        ) != (
            approval.project_revision, approval.project_digest, approval.expires_at,
            approval.retention_version, approval.retention_digest,
        )
        or admit(scope, AccessMode.ANALYZE, grant, now=now).denied
        or publication_deleted(snapshot, approval.source_scope.peer_kind, selection.peer_id, message_id)
    ):
        raise ProbeUnavailable("Pilot authority changed")

    projects = active_confirmed_snapshots(db, workspace)
    if tuple((row.project_id, row.revision, project_digest(row)) for row in projects) != (
        (approval.project_id, approval.project_revision, approval.project_digest),
    ):
        raise ProbeUnavailable("The approved project snapshot changed")
    project = projects[0]
    external_key = f"telegram:{message_id}"
    revision = db.scalar(select(Revision).join(Document, and_(
        Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id,
        Document.id == Revision.document_id,
    )).where(
        Revision.workspace_id == workspace, Revision.source_id == source, Document.external_key == external_key,
        Revision.policy_ref == selection.policy_ref, Revision.local_only,
        select(Capture.id).where(
            Capture.workspace_id == Revision.workspace_id, Capture.source_id == Revision.source_id,
            Capture.revision_id == Revision.id, Capture.project_id == approval.project_id,
        ).correlate(Revision).exists(),
    ).order_by(Revision.source_order.desc()).limit(1))
    if revision is None or revision.body is None or revision.origin != f"https://t.me/{approval.source_scope.username}/{message_id}":
        raise ProbeUnavailable("Import the approved post before analyzing it")
    edition = RemovalKey.for_value(source, "edition", external_key, revision.source_order)
    if (
        edition in snapshot.removed
        or any(snapshot.removal_bounds.get((source, kind, edition.digest), -1) > revision.source_order
               for kind in ("edition", "observation"))
        or not current_evidence(db, workspace, source, revision.id, exact=True)
        or not evidence_available(db, snapshot, [EvidenceRef(scope, revision.id)], AccessMode.ANALYZE,
                                  now=datetime.now(UTC), use="derived")
    ):
        raise ProbeUnavailable("The selected edition is no longer available for analysis")
    key: AttemptKey = (workspace, source, selection.policy_ref, edition.digest, revision.source_order,
                       project.project_id, project.revision)
    context = ProjectContext(project.project_id, project.revision, project.name, project.question, project.goal,
                             tuple(project.constraints))
    request = AnalysisInput("https://example.invalid", source_fragments(revision.body), (context,))
    masked = redacted(request.source_text())
    request = replace(request, fragments=tuple(replace(
        fragment, masked_text=masked[fragment.start:fragment.start + len(fragment.text)],
    ) for fragment in request.fragments))
    return AnalysisTarget(revision, key, request, journal, snapshot)


def analyze_approved_post(
    local: LocalPilot, factory: sessionmaker[Session], message_id: int, require: Callable[[], None],
) -> AnalysisOutcome:
    approval = local.approval
    require()
    with factory.begin() as db:
        target = load_target(db, local, message_id)
        attempt = db.get(PilotAnalysisAttempt, target.key, with_for_update=True)
        if attempt is not None and (attempt.approval_digest != approval.digest or attempt.state != "retryable"):
            return AnalysisOutcome(attempt.state, attempt.proposal_id, repeated=True)
        request, key, revision_id = target.request, target.key, target.revision.id
        reservation = reserve(
            db, approval.selection.workspace_id, datetime.now(UTC).date(), tokens=local.provider.estimate(request),
            limit=approval.hosted_budget.daily_token_limit, background=True,
        )
        if reservation is None:
            raise ProbeUnavailable("The pilot has insufficient token budget")
        attempt_id = uuid4()
        if attempt is None:
            db.add(PilotAnalysisAttempt(
                workspace_id=key[0], source_id=key[1], policy_ref=key[2], document_digest=key[3], source_order=key[4],
                project_id=key[5], project_revision=key[6], approval_digest=approval.digest,
                attempt_id=attempt_id, state="unknown",
            ))
        else:
            attempt.attempt_id, attempt.state = attempt_id, "unknown"

    def checked_target(db: Session) -> tuple[AnalysisTarget, PilotAnalysisAttempt]:
        current = load_target(db, local, message_id)
        attempt = db.get(PilotAnalysisAttempt, key, with_for_update=True)
        if (
            current.key != key or current.revision.id != revision_id or current.request != request
            or attempt is None or attempt.attempt_id != attempt_id or attempt.state != "unknown"
            or attempt.approval_digest != approval.digest
        ):
            raise ProbeUnavailable("The selected analysis attempt changed")
        return current, attempt

    @contextmanager
    def permit() -> Iterator[None]:
        with ExitStack() as stack:
            try:
                require()
                db = stack.enter_context(factory.begin())
                current, _ = checked_target(db)
                stack.enter_context(current.journal.guard_epoch(current.snapshot.epoch))
                require()
                checked_target(db)
                if datetime.now(UTC).date() != reservation.day:
                    raise ProbeUnavailable("The token reservation expired")
            except PILOT_ERRORS:
                raise SubmissionDenied("pilot_approval_changed") from None
            yield

    try:
        result = local.provider.analyze(request, permit=permit)
    except SubmissionDenied:
        with factory.begin() as db:
            attempt = db.get(PilotAnalysisAttempt, key, with_for_update=True)
            if attempt is not None and attempt.attempt_id == attempt_id and attempt.state == "unknown":
                record_usage(db, reservation, 0)
                attempt.state = "retryable"
        raise
    if result.used_tokens is not None:
        with factory.begin() as db:
            record_usage(db, reservation, result.used_tokens)
    try:
        if not safe_output(result.output):
            raise AnalysisInvalid("The pilot response contains a protected value or link")
        grounded = verify_output(request, result.output)
    except AnalysisInvalid:
        with factory.begin() as db:
            attempt = db.get(PilotAnalysisAttempt, key, with_for_update=True)
            if attempt is not None and attempt.attempt_id == attempt_id and attempt.state == "unknown":
                attempt.state = "discarded"
        raise

    require()
    with ExitStack() as guard, factory.begin() as db:
        current, attempt = checked_target(db)
        config = local.settings.revocations
        if config is None:
            raise ProbeUnavailable("The pilot requires a revocation journal")
        proposals = store_grounded(db, current.revision, grounded, local.provider.name, result, request, config, {})
        if proposals:
            attempt.proposal_id, attempt.state = proposals[0].id, "published"
        else:
            attempt.state = "discarded" if grounded else "empty"
        db.flush()
        guard.enter_context(current.journal.guard_epoch(current.snapshot.epoch))
        require()
        checked_target_before_commit(db, local, current, message_id)
        return AnalysisOutcome(attempt.state, attempt.proposal_id)


def checked_target_before_commit(db: Session, local: LocalPilot, expected: AnalysisTarget, message_id: int) -> None:
    current = load_target(db, local, message_id)
    if current.key != expected.key or current.revision.id != expected.revision.id or current.request != expected.request:
        raise ProbeUnavailable("The selected edition changed before publishing")


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicitly analyze one approved pilot post or private batch", allow_abbrev=False)
    parser.add_argument("--confirm-network-analysis", action="store_true", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--message-id", type=int)
    target.add_argument("--batch-id", type=UUID)
    parser.add_argument("--version", type=int)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--restore-proof", type=Path, required=True)
    parser.add_argument("--backup-key-file", type=Path, required=True)
    parser.add_argument("--endpoint-proof", type=Path, required=True)
    args = parser.parse_args()
    if args.batch_id is not None and (args.version is None or not 1 <= args.version <= 2**31 - 1):
        parser.error("--batch-id requires a positive --version")
    if args.message_id is not None and args.version is not None:
        parser.error("--version applies only to --batch-id")
    configure_pilot_logging()
    try:
        inputs = ProbeInputs(args.selection, args.approval, args.backup, args.restore_proof, args.backup_key_file)
        _, local = inspect_local_pilot(inputs.selection, inputs.backup, inputs.restore_proof, inputs.backup_key, inputs.approval)
        if local is None or args.message_id is not None and args.message_id not in local.approval.message_ids:
            raise ProbeUnavailable("Complete the local preflight and select an approved target")
        credentials = EndpointCredentials.from_env(local.bot, local.bot_credential, local.approval)
        engine = create_engine(
            local.settings.database_url, hide_parameters=True, connect_args={"passfile": os.devnull, "connect_timeout": 4},
        )
        try:
            with locked_pilot_connection(engine, local.identity.workspace_id) as verify_connection:
                def require() -> None:
                    require_endpoint(local, credentials, inputs, args.endpoint_proof)
                    verify_connection()

                factory = sessionmaker(engine)
                if args.batch_id is not None:
                    batch = analyze_approved_batch(local, factory, args.batch_id, args.version, require)
                    state, object_id, label = batch.state, batch.result_id, "Batch result"
                else:
                    post = analyze_approved_post(local, factory, args.message_id, require)
                    state, object_id, label = post.state, post.proposal_id, "Proposal"
        finally:
            engine.dispose()
    except PILOT_ERRORS:
        parser.exit(1, "Pilot analysis failed. Check local readiness and the recorded attempt before retrying.\n")
    print(f"Pilot analysis state: {state}.")
    if object_id is not None:
        print(f"{label}: {object_id}")


if __name__ == "__main__":
    main()
