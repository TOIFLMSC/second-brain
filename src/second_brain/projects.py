import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from second_brain import codex_projects
from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.db import CodexProjectLink, Db, Project, ProjectSnapshot

router = APIRouter(prefix="/projects")
Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00]+$")
]
Question = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$")
]
Constraint = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]+$")
]


class ProjectDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    question: Question
    goal: Question | None = None
    constraints: list[Constraint] = Field(default_factory=list, max_length=30)


class ProjectView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    question: str
    goal: str | None
    constraints: list[str]
    confirmed_revision: int | None
    draft_dirty: bool
    archived_at: datetime | None

    @field_serializer("archived_at")
    def format_archived_at(self, value: datetime | None) -> datetime | None:
        return value.astimezone(UTC) if value is not None else None


class SnapshotView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    project_id: UUID
    revision: int
    name: str
    question: str
    goal: str | None
    constraints: list[str]
    confirmed_at: datetime

    @field_serializer("confirmed_at")
    def format_confirmed_at(self, value: datetime) -> datetime:
        return value.astimezone(UTC)


def active_confirmed_snapshots(db: Session, workspace_id: UUID) -> Sequence[ProjectSnapshot]:
    return db.scalars(select(ProjectSnapshot).join(Project, and_(
        Project.workspace_id == ProjectSnapshot.workspace_id, Project.id == ProjectSnapshot.project_id,
        Project.confirmed_revision == ProjectSnapshot.revision,
    )).where(Project.workspace_id == workspace_id, Project.archived_at.is_(None)).order_by(Project.id)).all()


