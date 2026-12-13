"""Inspect, detach and restore links between exact event publications."""

import hmac
import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from sqlalchemy import func, select, text, tuple_
from sqlalchemy.orm import Session

from second_brain.auth import (
    MutationIdentity,
    OwnerIdentity,
    active_owner_session,
    lock_owner_session,
)
from second_brain.brief import eligible_candidates, next_access_expiry
from second_brain.brief_events import (
    Event,
    EventGraph,
    RelationCause,
    RevisionKey,
    Role,
    event_graph,
)
from second_brain.brief_models import BriefGroupingAction
from second_brain.capture_models import Capture, Source
from second_brain.db import Db
from second_brain.ideas import settings_for
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal
from second_brain.rss_models import RssSubscription
from second_brain.source_access import lock_source
from second_brain.sources import source_views

router = APIRouter(prefix="/brief/grouping")
DETACHABLE = {"republish", "selection", "supports", "challenges"}
ROLE_ORDER = {role: index for index, role in enumerate(("primary", "republish", "selection", "comment", "supports", "challenges"))}


class EditionAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: UUID
    revision_id: UUID

    @property
    def key(self) -> RevisionKey:
        return self.source_id, self.revision_id


class GroupingMaterial(EditionAddress):
    source_name: str
    title: str | None
    origin: str
    observed_at: datetime
    role: Role
    cause: RelationCause
    target: EditionAddress | None
    can_detach: bool
    excerpt: str | None


class GroupingView(BaseModel):
    event_id: UUID
    materials: list[GroupingMaterial]
    publication_count: int
    selection_count: int
    comment_count: int
    has_proposal: bool


class DetachDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    member: EditionAddress
    project_id: UUID | None = None


class DetachPreview(BaseModel):
    before: GroupingView
    remaining: GroupingView
    separated: GroupingView
    fingerprint: str


class DetachCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    draft: DetachDraft
    fingerprint: Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class UndoCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    receipt_id: UUID


class GroupingReceipt(BaseModel):
    id: UUID
    sequence: int
    action: str
    event_id: UUID
    separated_event_id: UUID
    member: EditionAddress
    anchor: EditionAddress
    project_id: UUID | None
    recorded_at: datetime
    undo_id: UUID | None
    undone: bool

    @field_serializer("recorded_at", when_used="json")
    def as_utc(self, value: datetime) -> datetime:
        return value.astimezone(UTC)


def grouping_scope(db: Session, workspace: UUID) -> set[UUID]:
    scope = set(db.scalars(select(Source.id).where(Source.workspace_id == workspace)))
    for source in sorted(scope):
        lock_source(db, workspace, source)
    return scope


def detach_allowed(event: Event, graph: EventGraph, member: RevisionKey) -> bool:
    edge = graph.relations[member]
    if edge.cause not in ("explicit", "forward", "same_publication") or edge.role not in DETACHABLE:
        return False
    return edge.target != member and any(item.key == edge.target for item, _ in event.publications)


def names_and_titles(
    db: Session, workspace: UUID, snapshot: JournalSnapshot, keys: list[RevisionKey],
) -> tuple[dict[UUID, str], dict[RevisionKey, str | None]]:
    names = {source.id: source.name for source in source_views(db, workspace, snapshot)}
    names.update((source, name) for source, name in db.execute(select(RssSubscription.source_id, RssSubscription.name).where(
        RssSubscription.workspace_id == workspace, RssSubscription.source_id.in_({key[0] for key in keys}),
    )) if name is not None)
    titles = {(source, revision): title for source, revision, title in db.execute(select(
        Capture.source_id, Capture.revision_id, Capture.title,
    ).where(Capture.workspace_id == workspace, tuple_(Capture.source_id, Capture.revision_id).in_(keys)).distinct(
        Capture.source_id, Capture.revision_id,
    ).order_by(Capture.source_id, Capture.revision_id, Capture.observed_at.desc(), Capture.id.desc()))}
    return names, titles


