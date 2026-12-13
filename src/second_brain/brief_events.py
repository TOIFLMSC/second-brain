"""Assemble an event from its current, independently permitted observations."""

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel
from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session, aliased, defer

from second_brain.brief_models import BriefGroupingAction, EventLink
from second_brain.capture_models import Capture, Document, Revision
from second_brain.inbox import active_grants
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.retention_access import positions_after
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import evidence_available
from second_brain.telegram.models import TelegramAlbumPart, TelegramBinding, TelegramObservation

type RevisionKey = tuple[UUID, UUID]
type PublicationKey = tuple[str, str, str]
type ReplyTarget = tuple[UUID | None, PublicationKey, int | None]
type Role = Literal["primary", "republish", "supports", "challenges", "selection", "comment"]
type RelationCause = Literal["original", "explicit", "forward", "reply", "same_publication", "detached"]


@dataclass(frozen=True)
class Publication:
    revision: Revision
    identity: PublicationKey
    actor_scope: tuple[str, str]
    topic_id: int | None
    analyze: bool
    related_at: datetime | None = None

    @property
    def key(self) -> RevisionKey:
        return self.revision.source_id, self.revision.id


class BriefEvidence(BaseModel):
    source_id: UUID
    revision_id: UUID
    origin: str
    role: Role
    observed_at: datetime
    excerpt: str | None = None
    returned_after_feedback: bool = False


@dataclass
class Event:
    id: UUID
    publications: list[tuple[Publication, Role]]

    def evidence(self) -> list[BriefEvidence]:
        return [
            BriefEvidence(
                source_id=item.revision.source_id, revision_id=item.revision.id,
                origin=item.revision.origin, role=role,
                observed_at=item.revision.observed_at,
                excerpt=(item.revision.body or "")[:320] or None if item.analyze else None,
            )
            for item, role in self.publications
        ]

    def count(self, *roles: Role) -> int:
        return len({item.identity for item, role in self.publications if role in roles})

    def independent(self, role: Literal["supports", "challenges"]) -> int:
        original = {item.actor_scope for item, kind in self.publications if kind == "primary"}
        return len({item.actor_scope for item, kind in self.publications if kind == role and item.analyze} - original)


@dataclass(frozen=True)
class Relation:
    target: RevisionKey
    role: Role
    cause: RelationCause


@dataclass(frozen=True)
class EventGraph:
    workspace: UUID
    publications: dict[RevisionKey, Publication]
    relations: dict[RevisionKey, Relation]
    linked_at: dict[RevisionKey, datetime]
    link_ids: dict[RevisionKey, UUID] = field(default_factory=dict)
    detached: frozenset[RevisionKey] = frozenset()
    applied_detachments: dict[RevisionKey, UUID] = field(default_factory=dict)

    def without_link(self, member: RevisionKey, receipt_id: UUID | None = None) -> "EventGraph":
        edge = self.relations[member]
        applied = {**self.applied_detachments, member: receipt_id} if receipt_id is not None else self.applied_detachments
        return replace(
            self, relations={**self.relations, member: Relation(member, edge.role, "detached")},
            detached=self.detached | {member}, applied_detachments=applied,
        )

    def events(self) -> dict[UUID, Event]:
        events: dict[UUID, Event] = {}
        for key, member in self.publications.items():
            edge = self.relations[key]
            root, role = edge.target, edge.role
            direct = root
            seen = {key}
            while self.relations[root].target != root and root not in seen:
                seen.add(root)
                root = self.relations[root].target
            if self.relations[root].target != root:
                root, role = key, "primary"
            if role in ("supports", "challenges") and root != direct:
                root, role = key, "primary"
            if root == key and role in ("republish", "supports", "challenges"):
                role = "primary"
            primary = self.publications[root]
            name = f"separate/{root[0]}/{primary.revision.document_id}" if root in self.linked_at or root in self.detached \
                else "/".join(primary.identity)
            event_id = uuid5(self.workspace, name)
            if role in ("supports", "challenges") and key in self.linked_at:
                member = replace(member, related_at=self.linked_at[key])
            events.setdefault(event_id, Event(event_id, [])).publications.append((member, role))
        return events


