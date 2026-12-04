"""M7 Task 5: a clip is animated from its cast and its recorded line."""

import uuid

from sqlalchemy import select
from test_render_api import _user_id, drawn

from jhalmo.credits.service import balance, grant
from jhalmo.models.cast import Character, CharacterImage
from jhalmo.models.job import Job, JobKind
from jhalmo.models.script import ArtifactState, Shot
from jhalmo.models.shots import AudioClip, AudioOwnerType, ShotClip
from jhalmo.providers.video.stub import StubVideoProvider
from jhalmo.staleness import recompute_staleness
from jhalmo.storage.registry import get_storage
from jhalmo.worker import run_generate_shot_clip, run_generate_speech

LINE = "Hello there."


class _Recording:
    """The stub, recording what it was handed."""

    name, model = "fake", "fake"
    audio_mode, max_refs = "driven", 9

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def animate(self, *, prompt, refs, first_frame, audio, duration_sec, params):
        self.calls.append(dict(prompt=prompt, refs=refs, first_frame=first_frame, audio=audio))
        return await StubVideoProvider().animate(
            prompt=prompt,
            refs=refs,
            first_frame=first_frame,
            audio=audio,
            duration_sec=duration_sec,
            params=params,
        )


async def _setup(client, db, monkeypatch):
    project_id = await drawn(client, db)
    await grant(db, await _user_id(db), 3000, "test")
    await db.commit()
    provider = _Recording()
    monkeypatch.setattr("jhalmo.worker.get_video_provider", lambda: provider)
    return project_id, provider


async def _shots(client, project_id):
    return (await client.get(f"/projects/{project_id}/shots")).json()["shots"]


async def _shot_row(db, shot_id) -> Shot:
    db.expire_all()
    return (await db.execute(select(Shot).where(Shot.id == uuid.UUID(shot_id)))).scalar_one()


async def _sheet_bytes(db, character_ids: list[uuid.UUID]) -> list[bytes]:
    """The sheets of these characters, in M4 order (order_index)."""
    from jhalmo.models.asset import Asset

    rows = (
        await db.execute(
            select(Asset.storage_key)
            .join(CharacterImage, CharacterImage.asset_id == Asset.id)
            .join(Character, CharacterImage.character_id == Character.id)
            .where(Character.id.in_(character_ids))
            .order_by(Character.order_index)
        )
    ).scalars()
    return [await get_storage().get(key=key) for key in rows]


async def _speak_on_screen(client, db, project_id, shot_id, speaker_id=None):
    """Make the shot on-screen dialogue and, optionally, reassign its speaker."""
    response = await client.patch(
        f"/projects/{project_id}/shots/{shot_id}",
        json={"dialogue_kind": "on_screen", "speech_text": LINE},
    )
    assert response.status_code == 200, response.text
    if speaker_id is not None:
        shot = await _shot_row(db, shot_id)
        shot.speaker_character_id = speaker_id
        await db.commit()


async def _record(client, db, project_id, shot_id):
    started = await client.post(f"/projects/{project_id}/shots/{shot_id}/speech")
    assert started.status_code == 202, started.text
    await run_generate_speech(db, uuid.UUID(started.json()["id"]))
    await db.commit()


async def _animate(client, db, project_id, shot_id):
    started = await client.post(f"/projects/{project_id}/shots/{shot_id}/clip")
    assert started.status_code == 202, started.text
    outcome = await run_generate_shot_clip(db, uuid.UUID(started.json()["id"]))
    await db.commit()
    assert outcome.state.value == "succeeded"


async def _clip(db, shot_id) -> ShotClip:
    db.expire_all()
    return (
        await db.execute(select(ShotClip).where(ShotClip.shot_id == uuid.UUID(shot_id)))
    ).scalar_one()


async def _line(db, shot_id) -> AudioClip:
    return (
        await db.execute(
            select(AudioClip).where(
                AudioClip.owner_type == AudioOwnerType.SHOT,
                AudioClip.owner_id == uuid.UUID(shot_id),
            )
        )
    ).scalar_one()


async def test_clip_sends_every_in_shot_sheet_in_sheet_order(logged_in, db, monkeypatch):
    project_id, provider = await _setup(logged_in, db, monkeypatch)
    pair = next(s for s in await _shots(logged_in, project_id) if len(s["character_ids"]) == 2)

    await _animate(logged_in, db, project_id, pair["id"])

    ids = [uuid.UUID(c) for c in pair["character_ids"]]
    assert provider.calls[0]["refs"] == await _sheet_bytes(db, ids)
    assert provider.calls[0]["first_frame"] is not None


