"""Read through the local policies, then project only display fields."""

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID

from fastapi import Request, Response
from sqlalchemy import Connection, create_engine, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from second_brain.auth import Identity
from second_brain.capture_models import Capture, Revision, Source
from second_brain.db import Owner
from second_brain.decision_models import ProposalContent
from second_brain.decisions import list_decisions
from second_brain.inbox import InboxItem, capture_view, list_inbox
from second_brain.policy import AccessMode, CaptureScope, EvidenceRef
from second_brain.projects import list_projects
from second_brain.retention_access import proposal_uses_media, retention_observed
from second_brain.retention_policy import RetentionUse, deadline
from second_brain.revocation_journal import JournalSnapshot
from second_brain.revoke import checked_journal, evidence_available, proposal_available
from second_brain.settings import Settings, local_database_url
from second_brain.source_access import load_grant

Section = Literal["inbox", "projects", "decisions"]
Record = dict[str, str]
READ_TIMEOUT = 12.0


@dataclass(frozen=True)
class Page:
    records: Any
    epoch: int
    guard_epoch: Callable[[int], AbstractContextManager[None]]
    valid_until: datetime | None = None

    def check_expiry(self) -> None:
        if self.valid_until is not None and datetime.now(UTC) >= self.valid_until:
            raise RuntimeError("Access expired while preparing the response")


def check_budget(connection: Connection, *args: object) -> None:
    if time.monotonic() >= connection.info.get("portal_deadline", float("inf")):
        raise TimeoutError("Portal read deadline exceeded")


def expires_at(
    db: Session, snapshot: JournalSnapshot, ref: EvidenceRef, proposal: ProposalContent | None = None
) -> datetime:
    """Limit delivery to the exact grant and shortest applicable retention window."""
    grant = load_grant(db, ref.scope)
    if grant is None:
        raise RuntimeError("Grant disappeared")
    expiry = grant.expires_at
    if not snapshot.retention:
        return expiry
    kind, observed = db.execute(
        select(Source.kind, retention_observed(snapshot, Revision)).select_from(Revision).join(
            Source, (Source.workspace_id == Revision.workspace_id) & (Source.id == Revision.source_id)
        ).where(
            Revision.workspace_id == ref.scope.workspace_id,
            Revision.source_id == ref.scope.source_id,
            Revision.policy_ref == ref.scope.policy_ref,
            Revision.id == ref.revision_id,
        )
    ).one()
    use: RetentionUse = "material"
    if proposal is not None:
        media = db.scalar(select(proposal_uses_media()).select_from(ProposalContent).where(
            ProposalContent.workspace_id == proposal.workspace_id,
            ProposalContent.idea_id == proposal.idea_id,
            ProposalContent.version == proposal.version,
        ))
        use = "media_derived" if media else "derived"
    until = deadline(snapshot.retention, observed, "telegram" if kind == "telegram" else "manual", use)
    return min(expiry, until) if until is not None else expiry


def proposal_expiry(db: Session, snapshot: JournalSnapshot, content: ProposalContent) -> datetime:
    ref = EvidenceRef(
        CaptureScope(content.workspace_id, content.source_id, content.policy_ref), content.revision_id
    )
    return expires_at(db, snapshot, ref, content)


def external(db: Session, ref: EvidenceRef) -> bool:
    scope = ref.scope
    return db.scalar(select(Revision.id).join(
        Source, (Source.workspace_id == Revision.workspace_id) & (Source.id == Revision.source_id)
    ).where(
        Source.is_public.is_(True),
        Revision.workspace_id == scope.workspace_id,
        Revision.source_id == scope.source_id,
        Revision.policy_ref == scope.policy_ref,
        Revision.id == ref.revision_id,
        Revision.local_only.is_(False),
    )) is not None


def permitted_proposal(
    db: Session, snapshot: JournalSnapshot, workspace: UUID, idea: UUID, version: int
) -> ProposalContent | None:
    content = db.get(ProposalContent, (workspace, idea, version))
    if content is None:
        return None
    ref = EvidenceRef(
        CaptureScope(workspace, content.source_id, content.policy_ref), content.revision_id
    )
    if external(db, ref) and proposal_available(db, snapshot, content, now=datetime.now(UTC)):
        return content
    return None