def project_digest(snapshot: ProjectSnapshot) -> str:
    fields = [snapshot.name, snapshot.question, snapshot.goal, snapshot.constraints]
    return sha256(dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@router.get("")
def list_projects(db: Db, identity: OwnerIdentity) -> list[ProjectView]:
    projects = db.scalars(
        select(Project).where(Project.workspace_id == identity.workspace_id)
        .order_by(Project.name, Project.id)
    )
    return [ProjectView.model_validate(project) for project in projects]


@router.post("", status_code=201)
def create_project(body: ProjectDraft, db: Db, identity: MutationIdentity) -> ProjectView:
    project = Project(
        workspace_id=identity.workspace_id, id=uuid4(), confirmed_revision=None,
        name=body.name, question=body.question, goal=body.goal, constraints=body.constraints,
        draft_dirty=False,
    )
    db.add(project)
    result = ProjectView.model_validate(project)
    db.commit()
    return result


def lock_project(db: Session, workspace_id: UUID, project_id: UUID) -> Project:
    project = db.scalar(
        select(Project).where(
            Project.workspace_id == workspace_id, Project.id == project_id
        ).with_for_update().execution_options(populate_existing=True)
    )
    if project is None:
        raise HTTPException(404, "Project not found")
    return project


def confirmed_snapshot(db: Session, project: Project) -> ProjectSnapshot | None:
    if project.confirmed_revision is None:
        return None
    snapshot = db.get(
        ProjectSnapshot, (project.workspace_id, project.id, project.confirmed_revision)
    )
    if snapshot is None:
        raise RuntimeError("Confirmed project snapshot is missing")
    return snapshot


def require_active_project(project: Project) -> None:
    if project.archived_at is not None:
        raise HTTPException(409, {"code": "project_archived"})


@router.put("/{project_id}")
def edit_project(
    project_id: UUID, body: ProjectDraft, db: Db, identity: MutationIdentity
) -> ProjectView:
    project = lock_project(db, identity.workspace_id, project_id)
    require_active_project(project)
    snapshot = confirmed_snapshot(db, project)
    project.name = body.name
    project.question = body.question
    project.goal = body.goal
    project.constraints = body.constraints
    project.draft_dirty = snapshot is not None and (
        snapshot.name, snapshot.question, snapshot.goal, snapshot.constraints
    ) != (body.name, body.question, body.goal, body.constraints)
    view = ProjectView.model_validate(project)
    db.commit()
    return view


@router.post("/{project_id}/archive")
def archive_project(project_id: UUID, db: Db, identity: MutationIdentity) -> ProjectView:
    project = lock_project(db, identity.workspace_id, project_id)
    if project.archived_at is None:
        project.archived_at = datetime.now(UTC)
    view = ProjectView.model_validate(project)
    db.commit()
    return view


@router.post("/{project_id}/confirm", status_code=201)
def confirm_project(
    project_id: UUID, db: Db, identity: MutationIdentity, response: Response
) -> SnapshotView:
    project = lock_project(db, identity.workspace_id, project_id)
    snapshot = confirmed_snapshot(db, project)
    if snapshot is not None and not project.draft_dirty:
        response.status_code = 200
        return SnapshotView.model_validate(snapshot)
    require_active_project(project)
    revision = (project.confirmed_revision or 0) + 1
    snapshot = ProjectSnapshot(
        workspace_id=identity.workspace_id, project_id=project.id, revision=revision,
        name=project.name, question=project.question, goal=project.goal, constraints=project.constraints,
        confirmed_at=datetime.now(UTC),
    )
    db.add(snapshot)
    project.confirmed_revision = revision
    project.draft_dirty = False
    result = SnapshotView.model_validate(snapshot)
    db.commit()
    return result


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[Annotated[str, StringConstraints(min_length=1, max_length=128)]] = Field(min_length=1, max_length=2000)


def available(request: Request) -> list[codex_projects.CodexProject]:
    config = request.app.state.settings.codex_discovery
    if not config:
        raise HTTPException(503, "Codex discovery unavailable")
    try:
        items = asyncio.run(codex_projects.read_codex_projects(config))
        if len({p.id for p in items}) != len(items):
            raise ValueError("Duplicate identities")
        return items
    except (OSError, TimeoutError, ValueError, TypeError, NotImplementedError):
        raise HTTPException(503, "Codex catalog unavailable") from None


@router.get("/codex")
def catalog(request: Request, db: Db, identity: OwnerIdentity) -> dict:
    items = available(request)
    links = {r.codex_id: r.project_id for r in db.scalars(select(CodexProjectLink).where(
        CodexProjectLink.workspace_id == identity.workspace_id))}
    projects = {p.id: p for p in db.scalars(select(Project).where(Project.workspace_id == identity.workspace_id))}
    rows = []
    for item in items:
        target = links.get(item.id) or request.app.state.settings.codex_discovery.bindings.get(item.id)
        project = projects.get(target) if target else None
        state = ("new" if not project else "excluded" if project.archived_at else
                 "active" if project.confirmed_revision else "draft")
        rows.append({"id": item.id, "name": item.name, "state": state,
                     "description": project.goal if project else item.description,
                     "project": project.id if project else None,
                     "folder": item.roots[0].name if item.roots else None})
    return {"items": rows}


@router.post("/codex")
def include_projects(body: Selection, request: Request, db: Db, identity: MutationIdentity) -> dict:
    chosen = set(body.ids)
    items = [i for i in available(request) if i.id in chosen]
    if len(items) != len(chosen) or len(chosen) != len(body.ids):
        raise HTTPException(409, "Reload the Codex catalog")
    try:
        codex_projects.apply_projects(db, identity.workspace_id, items,
                                      request.app.state.settings.codex_discovery.bindings,
                                      activate_new=True, selected=True)
        db.commit()
    except ValueError:
        raise HTTPException(409, "Codex identity conflict") from None
    return {"included": len(chosen)}


@router.post("/{project_id}/restore")
def restore_project(project_id: UUID, db: Db, identity: MutationIdentity) -> ProjectView:
    project = lock_project(db, identity.workspace_id, project_id)
    project.archived_at = None
    result = ProjectView.model_validate(project)
    db.commit()
    return result