async def test_speaker_sheet_is_sent_even_if_not_cast_in_shot(logged_in, db, monkeypatch):
    """Review Focus 1: a driven model needs the face it animates."""
    project_id, provider = await _setup(logged_in, db, monkeypatch)
    shots = await _shots(logged_in, project_id)
    solo = next(s for s in shots if len(s["character_ids"]) == 1)
    all_ids = {c for s in shots for c in s["character_ids"]}
    outsider = uuid.UUID(next(c for c in all_ids if c not in solo["character_ids"]))

    await _speak_on_screen(logged_in, db, project_id, solo["id"], speaker_id=outsider)
    await _record(logged_in, db, project_id, solo["id"])
    await _animate(logged_in, db, project_id, solo["id"])

    expected = await _sheet_bytes(db, [uuid.UUID(solo["character_ids"][0]), outsider])
    assert provider.calls[0]["refs"] == expected


async def test_on_screen_line_is_sent_as_audio(logged_in, db, monkeypatch):
    project_id, provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    await _speak_on_screen(logged_in, db, project_id, shot["id"])
    await _record(logged_in, db, project_id, shot["id"])

    await _animate(logged_in, db, project_id, shot["id"])

    from jhalmo.models.asset import Asset

    line = await _line(db, shot["id"])
    asset = (await db.execute(select(Asset).where(Asset.id == line.asset_id))).scalar_one()
    assert provider.calls[0]["audio"] == await get_storage().get(key=asset.storage_key)
    assert (await _clip(db, shot["id"])).params["has_speech"] is True
    shown = next(s for s in await _shots(logged_in, project_id) if s["id"] == shot["id"])["clip"]
    assert shown["has_speech"] is True
    assert shown["audio_mode"] == "driven"
    assert "params" not in shown


async def test_on_screen_shot_without_recorded_line_is_409_and_holds_nothing(
    logged_in, db, monkeypatch
):
    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    await _speak_on_screen(logged_in, db, project_id, shot["id"])
    before = await balance(db, await _user_id(db))

    response = await logged_in.post(f"/projects/{project_id}/shots/{shot['id']}/clip")

    assert response.status_code == 409
    assert response.json()["detail"] == "Record this line first: the clip is lip-synced to it."
    assert await balance(db, await _user_id(db)) == before
    jobs = (await db.execute(select(Job).where(Job.kind == JobKind.GENERATE_SHOT_CLIP))).all()
    assert jobs == []


async def test_in_shot_character_without_sheet_is_409(logged_in, db, monkeypatch):
    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    sheet = (
        await db.execute(
            select(CharacterImage).where(
                CharacterImage.character_id == uuid.UUID(shot["character_ids"][0])
            )
        )
    ).scalar_one()
    sheet.asset_id = None
    await db.commit()

    response = await logged_in.post(f"/projects/{project_id}/shots/{shot['id']}/clip")

    assert response.status_code == 409
    assert response.json()["detail"].startswith("Draw a character sheet for ")


async def test_redrawing_a_sheet_stales_the_clip(logged_in, db, monkeypatch):
    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    await _animate(logged_in, db, project_id, shot["id"])

    sheet = (
        await db.execute(
            select(CharacterImage).where(
                CharacterImage.character_id == uuid.UUID(shot["character_ids"][0])
            )
        )
    ).scalar_one()
    sheet.content_hash = "redrawn" + sheet.content_hash[7:]
    await recompute_staleness(db, uuid.UUID(project_id))
    await db.commit()

    assert (await _clip(db, shot["id"])).state is ArtifactState.STALE


async def test_rerecording_the_line_stales_the_clip(logged_in, db, monkeypatch):
    """Review Focus 2: a driven clip's soundtrack is the old voice."""
    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    await _speak_on_screen(logged_in, db, project_id, shot["id"])
    await _record(logged_in, db, project_id, shot["id"])
    await _animate(logged_in, db, project_id, shot["id"])
    assert (await _clip(db, shot["id"])).state is ArtifactState.FRESH

    line = await _line(db, shot["id"])
    line.content_hash = "rerecorded" + line.content_hash[10:]
    await recompute_staleness(db, uuid.UUID(project_id))
    await db.commit()

    assert (await _clip(db, shot["id"])).state is ArtifactState.STALE


