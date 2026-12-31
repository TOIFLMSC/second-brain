"""Owner-only status and findings for an opted-in private Telegram topic."""

from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.db import Db
from second_brain.projects import active_confirmed_snapshots
from second_brain.revoke import checked_journal, publication_deleted
from second_brain.settings import Settings
from second_brain.telegram.catalog import CatalogError, PrivateHistory, PrivateHistoryMessage
from second_brain.telegram.topic_blocks import visible_items
from second_brain.telegram.topic_watch import (
    configured_watch,
    lock_watch,
    watch_healthy,
    watch_state,
    watch_target,
)
from second_brain.telegram.topic_watch_models import TopicFinding, TopicMessage, latest_edition
from second_brain.telegram_catalog import visible_history

router = APIRouter(prefix="/telegram-topic-watch", tags=["sources"])


class TopicCitationView(BaseModel):
    kind: str | None = None
    sample: str | None = None
    message_id: int
    quote: str
    origin: str


class TopicFindingView(BaseModel):
    anchor_id: int
    project_id: UUID
    project_revision: int
    codex_thread_id: UUID | None = None
    project: str
    title: str
    benefit: str
    check: str
    uncertainty: str
    citations: list[TopicCitationView]


class TopicWatchView(BaseModel):
    state: str
    analysis_state: str | None = None
    checked_at: datetime | None = None
    received: bool = False
    total: int = 0
    done: int = 0
    current: "TopicReviewView | None" = None
    findings: list[TopicFindingView] = Field(default_factory=list)


class TopicSourceView(BaseModel):
    message_id: int
    origin: str
    body: str
    transcript: str | None


class TopicReviewView(BaseModel):
    publication: dict | None = None
    messages: list[TopicSourceView]
    edition: int
    anchor_id: int
    origin: str
    occurred_at: datetime
    forwarded: bool
    reply_origin: str | None
    body: str
    conclusion: str
    reviewed: bool
    feedback: str | None
    findings: list[TopicFindingView]


class TopicReviewAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edition: int = Field(default=0, ge=0)
    feedback: str = Field(max_length=2000, pattern=r"^[^\x00]*$")