def render_grouping(
    event: Event, graph: EventGraph, proposed: set[UUID], names: dict[UUID, str], titles: dict[RevisionKey, str | None],
) -> GroupingView:
    materials = []
    keys = {item.key for item, _ in event.publications}
    ordered = sorted(event.publications, key=lambda pair: (ROLE_ORDER[pair[1]], pair[0].revision.observed_at, pair[0].key))
    for item, role in ordered:
        edition = item.revision
        edge = graph.relations[item.key]
        target = EditionAddress(source_id=edge.target[0], revision_id=edge.target[1]) \
            if edge.target != item.key and edge.target in keys else None
        cause = edge.cause if target is not None or edge.cause == "detached" else "original"
        materials.append(GroupingMaterial(
            source_id=edition.source_id, revision_id=edition.id, source_name=names.get(edition.source_id, "Ручной захват"),
            title=titles.get(item.key) if item.analyze else None, origin=edition.origin, observed_at=edition.observed_at,
            role=role, cause=cause,
            target=target, can_detach=detach_allowed(event, graph, item.key),
            excerpt=(edition.body or "")[:320] or None if item.analyze else None,
        ))
    return GroupingView(event_id=event.id, materials=materials,
                        publication_count=event.count("primary", "republish", "supports", "challenges"),
                        selection_count=event.count("selection"), comment_count=event.count("comment"),
                        has_proposal=event.id in proposed)


def fingerprint_detach(draft: DetachDraft, views: tuple[tuple[Event, EventGraph, set[UUID]], ...], secret: str) -> str:
    # Bind the direct reply target even when it would leave all visible group counts unchanged.
    entries = []
    for event, graph, proposed in views:
        for item, role in event.publications:
            edge = graph.relations[item.key]
            entries.append((str(event.id), str(item.key[0]), str(item.key[1]), str(item.revision.policy_ref), role, edge.role,
                            edge.cause, str(edge.target[0]), str(edge.target[1]), str(graph.link_ids.get(item.key)),
                            item.analyze, event.id in proposed))
    values = (draft.model_dump(mode="json"), sorted(entries))
    return hmac.digest(secret.encode(), json.dumps(values, separators=(",", ":")).encode(), "sha256").hex()


def required_event(events: dict[UUID, Event], event_id: UUID) -> Event:
    event = events.get(event_id)
    if event is None:
        raise HTTPException(404, "Event evidence unavailable")
    return event


def grouping_boundary(db: Session, identity: OwnerIdentity, expiry: datetime | None, response: Response) -> None:
    active_owner_session(db, identity.token_digest)
    if expiry is not None and datetime.now(UTC) >= expiry:
        raise HTTPException(503, "Event evidence access changed")
    response.headers["Cache-Control"] = "no-store"


