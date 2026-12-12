from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer
from sqlalchemy import select

from second_brain.auth import MutationIdentity, OwnerIdentity
from second_brain.db import Db, Project, ProjectSnapshot

router = APIRouter(prefix="/projects")
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Constraint = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ProjectDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    question: Question
    constraints: list[Constraint] = Field(default_factory=list, max_length=30)


class ProjectView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    question: str
    constraints: list[str]
    confirmed_revision: int | None


class SnapshotView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    project_id: UUID
    revision: int
    name: str
    question: str
    constraints: list[str]
    confirmed_at: datetime

    @field_serializer("confirmed_at")
    def format_confirmed_at(self, value: datetime) -> datetime:
        return value.astimezone(UTC)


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
        name=body.name, question=body.question, constraints=body.constraints,
    )
    db.add(project)
    result = ProjectView.model_validate(project)
    db.commit()
    return result


@router.post("/{project_id}/confirm", status_code=201)
def confirm_project(
    project_id: UUID, db: Db, identity: MutationIdentity, response: Response
) -> SnapshotView:
    project = db.scalar(
        select(Project).where(
            Project.workspace_id == identity.workspace_id, Project.id == project_id
        ).with_for_update()
    )
    if project is None:
        raise HTTPException(404, "Project not found")
    if project.confirmed_revision is not None:
        snapshot = db.get(
            ProjectSnapshot, (identity.workspace_id, project.id, project.confirmed_revision)
        )
        if snapshot is None:
            raise RuntimeError("Confirmed project snapshot is missing")
        response.status_code = 200
        return SnapshotView.model_validate(snapshot)
    snapshot = ProjectSnapshot(
        workspace_id=identity.workspace_id, project_id=project.id, revision=1,
        name=project.name, question=project.question, constraints=project.constraints,
        confirmed_at=datetime.now(UTC),
    )
    db.add(snapshot)
    project.confirmed_revision = 1
    result = SnapshotView.model_validate(snapshot)
    db.commit()
    return result
