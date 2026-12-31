"""Owner-only research reader. No endpoint here can claim a message or advance a topic."""
from collections import defaultdict
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from second_brain.auth import MutationIdentity, OwnerIdentity, lock_owner_session
from second_brain.codex_usage import summarize
from second_brain.db import Db
from second_brain.projects import active_confirmed_snapshots
from second_brain.research_board import board
from second_brain.research_library import (
    Preferences,
    archived_events,
    dot_receipt,
    dot_revision,
    library,
    owner_view,
    preferences,
)
from second_brain.revoke import checked_journal
from second_brain.settings import Settings
from second_brain.sources import binding_for
from second_brain.telegram.catalog import CatalogError, PrivateHistoryMessage
from second_brain.telegram.research_media import AttachmentRequest, proxy
from second_brain.telegram.topic_blocks import visible_items
from second_brain.telegram.topic_watch import WatchTarget, lock_watch, watch_state, watch_target
from second_brain.telegram.topic_watch_models import (
    DotReview,
    ManualFinding,
    ResearchDecision,
    ResearchPreference,
    ResearchStep,
    ResearchTurn,
    TopicFinding,
    TopicMessage,
    TopicRecheck,
    TopicWatch,
)

router = APIRouter(prefix="/research", tags=["research"])


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, strict=True)


class Configure(Change):
    settings: Preferences


class Decide(Change):
    source: UUID
    anchor: int
    edition: int
    state: Literal["open", "accepted", "deferred", "declined", "implemented", "uncertain", "prospective"]
    reason: str = Field(default="", max_length=1000, pattern=r"^[^\x00]*$")
    return_condition: str = Field(default="", max_length=1000, pattern=r"^[^\x00]*$")


def targets(db: Session, settings: Settings, workspace: UUID, source: UUID | None = None) -> list[WatchTarget]:
    result = []
    for key in db.scalars(select(TopicWatch.source_id).where(TopicWatch.workspace_id == workspace)
                          .order_by(TopicWatch.source_id)):
        if source and source != key:
            continue
        try:
            target = watch_target(db, settings, key)
            if target.workspace_id == workspace:
                lock_watch(db, settings, target)
                if watch_state(db, target):
                    result.append(target)
        except CatalogError:
            continue
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    return result


def confirmed(db: Session, workspace: UUID) -> set[tuple[str, int]]:
    return {(str(p.project_id), p.revision) for p in active_confirmed_snapshots(db, workspace)}


def matches(group: dict, search: str) -> bool:
    query = search.strip()
    if query.startswith("№") and query[1:].strip().isdecimal():
        number = int(query[1:].strip())
        return any(number in e["entry_ids"] for e in group["events"])
    fields = [group["project"], group["title"]]
    for event in group["events"]:
        result = event["result"] or {}
        fields.extend([event["conclusion"], result.get("benefit", ""), result.get("check", "")])
    return search.strip().casefold() in " ".join(fields).casefold()


@router.get("")
def index(db: Db, identity: OwnerIdentity, request: Request, response: Response,
          id: UUID | None = None, project: UUID | None = None, state: str = "", kind: str = "",
          q: str = Query("", max_length=160), page: int = Query(1, ge=1, le=100000),
          kanban: bool = False) -> dict:
    response.headers["Cache-Control"] = "no-store"
    workspace, settings = identity.workspace_id, request.app.state.settings
    watched = targets(db, settings, workspace)
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        passports = active_confirmed_snapshots(db, workspace)
        active = {(str(p.project_id), p.revision) for p in passports}
        archive = archived_events(settings.revocations, workspace)
        remote = db.info.get("remote_owner")
        groups = []
        for target in watched:
            rows = library(db, target, snapshot, active, detail_id=str(id) if id else None, archived=archive)
            if remote:
                rows = [g for g in rows if remote.allowed(g)]
                for group in rows:
                    for event in group["events"]:
                        del event["_messages"]
                        if thread := event.get("thread"):
                            try:
                                event["thread"] = str(UUID(thread))
                            except (ValueError, TypeError, AttributeError):
                                event["thread"] = None
            groups.extend(owner_view(rows))
        groups.sort(key=lambda g: g["events"][-1]["date"], reverse=True)
        projects = {g["project_id"]: g["project"] for g in groups}
        selected = [g for g in groups if (not project or g["project_id"] == str(project))
                    and (not kind or g["kind"] == kind)
                    and (not state or g["state"] == state) and matches(g, q)]
        rows = selected[(page-1)*30:page*30]
        detail = next((g for g in groups if g["id"] == str(id)), None) if id else None if kanban else next(iter(rows), None)
        if id and detail is None:
            raise HTTPException(404, "Research unavailable")
        if id and detail:
            binding = binding_for(db, workspace, UUID(detail["source"]))
            detail["chat"] = {"name": binding.display_name or binding.username or "Telegram",
                              "topic": binding.topic_id}
            dot_review = db.get(DotReview, (workspace, id, dot_revision(detail, snapshot.epoch)))
            if dot_review is not None:
                detail["dot_review"] = dot_receipt(dot_review)
        if kanban:
            return board(db, watched, snapshot, active, {str(p.project_id): p.name for p in passports},
                         groups, selected, detail, page)
        return {
            "items": [{k: g[k] for k in ("id", "project", "title", "state")} | {
                "count": len(g["events"]), "date": g["events"][-1]["date"],
                "kind": g["kind"],
            } for g in rows],
            "projects": projects, "total": len(selected), "detail": detail,
            "states": sorted({row.analysis_state for t in watched if (row := watch_state(db, t))}),
        }



