"""Window-bound owner session, using the existing material and retention rules."""
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import event as sql_event
from sqlalchemy.orm import Session

from second_brain.auth import active_owner_session, digest
from second_brain.decision_models import ProposalContent
from second_brain.policy import EvidenceRef
from second_brain.revocation_journal import JournalSnapshot

from .reader import expires_at


class RemoteOwner:
    def __init__(self, token: str, current: Callable[[], bool]):
        self.token = token
        self.current = current
        self.until = datetime.max.replace(tzinfo=UTC)

    def observe(self, db: Session, snapshot: JournalSnapshot, ref: EvidenceRef,
                proposal: ProposalContent | None = None) -> None:
        self.until = min(self.until, expires_at(db, snapshot, ref, proposal))

    def bind(self, db: Session) -> None:
        active_owner_session(db, digest(self.token))
        db.info["remote_owner"] = self

        @sql_event.listens_for(db, "before_commit")
        def guard(_: Session) -> None:
            if not self.current() or self.until <= datetime.now(UTC):
                raise HTTPException(401, "Window closed")

    def allowed(self, group: dict) -> bool:
        for event in group["events"]:
            ids = set(event["_messages"])
            citations = (event.get("result") or {}).get("citations", [])
            if (event["anchor"] not in ids or not set(event["entry_ids"]) <= ids
                    or any(c["message_id"] not in ids for c in citations)):
                return False
        return True