@router.get("/{source_id}")
def topic_watch_report(
    source_id: UUID, db: Db, identity: OwnerIdentity, request: Request, response: Response,
) -> TopicWatchView:
    response.headers["Cache-Control"] = "no-store"
    if source_id != configured_watch():
        return TopicWatchView(state="disabled")
    settings = cast(Settings, request.app.state.settings)
    try:
        target = watch_target(db, settings, source_id)
        if target.workspace_id != identity.workspace_id:
            raise HTTPException(404, "Source unavailable")
        lock_watch(db, settings, target)
        watch = watch_state(db, target)
    except CatalogError:
        return TopicWatchView(state="unavailable")
    if watch is None:
        return TopicWatchView(state="waiting")
    workspace = target.workspace_id
    peer_id = int(target.scope.peer_id)
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    confirmed = {(str(row.project_id), row.revision) for row in active_confirmed_snapshots(db, workspace)}
    stored = db.scalars(select(TopicFinding).where(
        TopicFinding.workspace_id == workspace, TopicFinding.source_id == source_id,
    ).order_by(TopicFinding.anchor_id.desc()).limit(8)).all()
    current = None
    with journal.guard_epoch(snapshot.epoch):
        for result in stored:
            edition, content = latest_edition(db, result)
            messages = {}
            for key in content["message_ids"]:
                row = db.get(TopicMessage, (workspace, source_id, key))
                if row is None:
                    break
                message = PrivateHistoryMessage.model_validate(row.body)
                if publication_deleted(snapshot, "supergroup", peer_id, message.id, message.grouped_id):
                    break
                messages[key] = message
            else:
                findings = []
                for finding in content["results"]:
                    if content.get("policy"):
                        rank = content["investigations"][finding["project_id"]].get("relevance", {})
                        if rank.get("level") != "review":
                            continue
                        finding = {**finding, "title": rank["title"]}
                    if (finding["project_id"], finding["project_revision"]) not in confirmed:
                        continue
                    findings.append(TopicFindingView.model_validate({
                        **finding, "anchor_id": result.anchor_id,
                        "codex_thread_id": content.get("research_threads", {}).get(finding["project_id"]),
                        "citations": [
                            {**cite, "origin": messages[cite["message_id"]].origin}
                            for cite in finding["citations"]
                        ],
                    }))
                message = visible_history(PrivateHistory(items=[messages[result.anchor_id]]), target.scope, snapshot).items[0]
                current = TopicReviewView(
                    publication=content.get("publication"),
                    edition=edition,
                    anchor_id=result.anchor_id, origin=message.origin, occurred_at=message.occurred_at,
                    forwarded=message.forwarded, reply_origin=message.reply_origin,
                    body=message.body,
                    messages=[TopicSourceView(
                        message_id=key, origin=messages[key].origin, body=messages[key].body,
                        transcript=content.get("transcripts", {}).get(str(key)),
                    ) for key in content.get("entry_ids", [result.anchor_id])],
                    conclusion=content["conclusion"], reviewed=result.reviewed_at is not None,
                    feedback=result.feedback, findings=findings,
                )
                break
    totals = db.execute(select(
        func.count(), func.count().filter(TopicMessage.message_id <= watch.analyzed_through),
    ).where(TopicMessage.workspace_id == workspace, TopicMessage.source_id == source_id)).one()
    if not watch.history_ready:
        state = "indexing" if watch_healthy(watch, datetime.now(UTC)) else "waiting"
    else:
        state = ("complete" if watch.analyzed_through >= watch.through_id
                 and watch.analysis_state != "source_changed" and (current is None or current.reviewed) else "ready")
    analysis_state = ("queued" if watch.history_ready and watch.analysis_state == "idle"
                      and watch.analyzed_through < watch.through_id else watch.analysis_state)
    return TopicWatchView(
        state=state, analysis_state=analysis_state, checked_at=watch.checked_at,
        received=bool(totals[0]), total=totals[0], done=totals[1], current=current,
        findings=current.findings if current else [],
    )


@router.post("/{source_id}/{anchor_id}/review")
def review_topic_entry(
    source_id: UUID, anchor_id: int, body: TopicReviewAction, db: Db, identity: MutationIdentity,
    request: Request,
) -> dict[str, bool]:
    if source_id != configured_watch():
        raise HTTPException(404, "Source unavailable")
    settings = cast(Settings, request.app.state.settings)
    try:
        target = watch_target(db, settings, source_id)
        if target.workspace_id != identity.workspace_id:
            raise HTTPException(404, "Source unavailable")
        lock_watch(db, settings, target)
        row = watch_state(db, target)
    except CatalogError as error:
        raise HTTPException(error.status, error.detail()) from None
    result = db.get(TopicFinding, (identity.workspace_id, source_id, anchor_id), populate_existing=True)
    if row is None or result is None:
        raise HTTPException(404, "Review unavailable")
    journal, snapshot = checked_journal(db, settings.revocations, target.workspace_id)
    edition, content = latest_edition(db, result)
    if edition != body.edition or (row.analysis_state == "processing" and row.retry_after
                                   and row.retry_after > datetime.now(UTC)):
        raise HTTPException(409, "Review changed")
    entries = [db.get(TopicMessage, (target.workspace_id, source_id, key)) for key in content["message_ids"]]
    original = [
        PrivateHistoryMessage.model_validate(entry.body) for entry in entries if entry is not None
    ]
    if len(visible_items(original, target, snapshot)) != len(entries):
        raise HTTPException(409, "Review changed")
    feedback = body.feedback.strip() or None
    if result.reviewed_at is not None:
        if result.feedback == feedback:
            return {"reviewed": True}
        raise HTTPException(409, "Review already saved")
    if row.analyzed_through != content.get("entry_ids", [anchor_id])[-1]:
        raise HTTPException(409, "Review changed")
    result.reviewed_at = datetime.now(UTC)
    result.feedback = feedback
    row.analysis_state = "idle"
    row.retry_after = None
    with journal.guard_epoch(snapshot.epoch):
        db.commit()
    return {"reviewed": True}
