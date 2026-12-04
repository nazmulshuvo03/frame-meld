import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from jhalmo.auth.deps import CurrentUser
from jhalmo.db import get_session
from jhalmo.projects import service
from jhalmo.projects.schemas import (
    ProjectCreate,
    ProjectDetail,
    ProjectOut,
    ProjectRename,
    StoryOut,
    StorySave,
)

router = APIRouter(prefix="/projects", tags=["projects"])

Db = Annotated[DbSession, Depends(get_session)]


def _not_found() -> HTTPException:
    """A fresh instance per raise.

    A module-level HTTPException would accumulate tracebacks — raising an
    instance that already has a __traceback__ appends to the chain — and
    each retained frame holds that request's session and user. 404 is the
    most frequently hit path here, so that grows without bound.
    """
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")


def _conflict() -> HTTPException:
    """A fresh instance per raise — see _not_found."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="This Project was edited somewhere else. Reload to get the latest version.",
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ProjectOut)
async def create_project(payload: ProjectCreate, user: CurrentUser, db: Db):
    project = await service.create_project(db, user.id, payload.title)
    await db.commit()
    return project


@router.get("", response_model=list[ProjectOut])
async def list_projects(user: CurrentUser, db: Db):
    return await service.list_projects(db, user.id)


@router.get("/{project_id}", response_model=ProjectDetail)
async def get_project(project_id: uuid.UUID, user: CurrentUser, db: Db):
    project = await service.get_project(db, user.id, project_id)
    if project is None:
        raise _not_found()
    return project


@router.patch("/{project_id}", response_model=ProjectOut)
async def rename_project(project_id: uuid.UUID, payload: ProjectRename, user: CurrentUser, db: Db):
    project = await service.rename_project(db, user.id, project_id, payload.title)
    if project is None:
        raise _not_found()
    await db.commit()
    return project


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(project_id: uuid.UUID, user: CurrentUser, db: Db) -> None:
    if not await service.soft_delete_project(db, user.id, project_id):
        raise _not_found()
    await db.commit()


@router.put("/{project_id}/story", response_model=StoryOut)
async def save_story(project_id: uuid.UUID, payload: StorySave, user: CurrentUser, db: Db):
    try:
        story = await service.save_story(
            db, user.id, project_id, payload.text, payload.if_content_hash
        )
    except service.StoryConflict:
        # No commit: the session is rolled back by get_session's context
        # manager, so nothing the refused save touched reaches the database.
        raise _conflict() from None
    if story is None:
        raise _not_found()
    await db.commit()
    return story
