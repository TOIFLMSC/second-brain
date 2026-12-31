"""Scoped, local connector for assigned Dot review tasks."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain.auth import digest
from second_brain.db import Db, Owner, ProjectSnapshot
from second_brain.projects import active_confirmed_snapshots
from second_brain.research_api import confirmed, targets
from second_brain.research_library import (
    archived_events,
    dot_receipt,
    dot_revision,
    library,
    owner_view,
)
from second_brain.revoke import checked_journal
from second_brain.telegram.topic_watch_models import DotReview

router = APIRouter(prefix="/dot", tags=["dot"])
PENDING = {"open", "prospective", "uncertain", "deferred"}


def identity(request: Request, db: Db, authorization: Annotated[str | None, Header()] = None) -> UUID:
    expected = request.app.state.settings.dot_token_digest
    if (not expected or not authorization or not authorization.startswith("Bearer ")
            or not compare_digest(digest(authorization[7:]), expected)):
        raise HTTPException(401, "Dot connector authorization required")
    owner = db.get(Owner, 1)
    if owner is None:
        raise HTTPException(404, "Workspace unavailable")
    return owner.workspace_id


DotIdentity = Annotated[UUID, Depends(identity)]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: UUID
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    recommendation: Literal["review", "prospective", "defer", "decline", "keep", "duplicate"]
    explanation: str = Field(min_length=20, max_length=1600, pattern=r"^[^\x00]*$")
    next_step: str = Field(min_length=5, max_length=1000, pattern=r"^[^\x00]*$")
    expected_effect: str = Field(min_length=5, max_length=800, pattern=r"^[^\x00]*$")
    evidence: list[Annotated[str, Field(min_length=1, max_length=400, pattern=r"^[^\x00]*$")]] = Field(
        default_factory=list, max_length=10,
    )
    needs_codex: bool = False


def reviewed(db: Session, workspace: UUID, family: UUID, revision: str) -> DotReview | None:
    return db.get(DotReview, (workspace, family, revision))


@contextmanager
def groups(db: Session, request: Request, workspace: UUID, source: UUID | None = None,
           family: UUID | None = None) -> Iterator[tuple[list[dict], int, Sequence[ProjectSnapshot]]]:
    settings = request.app.state.settings
    watched = targets(db, settings, workspace, source)
    journal, snap = checked_journal(db, settings.revocations, workspace)
    with journal.guard_epoch(snap.epoch):
        passports = active_confirmed_snapshots(db, workspace)
        active = {(str(p.project_id), p.revision) for p in passports}
        archived = archived_events(settings.revocations, workspace)
        rows = owner_view([g for target in watched for g in library(
            db, target, snap, active, detail_id=str(family) if family else None, archived=archived,
        )])
        yield rows, snap.epoch, passports


def summary(group: dict, epoch: int) -> dict:
    effective = next(e for e in reversed(group["events"]) if not e["repeat"])
    return {k: group[k] for k in ("id", "source", "project_id", "project", "title", "state")} | {
        "revision": dot_revision(group, epoch), "date": effective["date"],
        "conclusion": effective["conclusion"], "result": effective["result"],
    }


@router.get("/reviews")
def list_reviews(db: Db, workspace: DotIdentity, request: Request, response: Response,
                 project: UUID | None = None, pending: bool = True,
                 page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=30)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with groups(db, request, workspace) as (rows, epoch, _):
        items = []
        existing = {(str(f), rev) for f, rev in db.execute(select(DotReview.family, DotReview.revision)
                                                          .where(DotReview.workspace_id == workspace))}
        for group in rows:
            if project and group["project_id"] != str(project):
                continue
            item = summary(group, epoch)
            if pending and (group["state"] not in PENDING or (group["id"], item["revision"]) in existing
                            or not item["result"]):
                continue
            items.append(item)
        items.sort(key=lambda item: (item["state"] != "open", item["date"], item["id"]))
        return {"items": items[(page - 1) * limit:page * limit], "total": len(items)}


@router.get("/reviews/{family}")
def get_review(family: UUID, source: UUID, revision: str, db: Db, workspace: DotIdentity,
               request: Request, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    with groups(db, request, workspace, source, family) as (rows, epoch, passports):
        group = next((row for row in rows if row["id"] == str(family)), None)
        if group is None:
            raise HTTPException(404, "Review unavailable")
        data = summary(group, epoch)
        if data["revision"] != revision:
            raise HTTPException(409, "Review changed; list again")
        current = next(e for e in reversed(group["events"]) if not e["repeat"])
        data.update({k: current.get(k) for k in ("brief", "priority", "relevance", "work", "scenario_reviews",
                                               "current_revision", "source_entries", "publication",
                                               "citations", "experiment", "thread")})
        data["project_revision"] = current["revision"]
        data["return_reason"] = group.get("return_reason")
        data["decisions"] = group["decisions"]
        project = next((p for p in passports if str(p.project_id) == group["project_id"]), None)
        if project:
            data["project_context"] = {"name": project.name, "question": project.question, "goal": project.goal,
                                       "constraints": project.constraints, "revision": project.revision}
        if record := reviewed(db, workspace, family, revision):
            data["dot_review"] = dot_receipt(record)
        return data


@router.post("/reviews/{family}")
def submit_review(family: UUID, body: Review, db: Db, workspace: DotIdentity, request: Request) -> dict:
    settings = request.app.state.settings
    watched = targets(db, settings, workspace, body.source)
    if not watched:
        raise HTTPException(404, "Review unavailable")
    journal, snap = checked_journal(db, settings.revocations, workspace)
    with journal.guard_epoch(snap.epoch):
        rows = owner_view(library(db, watched[0], snap, confirmed(db, workspace),
                                  archived=archived_events(settings.revocations, workspace)))
        group = next((row for row in rows if row["id"] == str(family)), None)
        if group is None:
            raise HTTPException(404, "Review unavailable")
        if dot_revision(group, snap.epoch) != body.revision:
            raise HTTPException(409, "Review changed; list again")
        value = body.model_dump(exclude={"source", "revision"})
        if existing := reviewed(db, workspace, family, body.revision):
            if existing.body != value:
                raise HTTPException(409, "A different review already exists")
            return dot_receipt(existing)
        if group["state"] not in PENDING or not summary(group, snap.epoch)["result"]:
            raise HTTPException(409, "Review is no longer pending")
        current = next(e for e in reversed(group["events"]) if not e["repeat"])
        record = DotReview(workspace_id=workspace, family=family, revision=body.revision,
                           source_id=body.source, anchor_id=current["anchor"], reviewed_at=datetime.now(UTC), body=value)
        db.add(record)
        db.commit()
        return dot_receipt(record)
