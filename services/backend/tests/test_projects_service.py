import uuid

from sqlalchemy import select

from jhalmo.models.project import Project, ProjectStage
from jhalmo.models.user import User
from jhalmo.projects.service import (
    create_project,
    get_project,
    list_projects,
    rename_project,
    save_story,
    soft_delete_project,
)
from jhalmo.script.hashes import content_hash_for_story


async def _make_user(db, email) -> User:
    user = User(email=email, password_hash="x")
    db.add(user)
    await db.flush()
    return user


async def test_create_project_also_creates_an_empty_story(db):
    user = await _make_user(db, "a@example.com")
    created = await create_project(db, user.id, "My First Project")

    project = await get_project(db, user.id, created.id)
    assert project is not None
    assert project.title == "My First Project"
    assert project.stage == ProjectStage.STORY
    assert project.story is not None
    assert project.story.text == ""
    assert project.story.content_hash == content_hash_for_story("")


async def test_list_projects_returns_newest_first(db):
    user = await _make_user(db, "b@example.com")
    first = await create_project(db, user.id, "First")
    second = await create_project(db, user.id, "Second")

    projects = await list_projects(db, user.id)
    assert [m.id for m in projects] == [second.id, first.id]


async def test_list_projects_excludes_other_users_projects(db):
    alice = await _make_user(db, "alice@example.com")
    bob = await _make_user(db, "bob@example.com")
    await create_project(db, alice.id, "Alice's Project")

    assert await list_projects(db, bob.id) == []


async def test_list_projects_excludes_soft_deleted(db):
    user = await _make_user(db, "c@example.com")
    keep = await create_project(db, user.id, "Keep")
    drop = await create_project(db, user.id, "Drop")

    assert await soft_delete_project(db, user.id, drop.id) is True

    projects = await list_projects(db, user.id)
    assert [m.id for m in projects] == [keep.id]


async def test_get_project_returns_none_for_another_users_project(db):
    alice = await _make_user(db, "alice2@example.com")
    bob = await _make_user(db, "bob2@example.com")
    project = await create_project(db, alice.id, "Private")

    assert await get_project(db, bob.id, project.id) is None


async def test_get_project_returns_none_for_an_unknown_id(db):
    user = await _make_user(db, "d@example.com")
    assert await get_project(db, user.id, uuid.uuid4()) is None


async def test_soft_delete_does_not_remove_the_row(db):
    user = await _make_user(db, "e@example.com")
    project = await create_project(db, user.id, "Doomed")
    project_id = project.id

    await soft_delete_project(db, user.id, project_id)

    assert await get_project(db, user.id, project_id) is None

    # Expire the instance so the assertion below re-reads from Postgres
    # rather than from the identity map — the point of a soft delete is
    # that the row is still there.
    db.expire(project)
    surviving = (
        await db.execute(select(Project).where(Project.id == project_id))
    ).scalar_one_or_none()
    assert surviving is not None
    assert surviving.deleted_at is not None


async def test_soft_delete_returns_false_for_another_users_project(db):
    alice = await _make_user(db, "alice3@example.com")
    bob = await _make_user(db, "bob3@example.com")
    project = await create_project(db, alice.id, "Alice's")

    assert await soft_delete_project(db, bob.id, project.id) is False


async def test_rename_project_changes_the_title(db):
    user = await _make_user(db, "f@example.com")
    project = await create_project(db, user.id, "Old Name")
    user_id, project_id = user.id, project.id

    renamed = await rename_project(db, user_id, project_id, "New Name")
    assert renamed is not None
    assert renamed.title == "New Name"

    # Expire so this reload comes from Postgres rather than returning the
    # same in-memory instance rename_project already mutated — see
    # test_soft_delete_does_not_remove_the_row for why that distinction
    # matters with expire_on_commit=False and a shared test session. The ids
    # were captured above rather than read off `user`/`project` afterwards:
    # under the async ORM, reading an expired attribute triggers an implicit
    # (unawaited) reload and raises MissingGreenlet.
    db.expire_all()
    reloaded = await get_project(db, user_id, project_id)
    assert reloaded is not None
    assert reloaded.title == "New Name"


async def test_save_story_stores_the_text_and_its_hash(db):
    user = await _make_user(db, "g@example.com")
    project = await create_project(db, user.id, "Storied")
    user_id, project_id = user.id, project.id

    story = await save_story(db, user_id, project_id, "Once upon a time")
    assert story is not None

    db.expire_all()
    reloaded = await get_project(db, user_id, project_id)
    assert reloaded.story.text == "Once upon a time"
    assert reloaded.story.content_hash == content_hash_for_story("Once upon a time")


async def test_save_story_is_idempotent_for_unchanged_text(db):
    """Autosave fires often. Re-saving identical text must produce an
    identical hash, so that M2's staleness check sees no change."""
    user = await _make_user(db, "h@example.com")
    project = await create_project(db, user.id, "Same")
    user_id, project_id = user.id, project.id

    first = await save_story(db, user_id, project_id, "unchanged")
    first_hash = first.content_hash
    await save_story(db, user_id, project_id, "unchanged")

    db.expire_all()
    reloaded = await get_project(db, user_id, project_id)
    assert reloaded.story.content_hash == first_hash


async def test_save_story_changes_the_hash_when_the_text_changes(db):
    user = await _make_user(db, "i@example.com")
    project = await create_project(db, user.id, "Changing")
    user_id, project_id = user.id, project.id

    first = await save_story(db, user_id, project_id, "version one")
    first_hash = first.content_hash
    await save_story(db, user_id, project_id, "version two")

    db.expire_all()
    reloaded = await get_project(db, user_id, project_id)
    assert reloaded.story.content_hash != first_hash


async def test_rename_project_returns_none_for_another_users_project(db):
    alice = await _make_user(db, "alice6@example.com")
    bob = await _make_user(db, "bob6@example.com")
    project = await create_project(db, alice.id, "Alice's")

    assert await rename_project(db, bob.id, project.id, "Intruder") is None


async def test_save_story_returns_none_for_another_users_project(db):
    alice = await _make_user(db, "alice4@example.com")
    bob = await _make_user(db, "bob4@example.com")
    project = await create_project(db, alice.id, "Alice's")

    assert await save_story(db, bob.id, project.id, "intruder") is None
