"""Read-only workspace projections. No local HTTP requests or owner sessions."""
import re
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from threading import BoundedSemaphore
from typing import Any, Literal
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from second_brain import (
    brief,
    brief_feedback,
    brief_schedule,
    decisions,
    ideas,
    inbox,
    projects,
    research_api,
    revoke,
    rss_sources,
    sources,
)
from second_brain.auth import Identity
from second_brain.capture_models import Grant, Revision, Source
from second_brain.decision_models import Proposal
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.research_board import board
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available
from second_brain.source_access import lock_source
from second_brain.telegram import bot, delivery
from second_brain.telegram.bot_models import PersonalBotDelivery, PersonalBotReceiptCode
from second_brain.telegram.topic_watch_models import TopicWatch

from .reader import (
    Page,
    Reader,
    check_budget,
    expires_at,
    external,
    inbox_record,
    permitted_proposal,
    proposal_expiry,
)


class Read(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(max_length=3500)
    method: Literal["GET", "POST"]
    body: dict[str, Any] | None = None


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InboxQuery(Query):
    project_id: UUID | None = None
    cursor: str | None = Field(None, max_length=512)


class JournalQuery(Query):
    q: str = Field("", max_length=200)
    date: Date | None = None


class Version(Query):
    version: int | None = Field(None, ge=1, le=2147483647)


class Day(Version):
    day: Date
    timezone: Literal["Europe/Moscow"]
    project_id: UUID | None = None
    event_id: UUID | None = None
    idea_id: UUID | None = None
    selected_as_of: AwareDatetime | None = None


class Schedule(Query):
    preview_time: brief_schedule.LocalTime | None = None


class History(Query):
    before: int | None = Field(None, ge=1, le=2**63 - 1)


class CardCode(Query):
    code: str = Field(pattern=r"^(?:SB|RD)-[a-fA-F0-9]{12}$")


class Board(Query):
    kanban: Literal["1"]
    q: str = Field("", max_length=160)
    page: int = Field(1, ge=1, le=100000)
    state: str = Field("", max_length=40)
    kind: str = Field("", max_length=40)


def unavailable() -> HTTPException:
    return HTTPException(403, "Restricted")


def public_sources(db: Session, workspace: UUID, snapshot: JournalSnapshot) -> set[UUID]:
    denied = snapshot.scope_denials | {item.source_id for item in snapshot.entries}
    return set(db.scalars(select(Source.id).where(
        Source.workspace_id == workspace, Source.is_public, Source.enabled,
        Source.id.not_in(denied),
    )))


def public_record(db: Session, snapshot: JournalSnapshot, ref: EvidenceRef) -> datetime:
    if not external(db, ref) or not evidence_available(
        db, snapshot, [ref], AccessMode.REFERENCE, now=datetime.now(UTC)
    ):
        raise unavailable()
    return expires_at(db, snapshot, ref)


def proposal_deadline(
    db: Session, snapshot: JournalSnapshot, workspace: UUID, idea: UUID, version: int
) -> datetime:
    content = permitted_proposal(db, snapshot, workspace, idea, version)
    if content is None:
        raise unavailable()
    return proposal_expiry(db, snapshot, content)


def project_inbox(
    reader: Reader, db: Session, snapshot: JournalSnapshot, identity: Identity, request: Request,
    query: InboxQuery,
) -> tuple[Any, datetime | None]:
    workspace = identity.workspace_id
    cursor = query.cursor
    visible: list[inbox.InboxItem] = []
    deadlines = []
    while True:
        page = inbox.list_inbox(db, identity, request, Response(),
                                project_id=query.project_id, cursor=cursor)
        _, current = checked_journal(db, reader.settings.revocations, workspace)
        if current.epoch != snapshot.epoch:
            raise HTTPException(503)
        for item in page.items:
            allowed = inbox_record(db, snapshot, workspace, item)
            if allowed:
                visible.append(item)
                deadlines.append(allowed[1])
        if visible or not page.next_cursor:
            boundary = None
            if visible and page.next_cursor:
                last = visible[-1]
                observed = last.observed_at
                if last.kind == "idea":
                    proposal = db.get(Proposal, (workspace, last.id, last.proposal_version))
                    if not proposal:
                        raise HTTPException(503)
                    observed = proposal.published_at
                key = inbox.Cursor(observed_at=observed, id=last.id, kind=last.kind)
                boundary = urlsafe_b64encode(key.model_dump_json().encode()).decode()
            return inbox.InboxPage(items=visible, next_cursor=boundary), min(deadlines, default=None)
        if cursor == page.next_cursor:
            raise HTTPException(503)
        cursor = page.next_cursor


def read_workspace(reader: Reader, operation: Read) -> Page:
    path, _, query = operation.path.partition("?")
    pairs = parse_qsl(query, strict_parsing=True, max_num_fields=12, errors="strict")
    params = dict(pairs)
    if len(pairs) != len(params):
        raise ValueError("Duplicate parameter")
    response = Response()
    with reader.transaction() as (db, identity, request):
        workspace = identity.workspace_id
        journal, snapshot = checked_journal(db, reader.settings.revocations, workspace)
        expiry = None
        payload: Any
        match = re.fullmatch(r"/(api/ideas|inbox/captures|decisions|sources|rss/sources)/([a-f0-9-]{36})", path)
        if operation.method == "POST" and path == "/brief/feedback/preview":
            Query.model_validate(params)
            draft = brief_feedback.FeedbackDraft.model_validate(operation.body)
            scope = public_sources(db, workspace, snapshot)
            for source in sorted(scope):
                lock_source(db, workspace, source)
            idea = db.get(brief_feedback.Idea, (workspace, draft.idea_id))
            if not idea or idea.source_id not in scope:
                raise unavailable()
            expiry = proposal_deadline(db, snapshot, workspace, idea.id, draft.version)
            payload, _ = brief_feedback.prepare(db, workspace, snapshot, scope, idea, draft, datetime.now(UTC))
        elif operation.method != "GET" or operation.body is not None:
            raise unavailable()
        elif path == "/projects":
            Query.model_validate(params)
            payload = projects.list_projects(db, identity)
        elif path == "/inbox":
            payload, expiry = project_inbox(reader, db, snapshot, identity, request, InboxQuery.model_validate(params))
        elif path == "/decisions":
            options = JournalQuery.model_validate(params)
            rows = decisions.list_decisions(db, identity, request, response, q=options.q, day=options.date)
            payload = []
            deadlines = []
            for row in rows:
                if row.idea_id and row.version:
                    content = permitted_proposal(db, snapshot, workspace, row.idea_id, row.version)
                    if content:
                        payload.append(row)
                        deadlines.append(proposal_expiry(db, snapshot, content))
            expiry = min(deadlines, default=None)
        elif match and match[1] == "api/ideas":
            options_version = Version.model_validate(params)
            payload = ideas.get_idea(UUID(match[2]), db, identity, request, response, version=options_version.version)
            expiry = proposal_deadline(db, snapshot, workspace, payload.idea_id, payload.version)
        elif re.fullmatch(r"/evidence/[a-f0-9-]{36}/[a-f0-9-]{36}", path):
            Query.model_validate(params)
            source_id, revision_id = map(UUID, path.split("/")[2:])
            lock_source(db, workspace, source_id)
            policy = db.scalar(select(Revision.policy_ref).where(
                Revision.workspace_id == workspace, Revision.source_id == source_id,
                Revision.id == revision_id,
            ))
            if not policy:
                raise unavailable()
            ref = EvidenceRef(CaptureScope(workspace, source_id, policy), revision_id)
            expiry = public_record(db, snapshot, ref)
            payload = revoke.get_evidence(source_id, revision_id, db, identity, request, response)
        elif match and match[1] == "inbox/captures":
            Query.model_validate(params)
            capture, payload, _ = inbox.locate_capture(db, reader.settings.revocations, workspace, UUID(match[2]))
            ref = EvidenceRef(CaptureScope(workspace, capture.source_id, capture.policy_ref), capture.revision_id)
            expiry = public_record(db, snapshot, ref)
        elif match and match[1] == "decisions":
            Query.model_validate(params)
            payload = decisions.get_decision(UUID(match[2]), db, identity, request, response)
            if not payload.idea_id or not payload.version:
                raise unavailable()
            expiry = proposal_deadline(db, snapshot, workspace, payload.idea_id, payload.version)
        elif path == "/telegram-batches":
            InboxQuery.model_validate(params)
            # The batch store contains exclusively private-topic material.
            payload = []
        elif path in ("/owner/telegram/card-code", "/owner/telegram/delivery-status"):
            config = reader.settings.personal_bot
            pairing = brief_schedule.current_pairing(db, workspace, config)
            if not config or not pairing:
                raise unavailable()
            selector = select(PersonalBotDelivery).where(
                PersonalBotDelivery.workspace_id == workspace,
                PersonalBotDelivery.bot_id == config.bot_id,
                PersonalBotDelivery.link_id == pairing.link_id,
            )
            if path.endswith("/card-code"):
                code = CardCode.model_validate(params).code.upper()
                if delivery.CARD_CODE.fullmatch(code):
                    saved = db.scalar(selector.where(PersonalBotDelivery.code == code))
                    if not saved:
                        raise unavailable()
                    card_id, version = saved.idea_id, saved.version
                else:
                    alias = db.scalar(select(PersonalBotReceiptCode).where(
                        PersonalBotReceiptCode.code == code,
                        selector.where(PersonalBotDelivery.id == PersonalBotReceiptCode.delivery_id).exists(),
                    ))
                    if not alias:
                        raise unavailable()
                    card_id, version = alias.idea_id, alias.version
                payload = delivery.visible_reference(db, reader.settings.revocations, workspace, card_id, version)
                expiry = proposal_deadline(db, snapshot, workspace, card_id, version)
                if not payload:
                    raise unavailable()
            else:
                Query.model_validate(params)
                status = delivery.StatusView()
                scope = public_sources(db, workspace, snapshot)
                status.source_checked_at = max((
                    source.coverage.checked_at for source in sources.source_views(
                        db, workspace, snapshot, source_ids=list(scope)
                    ) if source.mode != AccessMode.DENY and not source.paused
                    and source.coverage and source.coverage.checked_at
                ), default=None)
                for saved in db.scalars(selector.order_by(PersonalBotDelivery.queued_at.desc()).limit(40)):
                    if permitted_proposal(db, snapshot, workspace, saved.idea_id, saved.version):
                        card = delivery.visible_card(db, reader.settings.revocations, saved)
                        if card:
                            status.delivery = delivery.display_delivery(saved, card, snapshot)
                            expiry = proposal_deadline(db, snapshot, workspace, saved.idea_id, saved.version)
                            break
                payload = status
        elif re.fullmatch(r"/sources/[a-f0-9-]{36}/preview", path):
            Query.model_validate(params)
            source_id = UUID(path.split("/")[2])
            lock_source(db, workspace, source_id)
            if source_id not in public_sources(db, workspace, snapshot):
                raise unavailable()
            source_view = sources.source_view(db, workspace, snapshot, source_id)
            if source_view.private_history or source_view.mode == AccessMode.DENY:
                raise unavailable()
            preview = sources.preview_source(source_id, db, identity, request, response)
            binding = sources.binding_for(db, workspace, source_id)
            source_scope = CaptureScope(workspace, source_id, binding.policy_ref)
            payload = sources.Preview(items=[])
            for preview_item in preview.items:
                ref = EvidenceRef(source_scope, preview_item.revision_id)
                if external(db, ref) and evidence_available(
                    db, snapshot, [ref], AccessMode.REFERENCE, now=datetime.now(UTC)
                ):
                    until = expires_at(db, snapshot, ref)
                    expiry = min(until, expiry) if expiry else until
                    payload.items.append(preview_item)
        elif path == "/owner/telegram/connection":
            Query.model_validate(params)
            config = reader.settings.personal_bot
            if config:
                pairing = brief_schedule.current_pairing(db, workspace, config)
                payload = bot.LinkView(state="linked", link_id=pairing.link_id) if pairing else bot.LinkView(state="unlinked")
            else:
                payload = bot.LinkView(state="unconfigured")
        elif path == "/brief/feedback" or re.fullmatch(r"/brief/feedback/[a-f0-9-]{36}", path):
            options_history = History.model_validate(params)
            history = brief_feedback.receipts(workspace)
            if path != "/brief/feedback":
                history = history.where(brief_feedback.BriefFeedback.id == UUID(path.rsplit("/", 1)[1]))
            if options_history.before:
                history = history.where(brief_feedback.BriefFeedback.sequence < options_history.before)
            items = []
            deadlines = []
            for entry in db.scalars(history.order_by(brief_feedback.BriefFeedback.sequence.desc())):
                content = permitted_proposal(db, snapshot, workspace, entry.idea_id, entry.version)
                if not content or content.source_id != entry.source_id:
                    continue
                deadlines.append(proposal_expiry(db, snapshot, content))
                item = brief_feedback.FeedbackHistoryItem.model_validate(entry)
                item.undone = db.scalar(brief_feedback.receipts(workspace).where(
                    brief_feedback.BriefFeedback.undo_id == entry.id
                )) is not None
                item.title = content.title
                project = db.get(projects.Project, (workspace, entry.project_id))
                item.project_name = project.name if project else None
                items.append(item)
                if len(items) == 25:
                    break
            expiry = min(deadlines, default=None)
            if path != "/brief/feedback":
                if not items:
                    raise unavailable()
                payload = items[0]
            else:
                payload = items
        elif path == "/brief/schedule":
            schedule = Schedule.model_validate(params)
            payload = brief_schedule.read_schedule(db, identity, request, response, schedule.preview_time)
        elif re.fullmatch(r"/brief/schedule/actions/[a-f0-9-]{36}", path):
            Query.model_validate(params)
            payload = brief_schedule.read_receipt(UUID(path.rsplit("/", 1)[1]), db, identity, response)
        elif path == "/research/settings":
            Query.model_validate(params)
            payload = research_api.read_settings(db, identity, response)
        elif path == "/research":
            Board.model_validate(params)
            # TopicWatch is private. Do not report a private board as an empty workspace.
            if db.scalar(select(TopicWatch.source_id).where(TopicWatch.workspace_id == workspace).limit(1)):
                raise unavailable()
            passports = projects.active_confirmed_snapshots(db, workspace)
            payload = board(db, [], snapshot, set(), {str(p.project_id): p.name for p in passports}, [], [], None, 1)
        elif path == "/brief":
            day = Day.model_validate(params)
            scope = public_sources(db, workspace, snapshot)
            for source in sorted(scope):
                lock_source(db, workspace, source)
            start, end = brief.day_bounds(day.day, day.timezone)
            now = datetime.now(UTC)
            cutoff = min(now, end - timedelta(microseconds=1))
            state = brief.BriefCursor(workspace=workspace, day=day.day, timezone=day.timezone,
                                      project=day.project_id, source_scope="", as_of=cutoff, seen={})
            if (day.idea_id is None) != (day.version is None) or (
                day.selected_as_of and not start <= day.selected_as_of <= cutoff
            ):
                raise ValueError("Invalid edition")
            edition = (day.idea_id, day.version) if day.idea_id and day.version else None
            payload, expiry = brief.build_brief(
                db, snapshot, scope, state, now, start, end, selected_event=day.event_id,
                selected_edition=edition, selected_as_of=day.selected_as_of,
            )
            payload.coverage = [item for item in payload.coverage if item.mode != AccessMode.DENY]
            payload.coverage_complete = bool(payload.coverage) and all(
                item.status == "complete" for item in payload.coverage
            )
            for card in [*payload.cards, payload.selected_card]:
                if card:
                    proposal_deadline(db, snapshot, workspace, card.idea_id, card.version)
                    for evidence in card.evidence:
                        if not db.scalar(select(Revision.id).where(
                            Revision.workspace_id == workspace, Revision.id == evidence.revision_id,
                            Revision.source_id == evidence.source_id, Revision.local_only.is_(False),
                            Revision.source_id.in_(scope),
                        )):
                            raise unavailable()
        elif path in ("/sources", "/rss/sources") or match and match[1] in ("sources", "rss/sources"):
            Query.model_validate(params)
            scope = public_sources(db, workspace, snapshot)
            if match:
                scope.intersection_update({UUID(match[2])})
            for source in sorted(scope):
                lock_source(db, workspace, source)
            now = datetime.now(UTC)
            expiry = db.scalar(select(Grant.expires_at).where(
                Grant.workspace_id == workspace, Grant.source_id.in_(scope), Grant.expires_at > now
            ).order_by(Grant.expires_at).limit(1))
            if path.startswith("/rss/"):
                from second_brain.rss_models import RssSubscription
                payload = [rss_sources.view_source(db, snapshot, row, now) for row in db.scalars(
                    select(RssSubscription).where(RssSubscription.workspace_id == workspace,
                                                  RssSubscription.source_id.in_(scope))
                )]
                payload = [item for item in payload if not item.revoked and item.mode != AccessMode.DENY]
            else:
                payload = [item for item in sources.source_views(db, workspace, snapshot, source_ids=list(scope))
                           if item.mode != AccessMode.DENY and not item.private_history]
            if match:
                if not payload:
                    raise unavailable()
                payload = payload[0]
        else:
            raise unavailable()
        check_budget(db.connection())
        page = Page(jsonable_encoder(payload), snapshot.epoch, journal.guard_epoch, expiry)
        page.check_expiry()
        return page


def workspace_read(source: object, data: bytearray, limit: BoundedSemaphore) -> Page:
    if not isinstance(source, Reader) or not limit.acquire(blocking=False):
        raise HTTPException(503)
    try:
        return read_workspace(source, Read.model_validate_json(data))
    finally:
        limit.release()