def current_publications(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, scope_ids: set[UUID], cutoff: datetime, now: datetime,
    *, policies: dict[UUID, UUID] | None = None,
) -> dict[RevisionKey, Publication]:
    latest = select(Revision.source_id, Revision.id).where(
        Revision.workspace_id == workspace_id, Revision.source_id.in_(scope_ids), Revision.observed_at <= cutoff,
        Revision.occurred_at <= cutoff,
    ).distinct(Revision.source_id, Revision.document_id).order_by(
        Revision.source_id, Revision.document_id, Revision.source_order.desc(), Revision.observed_at.desc(), Revision.id.desc(),
    ).subquery()
    bound = active_grants(workspace_id, snapshot).cte("brief_visible_grants")
    stmt = select(
        Revision, Document.external_key, TelegramBinding.peer_kind, TelegramBinding.peer_id, TelegramBinding.topic_id,
    ).join(
        latest, and_(latest.c.source_id == Revision.source_id, latest.c.id == Revision.id),
    ).join(Document, and_(
        Document.workspace_id == Revision.workspace_id, Document.source_id == Revision.source_id,
        Document.id == Revision.document_id,
    )).join(bound, and_(bound.c.source_id == Revision.source_id, bound.c.id == Revision.policy_ref)).outerjoin(
        TelegramBinding, and_(TelegramBinding.workspace_id == Revision.workspace_id,
                              TelegramBinding.source_id == Revision.source_id),
    ).where(
        Revision.workspace_id == workspace_id, Revision.local_only.is_(False),
        ~positions_after(Revision.workspace_id, Revision.source_id, Revision.document_id, Revision.source_order),
    ).options(defer(Revision.body))
    if policies is not None:
        stmt = stmt.where(tuple_(Revision.source_id, Revision.policy_ref).in_(list(policies.items())))
    admitted = {}
    for row, external, peer_kind, peer_id, topic_id in db.execute(stmt):
        ref = EvidenceRef(CaptureScope(workspace_id, row.source_id, row.policy_ref), row.id)
        if not evidence_available(db, snapshot, [ref], AccessMode.REFERENCE, now=now):
            continue
        actor = (peer_kind, str(peer_id)) if peer_kind and peer_id is not None else ("source", str(row.source_id))
        # A document key is scoped to the verified peer. Usernames can be reassigned.
        identity = (*actor, external) if peer_kind and external.startswith("telegram:") else (*actor, str(row.document_id))
        admitted[(row.source_id, row.id)] = Publication(
            row, identity, actor, row.telegram_topic_id if row.telegram_topic_id is not None else topic_id,
            evidence_available(db, snapshot, [ref], AccessMode.ANALYZE, now=now, use="derived"),
        )
    return admitted


def observations(
    db: Session, workspace_id: UUID, publications: dict[RevisionKey, Publication], cutoff: datetime,
) -> dict[RevisionKey, tuple[TelegramObservation, bool]]:
    return {
        (source, revision): (action, selected)
        for source, revision, action, selected in db.execute(select(
            Capture.source_id, Capture.revision_id, TelegramObservation, Capture.owner_selected,
        ).join(TelegramObservation, and_(
            TelegramObservation.workspace_id == Capture.workspace_id,
            TelegramObservation.source_id == Capture.source_id, TelegramObservation.capture_id == Capture.id,
        )).where(
            Capture.workspace_id == workspace_id, Capture.observed_at <= cutoff,
            tuple_(Capture.source_id, Capture.revision_id).in_(publications),
        ).distinct(Capture.source_id, Capture.revision_id).order_by(
            Capture.source_id, Capture.revision_id, Capture.observed_at.desc(), Capture.id.desc(),
        ))
    }


def active_links(
    db: Session, workspace_id: UUID, members: dict[RevisionKey, Publication], cutoff: datetime,
) -> dict[RevisionKey, EventLink]:
    return {(row.member_source_id, row.member_revision_id): row for row in db.scalars(
        select(EventLink).where(
            EventLink.workspace_id == workspace_id, EventLink.recorded_at <= cutoff,
            tuple_(EventLink.member_source_id, EventLink.member_revision_id).in_(members),
        ).distinct(EventLink.member_source_id, EventLink.member_revision_id).order_by(
            EventLink.member_source_id, EventLink.member_revision_id, EventLink.recorded_at.desc(), EventLink.id.desc(),
        )
    )}


def grouping_overrides(db: Session, graph: EventGraph, cutoff: datetime) -> EventGraph:
    action = BriefGroupingAction
    undo = aliased(action)
    reversed_at_cutoff = select(undo.id).where(
        undo.workspace_id == graph.workspace, undo.undo_id == action.id, undo.recorded_at <= cutoff,
    ).correlate(action).exists()
    active = db.scalars(select(action).where(
        action.workspace_id == graph.workspace, action.action == "detach", action.recorded_at <= cutoff,
        ~reversed_at_cutoff, tuple_(action.member_source_id, action.member_revision_id).in_(graph.relations),
    ).distinct(action.member_source_id, action.member_revision_id).order_by(
        action.member_source_id, action.member_revision_id, action.sequence.desc(),
    ))
    for row in active:
        member = row.member_source_id, row.member_revision_id
        target = row.anchor_source_id, row.anchor_revision_id
        actual = graph.relations[member].target
        if graph.link_ids.get(member) == row.explicit_link_id and (
            actual == target or (actual == member and target not in graph.publications)
        ):
            graph = graph.without_link(member, row.id)
    return graph


def original_capture_keys(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot,
    members: dict[RevisionKey, Publication], actions: dict[RevisionKey, TelegramObservation], cutoff: datetime, now: datetime,
) -> dict[tuple[UUID, UUID], RevisionKey]:
    by_document = {(member.revision.source_id, member.revision.document_id): member.key for member in members.values()}
    claimed = {
        (item.original_source_id, item.original_capture_id) for item in actions.values()
        if item.original_linked_at is not None and item.original_linked_at <= cutoff
    }
    if not claimed:
        return {}
    found = {}
    for original in db.scalars(select(Capture).where(
        Capture.workspace_id == workspace_id, Capture.observed_at <= cutoff,
        tuple_(Capture.source_id, Capture.id).in_(claimed),
    )):
        current = by_document.get((original.source_id, original.document_id))
        if current is None:
            continue
        ref = EvidenceRef(CaptureScope(workspace_id, original.source_id, original.policy_ref), original.revision_id)
        if evidence_available(db, snapshot, [ref], AccessMode.REFERENCE, now=now):
            found[(original.source_id, original.id)] = current
    return found


