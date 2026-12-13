"""Resolve the project and order its journal entries for the personal bot."""

from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from second_brain.capture_models import PilotSourceGrant
from second_brain.db import Project, ProjectSnapshot
from second_brain.decision_models import Decision, Idea
from second_brain.decisions import receipt_rows
from second_brain.source_access import lock_source


def confirmed_projects(workspace_id: UUID) -> Select[tuple[UUID, str]]:
    return select(Project.id, ProjectSnapshot.name).join(
        ProjectSnapshot, (ProjectSnapshot.workspace_id == Project.workspace_id)
        & (ProjectSnapshot.project_id == Project.id) & (ProjectSnapshot.revision == Project.confirmed_revision),
    ).where(Project.workspace_id == workspace_id)


def confirmed_name(db: Session, workspace_id: UUID, project_id: UUID) -> str | None:
    row = db.execute(confirmed_projects(workspace_id).where(Project.id == project_id)).one_or_none()
    return row.name if row is not None else None


def resolve_project(db: Session, workspace_id: UUID, name: str) -> UUID | None:
    key = name.casefold()
    matches = [pid for pid, candidate in db.execute(confirmed_projects(workspace_id)) if candidate.casefold() == key]
    return matches[0] if len(matches) == 1 else None


def locked_receipts(db: Session, anchor: Idea, project_id: UUID | None) -> Select[tuple[Decision, Idea]]:
    receipts = receipt_rows(anchor.workspace_id).where(
        Idea.project_id == project_id,
        ~select(PilotSourceGrant.source_id).where(
            PilotSourceGrant.workspace_id == Idea.workspace_id, PilotSourceGrant.source_id == Idea.source_id,
        ).exists(),
    )
    if project_id is None:
        lock_source(db, anchor.workspace_id, anchor.source_id)
        return receipts
    sources = set(db.scalars(receipts.with_only_columns(Idea.source_id).distinct()))
    for source_id in sorted(sources | {anchor.source_id}):
        lock_source(db, anchor.workspace_id, source_id)
    # A proposal on a brand new source can arrive after this source snapshot.
    return receipts.where(Idea.source_id.in_(sources)).order_by(Decision.decided_at.desc(), Decision.id.desc())
