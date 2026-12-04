import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from jhalmo.models.project import Project, ProjectStage, ProjectStatus, Story
from jhalmo.models.user import User


async def _make_user(db) -> User:
    user = User(email="m@example.com", password_hash="x")
    db.add(user)
    await db.flush()
    return user


async def test_project_defaults_to_story_stage_and_draft_status(db):
    user = await _make_user(db)
    project = Project(user_id=user.id, title="Untitled Project")
    db.add(project)
    await db.flush()

    assert project.stage == ProjectStage.STORY
    assert project.status == ProjectStatus.DRAFT
    assert project.deleted_at is None
    assert project.created_at is not None


async def test_story_is_one_to_one_with_project(db):
    user = await _make_user(db)
    project = Project(user_id=user.id, title="A Project")
    db.add(project)
    await db.flush()

    db.add(Story(project_id=project.id, text="Once upon a time", content_hash="abc"))
    await db.flush()

    db.add(Story(project_id=project.id, text="A second story", content_hash="def"))
    with pytest.raises(IntegrityError):
        await db.flush()


async def test_stage_rejects_a_value_outside_the_enum(db):
    user = await _make_user(db)
    db.add(Project(user_id=user.id, title="Bad", stage="nonsense"))
    with pytest.raises((IntegrityError, LookupError, ValueError)):
        await db.flush()


async def test_stage_check_constraint_exists_in_the_database(db):
    """Proves the database itself refuses a bad stage, independently of the ORM.

    The Python-level test above also depends on this CHECK constraint —
    SQLAlchemy passes plain-string enum values through untouched when
    validate_strings is False, so it never raises at bind time. But it
    accepts several exception types, so it cannot say which layer refused
    and would stay green if enforcement silently moved into Python. This
    one pins the database.
    """
    user = await _make_user(db)
    with pytest.raises(IntegrityError):
        await db.execute(
            text(
                "INSERT INTO projects (id, user_id, title, stage, status,"
                " moderation_state, aspect_ratio, created_at, updated_at)"
                " VALUES (gen_random_uuid(), :uid, 'Bad', 'nonsense', 'draft',"
                " 'pending', '16:9', now(), now())"
            ),
            {"uid": user.id},
        )


async def test_deleting_a_project_cascades_to_its_story(db):
    """Hard deletes only ever happen in tests and admin cleanup, but the
    FK must not leave orphaned stories behind when they do."""
    user = await _make_user(db)
    project = Project(user_id=user.id, title="Doomed")
    db.add(project)
    await db.flush()
    db.add(Story(project_id=project.id, text="text", content_hash="abc"))
    await db.flush()
    project_id = project.id

    # Load the relationship before deleting: under asyncio, an ORM cascade
    # over an unloaded relationship raises MissingGreenlet.
    loaded = (
        await db.execute(
            select(Project).options(selectinload(Project.story)).where(Project.id == project_id)
        )
    ).scalar_one()

    await db.delete(loaded)
    await db.flush()

    orphan = (
        await db.execute(select(Story).where(Story.project_id == project_id))
    ).scalar_one_or_none()
    assert orphan is None