def album_reply_targets(
    db: Session, workspace_id: UUID, members: dict[RevisionKey, Publication],
    actions: dict[RevisionKey, TelegramObservation], cutoff: datetime,
) -> dict[ReplyTarget, RevisionKey]:
    album_documents = {
        (member.revision.source_id, member.revision.document_id, member.revision.policy_ref): member
        for member in members.values() if member.identity[2].startswith("telegram:album:")
    }
    replies = {item.reply_to_message_id for item in actions.values() if item.reply_to_message_id is not None}
    if not album_documents or not replies:
        return {}
    part = TelegramAlbumPart
    result: dict[ReplyTarget, RevisionKey] = {}
    for source, document, policy, message, topic in db.execute(select(
        part.source_id, part.document_id, part.policy_ref, part.message_id, part.topic_id,
    ).where(
        part.workspace_id == workspace_id, part.intent == "publication", part.observed_at <= cutoff,
        part.message_id.in_(replies), tuple_(part.source_id, part.document_id, part.policy_ref).in_(album_documents),
    ).order_by(part.source_id)):
        member = album_documents[(source, document, policy)]
        address = (*member.actor_scope, f"telegram:{message}")
        result[(source, address, topic)] = member.key
        result.setdefault((None, address, topic), member.key)
    return result


def event_graph(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, scope: set[UUID], cutoff: datetime, now: datetime,
    *, policies: dict[UUID, UUID] | None = None,
) -> EventGraph:
    members = current_publications(db, workspace_id, snapshot, scope, cutoff, now, policies=policies)
    if not members:
        return EventGraph(workspace_id, {}, {}, {})
    observed = observations(db, workspace_id, members, cutoff)
    actions = {key: action for key, (action, _) in observed.items()}
    originals = original_capture_keys(db, workspace_id, snapshot, members, actions, cutoff, now)
    links = active_links(db, workspace_id, members, cutoff)
    by_post = {members[key].identity: key for key in sorted(members, reverse=True)}
    reply_targets = album_reply_targets(db, workspace_id, members, actions, cutoff)
    for key in sorted(members, reverse=True):
        member = members[key]
        action = actions.get(key)
        topic = action.topic_id if action is not None else member.topic_id
        reply_targets[(key[0], member.identity, topic)] = key
        reply_targets[(None, member.identity, topic)] = key
    relations: dict[RevisionKey, Relation] = {}
    for key, member in members.items():
        explicit = links.get(key)
        action = actions.get(key)
        target = None
        role: Role = "primary"
        cause: RelationCause = "original"
        if action is not None:
            if action.intent == "comment":
                role = "comment"
            elif observed[key][1]:
                role = "selection"
            else:
                role = "republish"
        if explicit is not None:
            anchor = (explicit.anchor_source_id, explicit.anchor_revision_id)
            if member.analyze and anchor in members and members[anchor].analyze and explicit.relation != "detached":
                target = anchor
                cause = "explicit"
                if action is None:
                    if explicit.relation == "republish":
                        role = "republish"
                    elif explicit.relation == "supports":
                        role = "supports"
                    elif explicit.relation == "challenges":
                        role = "challenges"
            elif explicit.relation == "detached":
                cause = "detached"
        elif action is not None:
            if (
                action.intent == "selection" and action.original_source_id is not None and action.original_capture_id is not None
                and action.original_linked_at is not None and action.original_linked_at <= cutoff
            ):
                target = originals.get((action.original_source_id, action.original_capture_id))
                if target is not None:
                    cause = "forward"
            if action.intent == "comment" and action.reply_to_message_id is not None:
                address = (*member.actor_scope, f"telegram:{action.reply_to_message_id}")
                target = reply_targets.get((key[0], address, action.topic_id)) or reply_targets.get((None, address, action.topic_id))
                if target is not None:
                    cause = "reply"
        elif by_post[member.identity] != key:
            target, role = by_post[member.identity], "republish"
            cause = "same_publication"
        relations[key] = Relation(target, role, cause) if target is not None and target in members and target != key else Relation(
            key, role, "detached" if cause == "detached" else "original",
        )
    graph = EventGraph(workspace_id, members, relations, {key: link.recorded_at for key, link in links.items()},
                       {key: link.id for key, link in links.items()})
    return grouping_overrides(db, graph, cutoff)


def assemble_events(
    db: Session, workspace_id: UUID, snapshot: JournalSnapshot, scope: set[UUID], cutoff: datetime, now: datetime,
    *, policies: dict[UUID, UUID] | None = None,
) -> dict[UUID, Event]:
    return event_graph(db, workspace_id, snapshot, scope, cutoff, now, policies=policies).events()
