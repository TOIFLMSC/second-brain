"""Explicit owner actions. The separate, opt-in role never runs a local API."""
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from second_brain import (
    brief_feedback,
    brief_schedule,
    decisions,
    inbox,
    projects,
    research_api,
    rss_sources,
    sources,
)
from second_brain.capture_models import Capture, Source
from second_brain.decision_models import Proposal
from second_brain.policy import AccessMode, EvidenceRef
from second_brain.revoke import checked_journal
from second_brain.source_access import lock_source

from .reader import Reader
from .workspace import proposal_deadline, public_record, public_sources, unavailable


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(max_length=100)
    method: Literal["POST", "PUT"]
    body: dict[str, Any] | None = None
    code: str = Field(pattern=r"^[0-9]{6}$")


def execute(source: Reader, writer: Reader, action: Action, current: Callable[[], bool]) -> Any:
    if not source.read_only or writer.read_only or source.settings.revocations != writer.settings.revocations:
        raise unavailable()
    with source.transaction() as (_, owner, _), writer.transaction() as (db, identity, request):
        workspace = identity.workspace_id
        if owner.workspace_id != workspace:
            raise unavailable()
        journal, snapshot = checked_journal(db, writer.settings.revocations, workspace)
        path, method, body = action.path, action.method, action.body
        match = re.fullmatch(r"/projects/([0-9a-f-]{36})(?:/(archive|restore|confirm))?", path)
        pause = re.fullmatch(r"/(rss/sources|sources)/([a-f0-9-]{36})/pause", path)
        expiry = None
        result: Any
        # Local handlers commit their session. Join an external transaction so only
        # this boundary can commit after the final window and journal checks.
        connection = db.connection()
        if method == "POST" and path == "/brief/feedback":
            command = brief_feedback.FeedbackCommand.model_validate(body)
            feedback_scope = public_sources(db, workspace, snapshot)
            for key in sorted(feedback_scope):
                lock_source(db, workspace, key)
            idea = brief_feedback.lock_idea_project(db, workspace, command.draft.idea_id)
            expiry = proposal_deadline(db, snapshot, workspace, idea.id, command.draft.version)
            brief_feedback.lock_feedback(db, workspace)

            def check_feedback(until: datetime | None) -> None:
                nonlocal expiry
                if until is not None:
                    expiry = min(expiry, until) if expiry else until

            result = brief_feedback.record_feedback(
                command, db, workspace, snapshot, feedback_scope, idea, Response(), check_feedback,
            )
        elif method == "POST" and path == "/brief/feedback/undo":
            undo = brief_feedback.UndoCommand.model_validate(body)
            target = db.get(brief_feedback.BriefFeedback, (workspace, undo.receipt_id))
            if not target:
                raise unavailable()
            lock_source(db, workspace, target.source_id)
            expiry = proposal_deadline(db, snapshot, workspace, target.idea_id, target.version)
            result = brief_feedback.record_undo(undo, db, workspace, Response(), current)
        elif method == "POST" and path == "/research/settings":
            settings = research_api.Configure.model_validate(body)
            result = research_api.save_preferences(settings, db, workspace)
        elif method == "POST" and path == "/brief/schedule/actions":
            change = brief_schedule.ScheduleChange.model_validate(body)
            config = source.settings.personal_bot
            if config:
                from second_brain.telegram.bot import lock_bot
                lock_bot(db, workspace, config.bot_id)
            pairing = brief_schedule.current_pairing(db, workspace, config)
            brief_schedule.lock_schedule(db, workspace)
            result = brief_schedule.save_change(change, db, workspace, pairing, Response())
        elif method == "POST" and pause:
            source_id = UUID(pause[2])
            lock_source(db, workspace, source_id)
            if source_id not in public_sources(db, workspace, snapshot):
                raise unavailable()
            if pause[1] == "sources":
                prior = sources.source_view(db, workspace, snapshot, source_id)
                if prior.private_history or prior.mode == AccessMode.DENY:
                    raise unavailable()
                result = sources.pause_source(source_id, sources.PauseAction.model_validate(body), db, identity, request)
            else:
                row = rss_sources.get_row(db, workspace, source_id)
                now = datetime.now(UTC)
                change_rss = rss_sources.PauseInput.model_validate(body)
                if rss_sources.bound_mode(db, snapshot, row, now) == AccessMode.DENY:
                    raise unavailable()
                if row.generation != change_rss.generation:
                    raise HTTPException(409, {"code": "source_changed"})
                rss_sources.pause_feed(row, change_rss.paused, now)
                result = rss_sources.view_source(db, snapshot, row, now)
        elif method == "POST" and path == "/decisions":
            decline = decisions.DeclineRequest.model_validate(body)
            proposal = db.scalar(select(Proposal).where(
                Proposal.workspace_id == workspace, Proposal.id == decline.proposal_id,
            ))
            if not proposal:
                raise unavailable()
            result, _ = decisions.record_decline(db, writer.settings.revocations, workspace, decline)
            expiry = proposal_deadline(db, snapshot, workspace, proposal.idea_id, proposal.version)
        elif method == "POST" and path == "/inbox/captures":
            capture = inbox.ManualCapture.model_validate(body)
            inbox.lock_manual_request(db, workspace, capture.request_id)
            previous = db.get(inbox.ManualCaptureBinding, (workspace, capture.request_id))
            scope = inbox.manual_scope(db, writer.settings.revocations, workspace, previous)
            lock_source(db, workspace, scope.source_id)
            if not db.scalar(select(Source.id).where(
                Source.workspace_id == workspace, Source.id == scope.source_id,
                Source.is_public, Source.enabled, Source.kind == "manual",
            )):
                raise unavailable()
            result, _ = inbox.save_manual_capture(db, writer.settings.revocations, workspace, capture, scope)
            db.flush()
            revision = db.scalar(select(Capture.revision_id).where(
                Capture.workspace_id == workspace, Capture.source_id == scope.source_id,
                Capture.id == result.capture_id, Capture.policy_ref == scope.policy_ref,
            ))
            if not revision:
                raise unavailable()
            expiry = public_record(db, snapshot, EvidenceRef(scope, revision))
        elif method == "POST" and path == "/projects":
            result = projects.create_project(projects.ProjectDraft.model_validate(body), db, identity)
            projects.confirm_project(result.id, db, identity, Response())
            result = projects.ProjectView.model_validate(projects.lock_project(db, workspace, result.id))
        elif match and method == "PUT" and not match[2]:
            previous_project = projects.lock_project(db, workspace, UUID(match[1]))
            confirm = previous_project.draft_dirty or previous_project.confirmed_revision is None
            result = projects.edit_project(UUID(match[1]), projects.ProjectDraft.model_validate(body), db, identity)
            if confirm:
                projects.confirm_project(result.id, db, identity, Response())
                result = projects.ProjectView.model_validate(projects.lock_project(db, workspace, result.id))
        elif match and method == "POST" and body is None and match[2]:
            project_id = UUID(match[1])
            if match[2] == "confirm":
                result = projects.confirm_project(project_id, db, identity, Response())
            elif match[2] == "restore":
                result = projects.restore_project(project_id, db, identity)
            else:
                result = projects.archive_project(project_id, db, identity)
        else:
            raise unavailable()
        with journal.guard_epoch(snapshot.epoch):
            if not current() or expiry is not None and datetime.now(UTC) >= expiry:
                raise unavailable()
            db.commit()
            connection.commit()
        return jsonable_encoder(result)