def recommendation_count(body: dict | None) -> int | None:
    if body is None:
        return None
    if "ideas" in body:
        return sum(bool(i["result"]) and (i["info"].get("prospective", False)
                   or i["info"].get("relevance", {}).get("level") == "review") for i in body["ideas"])
    return sum(body.get("investigations", {}).get(r["project_id"], {}).get(
        "relevance", {}).get("level", "review") == "review" for r in body.get("results", []))


@router.get("/usage")
def usage(db: Db, identity: OwnerIdentity, request: Request, response: Response,
          source: UUID | None = None, anchor: int | None = Query(None, gt=0),
          page: int = Query(1, ge=1, le=100000)) -> dict:
    """Raw research editions are independent of card numbering and owner decisions."""
    response.headers["Cache-Control"] = "no-store"
    workspace, settings = identity.workspace_id, request.app.state.settings
    watched = targets(db, settings, workspace, source)
    journal, snap = checked_journal(db, settings.revocations, workspace)
    runs: list[tuple] = []
    with journal.guard_epoch(snap.epoch):
        for target in watched:
            scope = [ResearchTurn.workspace_id == workspace, ResearchTurn.source_id == target.source_id,
                     ResearchTurn.generation == target.generation]
            if anchor is not None:
                scope.append(ResearchTurn.anchor_id == anchor)
            groups = defaultdict(list)
            for row in db.scalars(select(ResearchTurn).where(*scope)):
                groups[(row.anchor_id, row.edition, (row.usage or {}).get("run_id"))].append(row)
            ids = {k[0] for k in groups}
            if not ids:
                continue
            messages = [PrivateHistoryMessage.model_validate(m) for m in db.scalars(select(TopicMessage.body).where(
                TopicMessage.workspace_id == workspace, TopicMessage.source_id == target.source_id,
                TopicMessage.message_id.in_(ids)))]
            visible = {m.id for m in visible_items(messages, target, snap)}
            binding = binding_for(db, workspace, target.source_id)
            name = binding.display_name or binding.username or "Telegram"
            for (number, edition, run_id), turns in groups.items():
                if number in visible:
                    runs.append((max(r.budget_day for r in turns), target, number, edition, run_id, name, turns))
        runs.sort(key=lambda r: (r[0], max((t.usage or {}).get("started", "") for t in r[-1]),
                                 r[2], r[3]), reverse=True)
        items = []
        for day, target, number, edition, run_id, name, turns in runs[(page-1)*30:page*30]:
            body = None
            if edition == 0:
                found = db.get(TopicFinding, (workspace, target.source_id, number))
                body = found.body if found else None
            elif edition > 0:
                recheck = db.get(TopicRecheck, (workspace, target.source_id, number, edition))
                body = recheck.body if recheck else None
            elif edition == -1:
                manual = db.get(ManualFinding, (workspace, target.source_id, number))
                body = manual.body if manual else None
            if edition < 0 and edition != -70 and body is None:
                body = db.scalar(select(ResearchStep.body).where(
                    ResearchStep.thread_id.in_([t.thread_id for t in turns]),
                    ResearchStep.slot.in_(("benchmark-complete", "memory-seed"))))
                if body and (body.get("epoch") != snap.epoch or not body.get("saved")):
                    body = None
            if body:
                ids = set(body.get("message_ids", []))
                stored = db.scalars(select(TopicMessage.body).where(
                    TopicMessage.workspace_id == workspace, TopicMessage.source_id == target.source_id,
                    TopicMessage.message_id.in_(ids)))
                allowed = visible_items([PrivateHistoryMessage.model_validate(m) for m in stored], target, snap)
                if ids != {m.id for m in allowed}:
                    body = None
            stats = summarize(turns)
            count = recommendation_count(body)
            items.append({"source": str(target.source_id), "name": name, "anchor": number, "edition": edition,
                          "run_id": run_id, "day": day.isoformat(), **stats, "recommendations": count,
                          "per_recommendation": round(stats["totals"]["total"] / count)
                          if count and stats["completed"] == stats["calls"] else None})
    return {"items": items, "total": len(runs)}