async def test_refs_beyond_max_refs_are_truncated_in_sheet_order_and_hashed_as_sent(
    logged_in, db, monkeypatch
):
    project_id, provider = await _setup(logged_in, db, monkeypatch)
    monkeypatch.setattr(StubVideoProvider, "max_refs", 1)
    pair = next(s for s in await _shots(logged_in, project_id) if len(s["character_ids"]) == 2)
    ids = [uuid.UUID(c) for c in pair["character_ids"]]
    first_id, second_id = (
        c.id
        for c in sorted(
            (await db.execute(select(Character).where(Character.id.in_(ids)))).scalars(),
            key=lambda c: c.order_index,
        )
    )
    # The speaker is the later character: truncation alone would drop them.
    await _speak_on_screen(logged_in, db, project_id, pair["id"], speaker_id=second_id)
    await _record(logged_in, db, project_id, pair["id"])

    await _animate(logged_in, db, project_id, pair["id"])

    assert provider.calls[0]["refs"] == await _sheet_bytes(db, [second_id])
    speaker_sheet_id = (
        await db.execute(select(CharacterImage.id).where(CharacterImage.character_id == second_id))
    ).scalar_one()
    sent = (await _clip(db, pair["id"])).params["ref_character_image_ids"]
    assert sent == [str(speaker_sheet_id)]
    assert first_id != second_id

    # Hashed as sent: the clip is fresh against the truncated set, and
    # redrawing the sheet that was *not* sent does not stale it.
    dropped = (
        await db.execute(select(CharacterImage).where(CharacterImage.character_id == first_id))
    ).scalar_one()
    dropped.content_hash = "redrawn" + dropped.content_hash[7:]
    await recompute_staleness(db, uuid.UUID(project_id))
    await db.commit()
    assert (await _clip(db, pair["id"])).state is ArtifactState.FRESH


async def test_prompt_quotes_the_line_and_names_the_speaker(logged_in, db, monkeypatch):
    project_id, provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    await _speak_on_screen(logged_in, db, project_id, shot["id"])
    await _record(logged_in, db, project_id, shot["id"])

    await _animate(logged_in, db, project_id, shot["id"])

    speaker = (
        await db.execute(
            select(Character).where(
                Character.id == (await _shot_row(db, shot["id"])).speaker_character_id
            )
        )
    ).scalar_one()
    assert f'{speaker.name} says: "{LINE}"' in provider.calls[0]["prompt"]


async def test_a_blocked_line_is_refused_even_with_a_still(logged_in, db, monkeypatch):
    """The spoken line and the action reach the model as text, so the prompt
    is moderated whether or not a still exists."""
    import jhalmo.shots.service as shots_service
    from jhalmo.moderation.service import Verdict

    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    assert shot["still"] is not None
    seen: list[str] = []

    async def _blocked(db, project, text):
        seen.append(text)
        return Verdict(allowed=False, reason="Not this line.")

    monkeypatch.setattr(shots_service, "check_and_record", _blocked)
    before = await balance(db, await _user_id(db))

    response = await logged_in.post(f"/projects/{project_id}/shots/{shot['id']}/clip")

    assert response.status_code == 422
    assert seen and shot["motion_prompt"] in seen[0]
    assert await balance(db, await _user_id(db)) == before


async def test_clip_hold_matches_quote_for_shot_duration(logged_in, db, monkeypatch):
    """Spec 14.6: the hold is the per-second quote shown on the shot."""
    from decimal import Decimal

    from jhalmo.credits.pricing import quote_for_clip

    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shot = next(s for s in await _shots(logged_in, project_id) if s["character_ids"])
    assert shot["clip_quote"] == quote_for_clip(Decimal(shot["duration_sec"]))
    before = await balance(db, await _user_id(db))

    started = await logged_in.post(f"/projects/{project_id}/shots/{shot['id']}/clip")

    assert started.status_code == 202
    assert await balance(db, await _user_id(db)) == before - shot["clip_quote"]


async def test_the_film_quotes_every_unanimated_shot_by_the_second(logged_in, db, monkeypatch):
    project_id, _provider = await _setup(logged_in, db, monkeypatch)
    shots = await _shots(logged_in, project_id)
    film = (await logged_in.get(f"/projects/{project_id}/film")).json()
    assert film["animate_quote"] == sum(s["clip_quote"] for s in shots)

    await _animate(logged_in, db, project_id, shots[0]["id"])
    film = (await logged_in.get(f"/projects/{project_id}/film")).json()
    assert film["animate_quote"] == sum(s["clip_quote"] for s in shots[1:])
