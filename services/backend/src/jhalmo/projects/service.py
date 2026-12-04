import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession as DbSession
from sqlalchemy.orm import selectinload

from jhalmo.models.project import Project, Story
from jhalmo.script.hashes import content_hash_for_story
from jhalmo.staleness import recompute_staleness


class StoryConflict(Exception):
    """The caller's `if_content_hash` no longer matches what is stored.

    An exception rather than a sentinel return, because the caller has three
    outcomes to tell apart — saved, no such Project, someone else got there
    first — and a `Story | None` return can only carry two.
    """


async def create_project(db: DbSession, user_id: uuid.UUID, title: str) -> Project:
    # created_at and updated_at are set explicitly rather than left to the
    # columns' server_default=func.now(). Postgres's now() is frozen for the
    # whole transaction, so two Projects created in the same transaction (as
    # happens in tests) would otherwise share a created_at and leave
    # "newest first" ordering undefined between them.
    #
    # Both come from one value so a new Project cannot show updated_at before
    # created_at if the app and database clocks differ. The server defaults
    # stay in place as the fallback for any other insert path.
    now = datetime.now(UTC)
    project = Project(user_id=user_id, title=title, created_at=now, updated_at=now)
    db.add(project)
    await db.flush()

    # Every Project has a Story from birth, so the editor never has to handle
    # a missing one.
    db.add(Story(project_id=project.id, text="", content_hash=content_hash_for_story("")))
    await db.flush()
    return project


async def list_projects(db: DbSession, user_id: uuid.UUID) -> list[Project]:
    result = await db.execute(
        select(Project)
        .where(Project.user_id == user_id, Project.deleted_at.is_(None))
        # id as a tie-break makes this a total order independent of clock
        # resolution, rather than relying purely on wall-clock created_at.
        .order_by(Project.created_at.desc(), Project.id.desc())
    )
    return list(result.scalars().all())


async def get_project(db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID) -> Project | None:
    result = await db.execute(
        select(Project)
        .options(selectinload(Project.story))
        .where(Project.id == project_id, Project.user_id == user_id, Project.deleted_at.is_(None))
    )
    return result.scalar_one_or_none()


async def rename_project(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, title: str
) -> Project | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None
    project.title = title
    # Assigned explicitly so onupdate=func.now() does not apply. Every
    # timestamp in this service comes from the app clock, because
    # created_at does; func.now() is transaction-scoped and would be
    # earlier than a created_at taken later in the same transaction.
    project.updated_at = datetime.now(UTC)
    await db.flush()
    return project


async def soft_delete_project(db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID) -> bool:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return False
    project.deleted_at = project.updated_at = datetime.now(UTC)
    await db.flush()
    return True


async def save_story(
    db: DbSession,
    user_id: uuid.UUID,
    project_id: uuid.UUID,
    text: str,
    if_content_hash: str | None = None,
) -> Story | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None

    # get_project already eager-loaded this via selectinload, so no second
    # query is needed. A Project with no Story returns None rather than
    # raising, so it becomes a 404 instead of a 500.
    story = project.story
    if story is None:
        return None

    # Checked after the ownership funnel, never before: a precondition
    # failure on someone else's Project would confirm that Project exists.
    # Optional because the first save after a page load has nothing to
    # compare against yet.
    if if_content_hash is not None and if_content_hash != story.content_hash:
        raise StoryConflict

    now = datetime.now(UTC)
    story.text = text
    story.content_hash = content_hash_for_story(text)
    story.updated_at = now
    # Editing a Project's story updates the Project. The dashboard renders
    # "updated {project.updated_at}" on every card, so without this a user
    # who writes for an hour still sees their Project labelled with its
    # creation date.
    project.updated_at = now
    await db.flush()

    # The story is the root of the dependency graph, so its edit is the one
    # event that can invalidate anything downstream. Run here rather than in
    # the router so no future caller can forget.
    await recompute_staleness(db, project_id)
    return story