@router.get("/settings")
def read_settings(db: Db, identity: OwnerIdentity, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    version, prefs = preferences(db, identity.workspace_id)
    return {"version": version, "settings": prefs.model_dump()}


@router.post("/settings")
def configure(body: Configure, db: Db, identity: MutationIdentity) -> dict:
    lock_owner_session(db, identity.token_digest)
    return save_preferences(body, db, identity.workspace_id)


def save_preferences(body: Configure, db: Session, workspace: UUID) -> dict:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": f"research-preferences:{workspace}"})
    version, current = preferences(db, workspace)
    if current == body.settings:
        return {"version": version}
    if version != body.version:
        raise HTTPException(409, "Settings changed")
    db.add(ResearchPreference(workspace_id=workspace, version=version+1, body=body.settings.model_dump()))
    db.commit()
    return {"version": version+1}


@router.post("/{family}/decision")
def decide(family: UUID, body: Decide, db: Db, identity: MutationIdentity, request: Request) -> dict:
    lock_owner_session(db, identity.token_digest)
    workspace, settings = identity.workspace_id, request.app.state.settings
    watched = targets(db, settings, workspace, body.source)
    if not watched:
        raise HTTPException(404, "Research unavailable")
    journal, snapshot = checked_journal(db, settings.revocations, workspace)
    with journal.guard_epoch(snapshot.epoch):
        groups = library(db, watched[0], snapshot, confirmed(db, workspace),
                         archived=archived_events(settings.revocations, workspace))
        group = next((g for g in groups if g["id"] == str(family)), None)
        if group is None or group.get("internal"):
            raise HTTPException(404, "Research unavailable")
        if (remote := db.info.get("remote_owner")) and not remote.allowed(group):
            raise HTTPException(403, "Access denied")
        group = owner_view([group])[0]
        event = group["events"][-1]
        effective = next(e for e in reversed(group["events"]) if not e["repeat"])
        if (group["state"] == "superseded" or not effective["result"]
                or (body.state == "prospective" and not effective.get("prospective"))
                or (body.state == "uncertain" and effective["verdict"] != "uncertain")
                or (body.anchor, body.edition) != (event["anchor"], event["edition"])):
            raise HTTPException(409, "Research updated")
        value = {"state": body.state, "reason": body.reason.strip(), "return_condition": body.return_condition.strip()}
        if group["version"] != body.version:
            if group["decisions"] and group["version"] == body.version+1:
                last = group["decisions"][-1]
                if (last["anchor"], last["edition"]) == (body.anchor, body.edition) and all(
                    last[k] == v for k, v in value.items()
                ):
                    return {"version": group["version"]}
            raise HTTPException(409, "Decision changed")
        db.add(ResearchDecision(workspace_id=workspace, source_id=body.source, family=family,
                                version=body.version+1, anchor_id=body.anchor, edition=body.edition,
                                decided_at=datetime.now(UTC), body=value))
        db.commit()
    return {"version": body.version+1}

@router.get("/{family}/media")
def research_media(family: UUID, source: UUID, db: Db, identity: OwnerIdentity, request: Request,
                   asset: str | None = Query(None, pattern=r"^[a-f0-9]{32}$"), thumbnail: bool = False) -> Response:
    binding = binding_for(db, identity.workspace_id, source)
    byte_range = request.headers.get("range")
    if byte_range and len(byte_range) > 96:
        raise HTTPException(416, "Invalid range")
    query = AttachmentRequest(workspace_id=identity.workspace_id, session_digest=identity.token_digest,
                              generation=binding.generation, source_id=source, family=family,
                              asset=asset, thumbnail=thumbnail, byte_range=byte_range)
    return proxy(db, request.app.state.settings, query)