def inbox_record(
    db: Session, snapshot: JournalSnapshot, workspace: UUID, item: InboxItem
) -> tuple[Record, datetime] | None:
    date = item.occurred_at.isoformat()
    if item.kind == "idea":
        if item.proposal_version is None:
            return None
        content = permitted_proposal(db, snapshot, workspace, item.id, item.proposal_version)
        if content is None or content.revision_id != item.revision_id:
            return None
        return {
            "title": content.title, "summary": content.summary,
            "detail": content.next_step, "date": date,
        }, proposal_expiry(db, snapshot, content)
    capture = db.scalars(select(Capture).where(
        Capture.workspace_id == workspace,
        Capture.id == item.id,
        Capture.revision_id == item.revision_id,
    )).one_or_none()
    if capture is None:
        return None
    ref = EvidenceRef(
        CaptureScope(workspace, capture.source_id, capture.policy_ref), capture.revision_id
    )
    if not external(db, ref) or not evidence_available(
        db, snapshot, [ref], AccessMode.REFERENCE, now=datetime.now(UTC)
    ):
        return None
    result = capture_view(db, snapshot, capture, include_note=True)
    if result is None:
        return None
    view = result[0]
    return {
        "title": view.title or ("Заметка" if view.note else "Ссылка"),
        "summary": view.note or "Доступна только ссылка на источник.",
        "date": date,
    }, expires_at(db, snapshot, ref)


class Reader:
    def __init__(self, settings: Settings, *, read_only: bool = True):
        self.settings = settings
        url = local_database_url(settings.database_url)
        options = f"{url.query.get('options', '')} -cstatement_timeout=5000 -clock_timeout=2000"
        self.engine = create_engine(
            url.difference_update_query(("options",)),
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"connect_timeout": 4, "options": options.strip()},
        ).execution_options(postgresql_readonly=read_only)
        self.read_only = read_only
        event.listen(self.engine, "before_cursor_execute", check_budget)

    @contextmanager
    def transaction(self) -> Iterator[tuple[Session, Identity, Request]]:
        context = SimpleNamespace(state=SimpleNamespace(settings=self.settings))
        request = Request({"type": "http", "app": context})
        stop_at = time.monotonic() + READ_TIMEOUT
        with self.engine.connect() as connection:
            connection.info["portal_deadline"] = stop_at
            if not self.read_only:
                connection.begin()
            with Session(connection, autoflush=False) as db:
                if db.scalar(text("SHOW transaction_read_only")) != ("on" if self.read_only else "off"):
                    raise RuntimeError("Unexpected transaction mode")
                workspace = db.scalars(select(Owner.workspace_id)).one()
                identity = Identity(workspace, "", "")
                yield db, identity, request

    def read(self, section: Section) -> Page:
        response = Response()
        with self.transaction() as (db, identity, request):
            workspace = identity.workspace_id
            journal, initial = checked_journal(db, self.settings.revocations, workspace)
            records: list[Record] = []
            expiries: list[datetime] = []
            if section == "projects":
                for project in list_projects(db, identity):
                    records.append({
                        "title": project.name,
                        "summary": project.question,
                        "detail": project.goal or "",
                    })
            elif section == "inbox":
                cursor = None
                while len(records) < 40:
                    page = list_inbox(db, identity, request, response, cursor=cursor)
                    _, snapshot = checked_journal(db, self.settings.revocations, workspace)
                    for item in page.items:
                        entry = inbox_record(db, snapshot, workspace, item)
                        if entry:
                            record, expiry = entry
                            records.append(record)
                            expiries.append(expiry)
                            if len(records) == 40:
                                break
                    if page.next_cursor is None:
                        break
                    if page.next_cursor == cursor:
                        raise RuntimeError("Inbox cursor did not advance")
                    cursor = page.next_cursor
            elif section == "decisions":
                decisions = list_decisions(db, identity, request, response)
                _, snapshot = checked_journal(db, self.settings.revocations, workspace)
                for decision in decisions:
                    if decision.idea_id is None or decision.version is None:
                        continue
                    content = permitted_proposal(
                        db, snapshot, workspace, decision.idea_id, decision.version
                    )
                    if content is not None:
                        expiries.append(proposal_expiry(db, snapshot, content))
                        records.append({
                            "title": decision.title or "",
                            "summary": decision.reason or "",
                            "detail": decision.return_condition or "",
                            "date": decision.decided_at.isoformat(),
                        })
            else:
                raise ValueError("Unknown section")
            # Fail closed if the journal advanced during projection.
            with journal.guard_epoch(initial.epoch):
                check_budget(db.connection())
                result = Page(records, initial.epoch, journal.guard_epoch, min(expiries, default=None))
                result.check_expiry()
                return result