@router.get("/{event_id}")
def get_grouping(event_id: UUID, db: Db, identity: OwnerIdentity, request: Request,
                 response: Response, project_id: UUID | None = None) -> GroupingView:
    workspace = identity.workspace_id
    scope = grouping_scope(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    graph = event_graph(db, workspace, snapshot, scope, now, now)
    event = required_event(graph.events(), event_id)
    names, titles = names_and_titles(db, workspace, snapshot, [item.key for item, _ in event.publications])
    proposed = eligible_candidates(db, workspace, snapshot, project_id, {event_id: event}, now, now)
    result = render_grouping(event, graph, {item.event_id for item in proposed}, names, titles)
    with journal.guard_epoch(snapshot.epoch):
        grouping_boundary(db, identity, expiry, response)
        return result


def build_preview(db: Session, workspace: UUID, snapshot: JournalSnapshot, graph: EventGraph,
                  draft: DetachDraft, now: datetime, secret: str) -> DetachPreview:
    event = required_event(graph.events(), draft.event_id)
    keys = [item.key for item, _ in event.publications]
    if draft.member.key not in keys or not detach_allowed(event, graph, draft.member.key):
        raise HTTPException(409, "Choose a current linked event publication")
    split = graph.without_link(draft.member.key)
    after = split.events()
    remaining = after.get(event.id)
    separated = next((item for item in after.values() if any(row.key == draft.member.key for row, _ in item.publications)), None)
    if remaining is None or separated is None or remaining.id == separated.id:
        raise HTTPException(409, "The selected edition does not separate this event")
    affected = list(dict.fromkeys(item.key for group in (event, remaining, separated) for item, _ in group.publications))
    names, titles = names_and_titles(db, workspace, snapshot, affected)
    proposed = {item.event_id for item in eligible_candidates(db, workspace, snapshot, draft.project_id, {event.id: event}, now, now)}
    updated = {item.event_id for item in eligible_candidates(db, workspace, snapshot, draft.project_id,
                                                             {remaining.id: remaining, separated.id: separated}, now, now)}
    return DetachPreview(
        before=render_grouping(event, graph, proposed, names, titles),
        remaining=render_grouping(remaining, split, updated, names, titles),
        separated=render_grouping(separated, split, updated, names, titles),
        fingerprint=fingerprint_detach(draft, ((event, graph, proposed), (remaining, split, updated),
                                               (separated, split, updated)), secret),
    )


@router.post("/preview")
def preview_detach(draft: DetachDraft, db: Db, identity: MutationIdentity, request: Request, response: Response) -> DetachPreview:
    workspace = identity.workspace_id
    scope = grouping_scope(db, workspace)
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    graph = event_graph(db, workspace, snapshot, scope, now, now)
    result = build_preview(db, workspace, snapshot, graph, draft, now, identity.token_digest)
    with journal.guard_epoch(snapshot.epoch):
        grouping_boundary(db, identity, expiry, response)
        return result


def lock_grouping(db: Session, workspace: UUID) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": f"second-brain:brief-grouping:{workspace}"}).close()


def next_sequence(db: Session, workspace: UUID) -> int:
    sequence = db.scalar(select(func.max(BriefGroupingAction.sequence)).where(BriefGroupingAction.workspace_id == workspace))
    return (sequence or 0) + 1


def receipt_for(row: BriefGroupingAction, *, undone: bool) -> GroupingReceipt:
    return GroupingReceipt(
        id=row.id, sequence=row.sequence, action=row.action, event_id=row.event_id, separated_event_id=row.separated_event_id,
        member=EditionAddress(source_id=row.member_source_id, revision_id=row.member_revision_id),
        anchor=EditionAddress(source_id=row.anchor_source_id, revision_id=row.anchor_revision_id),
        project_id=row.project_id, recorded_at=row.recorded_at, undo_id=row.undo_id, undone=undone,
    )


def undone_ids(db: Session, workspace: UUID, ids: list[UUID]) -> set[UUID | None]:
    return set(db.scalars(select(BriefGroupingAction.undo_id).where(
        BriefGroupingAction.workspace_id == workspace, BriefGroupingAction.undo_id.in_(ids),
    )))


def known_receipt(db: Session, workspace: UUID, command_id: UUID, digest: str, response: Response) -> GroupingReceipt | None:
    row = db.get(BriefGroupingAction, (workspace, command_id), populate_existing=True)
    if row is None:
        return None
    if row.request_digest != digest:
        raise HTTPException(409, "Event grouping command already belongs to a different request")
    response.status_code = 200
    response.headers["Cache-Control"] = "no-store"
    return receipt_for(row, undone=row.id in undone_ids(db, workspace, [row.id]))


@router.post("", status_code=201)
def confirm_detach(body: DetachCommand, db: Db, identity: MutationIdentity, request: Request, response: Response) -> GroupingReceipt:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    active_owner_session(db, identity.token_digest)
    digest = sha256(body.model_dump_json().encode()).hexdigest()
    if previous := known_receipt(db, workspace, body.id, digest, response):
        return previous
    scope = grouping_scope(db, workspace)
    lock_grouping(db, workspace)
    if previous := known_receipt(db, workspace, body.id, digest, response):
        return previous
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    graph = event_graph(db, workspace, snapshot, scope, now, now)
    proposed = build_preview(db, workspace, snapshot, graph, body.draft, now, identity.token_digest)
    if not hmac.compare_digest(body.fingerprint, proposed.fingerprint):
        raise HTTPException(409, "Review the updated event grouping")
    member = body.draft.member.key
    target = graph.relations[member].target
    with journal.guard_epoch(snapshot.epoch):
        grouping_boundary(db, identity, expiry, response)
        row = BriefGroupingAction(
            workspace_id=workspace, id=body.id, sequence=next_sequence(db, workspace), action="detach", request_digest=digest,
            member_source_id=member[0], member_revision_id=member[1], anchor_source_id=target[0], anchor_revision_id=target[1],
            explicit_link_id=graph.link_ids.get(member), event_id=proposed.before.event_id, separated_event_id=proposed.separated.event_id,
            project_id=body.draft.project_id, undo_id=None, recorded_at=datetime.now(UTC),
        )
        db.add(row)
        db.commit()
    return receipt_for(row, undone=False)


@router.post("/undo", status_code=201)
def undo_detach(body: UndoCommand, db: Db, identity: MutationIdentity, request: Request, response: Response) -> GroupingReceipt:
    workspace = identity.workspace_id
    lock_owner_session(db, identity.token_digest)
    active_owner_session(db, identity.token_digest)
    digest = sha256(body.model_dump_json().encode()).hexdigest()
    if previous := known_receipt(db, workspace, body.id, digest, response):
        return previous
    scope = grouping_scope(db, workspace)
    lock_grouping(db, workspace)
    if previous := known_receipt(db, workspace, body.id, digest, response):
        return previous
    target = db.get(BriefGroupingAction, (workspace, body.receipt_id))
    if target is None or target.action != "detach":
        raise HTTPException(404, "Grouping receipt unavailable")
    if target.id in undone_ids(db, workspace, [target.id]):
        raise HTTPException(409, "Grouping action was already undone")
    journal, snapshot = checked_journal(db, settings_for(request).revocations, workspace)
    now = datetime.now(UTC)
    expiry = next_access_expiry(db, workspace, snapshot, scope, now, now)
    graph = event_graph(db, workspace, snapshot, scope, now, now)
    member = target.member_source_id, target.member_revision_id
    anchor = target.anchor_source_id, target.anchor_revision_id
    publication, parent = graph.publications.get(member), graph.publications.get(anchor)
    if publication is None or parent is None or target.explicit_link_id is not None and not (publication.analyze and parent.analyze):
        raise HTTPException(409, "Review the updated event evidence")
    has_newer_chain = graph.relations[anchor].cause == "explicit" or any(
        edge.target == member and edge.cause == "explicit" for edge in graph.relations.values()
    )
    if graph.applied_detachments.get(member) == target.id and target.explicit_link_id is not None and has_newer_chain:
        raise HTTPException(409, "Review the newer event links before restoring this relation")
    with journal.guard_epoch(snapshot.epoch):
        grouping_boundary(db, identity, expiry, response)
        row = BriefGroupingAction(
            workspace_id=workspace, id=body.id, sequence=next_sequence(db, workspace), action="undo", request_digest=digest,
            member_source_id=target.member_source_id, member_revision_id=target.member_revision_id,
            anchor_source_id=target.anchor_source_id, anchor_revision_id=target.anchor_revision_id,
            explicit_link_id=target.explicit_link_id, event_id=target.event_id, separated_event_id=target.separated_event_id,
            project_id=target.project_id, undo_id=target.id, recorded_at=datetime.now(UTC),
        )
        db.add(row)
        db.commit()
    return receipt_for(row, undone=False)


@router.get("/receipts/history")
def grouping_history(db: Db, identity: OwnerIdentity, response: Response,
                     before: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
                     limit: Annotated[int, Query(ge=1, le=100)] = 25) -> list[GroupingReceipt]:
    workspace = identity.workspace_id
    statement = select(BriefGroupingAction).where(BriefGroupingAction.workspace_id == workspace)
    if before is not None:
        statement = statement.where(BriefGroupingAction.sequence < before)
    rows = list(db.scalars(statement.order_by(BriefGroupingAction.sequence.desc()).limit(limit)))
    undone = undone_ids(db, workspace, [row.id for row in rows])
    response.headers["Cache-Control"] = "no-store"
    return [receipt_for(row, undone=row.id in undone) for row in rows]


@router.get("/receipts/{receipt_id}")
def grouping_receipt(receipt_id: UUID, db: Db, identity: OwnerIdentity, response: Response) -> GroupingReceipt:
    workspace = identity.workspace_id
    row = db.get(BriefGroupingAction, (workspace, receipt_id))
    if row is None:
        raise HTTPException(404, "Grouping receipt unavailable")
    response.headers["Cache-Control"] = "no-store"
    return receipt_for(row, undone=row.id in undone_ids(db, workspace, [row.id]))
