import uuid

from sqlalchemy import select

import jhalmo.projects.service as projects_service
from jhalmo.credits.pricing import QUOTES
from jhalmo.models.job import Job, JobKind
from jhalmo.models.project import Story
from jhalmo.moderation.service import Verdict
from jhalmo.worker import run_expand_story

PREMISE = (
    "A lighthouse keeper named Ada finds a stranger, Tomas, washed up on her rocks. "
    "He claims to be her brother."
)
EXPAND_QUOTE = QUOTES[JobKind.EXPAND_STORY]


async def _project(client) -> str:
    created = await client.post("/projects", json={"title": "T"})
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _balance(client) -> int:
    return (await client.get("/credits")).json()["balance"]


async def _story(db, project_id: str) -> Story:
    db.expire_all()
    return (
        await db.execute(select(Story).where(Story.project_id == uuid.UUID(project_id)))
    ).scalar_one()


async def _expand(client, project_id: str, premise=PREMISE, replace=False):
    return await client.post(
        f"/projects/{project_id}/story/expand", json={"premise": premise, "replace": replace}
    )


async def test_expanding_writes_story_and_keeps_premise(logged_in, db):
    project_id = await _project(logged_in)
    response = await _expand(logged_in, project_id)
    assert response.status_code == 202, response.text

    outcome = await run_expand_story(db, uuid.UUID(response.json()["id"]))
    assert outcome.state.value == "succeeded"
    await db.commit()

    story = await _story(db, project_id)
    assert story.text.strip()
    assert "Ada" in story.text
    assert story.premise == PREMISE

    body = (await logged_in.get(f"/projects/{project_id}")).json()["story"]
    assert body["premise"] == PREMISE
    assert body["text"] == story.text


async def test_expanding_over_existing_text_needs_replace(logged_in, db):
    project_id = await _project(logged_in)
    saved = await logged_in.put(f"/projects/{project_id}/story", json={"text": "Mine."})
    assert saved.status_code == 200

    response = await _expand(logged_in, project_id)
    assert response.status_code == 409
    story = await _story(db, project_id)
    assert story.text == "Mine."
    assert story.premise == ""

    replaced = await _expand(logged_in, project_id, replace=True)
    assert replaced.status_code == 202, replaced.text


async def test_expanding_holds_and_settles_5_credits(logged_in, db):
    assert EXPAND_QUOTE == 5
    project_id = await _project(logged_in)
    before = await _balance(logged_in)

    response = await _expand(logged_in, project_id)
    assert response.status_code == 202
    assert await _balance(logged_in) == before - EXPAND_QUOTE

    await run_expand_story(db, uuid.UUID(response.json()["id"]))
    await db.commit()
    assert await _balance(logged_in) == before - EXPAND_QUOTE


async def test_expanding_a_blocked_premise_is_422_and_charges_nothing(logged_in, db, monkeypatch):
    async def _blocked(db, project, text):
        return Verdict(allowed=False, reason="Not this premise.")

    monkeypatch.setattr(projects_service, "check_and_record", _blocked)
    project_id = await _project(logged_in)
    before = await _balance(logged_in)

    response = await _expand(logged_in, project_id)
    assert response.status_code == 422
    assert response.json()["detail"] == "Not this premise."
    assert await _balance(logged_in) == before
    jobs = (await db.execute(select(Job).where(Job.kind == JobKind.EXPAND_STORY))).all()
    assert jobs == []


async def test_same_premise_twice_is_one_job(logged_in, db, recording_queue):
    project_id = await _project(logged_in)
    first = await _expand(logged_in, project_id)
    second = await _expand(logged_in, project_id)
    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]


async def test_a_blank_premise_is_refused(logged_in):
    project_id = await _project(logged_in)
    response = await _expand(logged_in, project_id, premise="   ")
    assert response.status_code == 422


async def test_a_premise_changed_while_queued_fails_and_refunds(logged_in, db):
    """The worker expands the premise its job was queued for, or nothing."""
    project_id = await _project(logged_in)
    before = await _balance(logged_in)
    response = await _expand(logged_in, project_id)
    second = await _expand(logged_in, project_id, premise="Something else entirely.")
    assert second.status_code == 202

    outcome = await run_expand_story(db, uuid.UUID(response.json()["id"]))
    await db.commit()
    assert outcome.state.value == "failed"
    assert await _balance(logged_in) == before - EXPAND_QUOTE  # the first is refunded
    assert (await _story(db, project_id)).text == ""
