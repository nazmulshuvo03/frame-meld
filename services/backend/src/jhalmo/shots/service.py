import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from jhalmo.credits.pricing import quote_for, quote_for_clip
from jhalmo.credits.service import hold
from jhalmo.jobs.service import JobDispatch, ensure_job
from jhalmo.models.cast import Character, CharacterImage, CharacterImageKind
from jhalmo.models.job import Job, JobKind
from jhalmo.models.script import ArtifactState, DialogueKind, Scene, Shot
from jhalmo.models.shots import (
    AudioClip,
    AudioKind,
    AudioOwnerType,
    ShotCharacter,
    ShotClip,
    ShotImage,
)
from jhalmo.moderation.service import Blocked, check_and_record
from jhalmo.projects.service import get_project
from jhalmo.providers.speech.voices import DEFAULT_VOICE_ID
from jhalmo.shots.clips import ClipPlan, plan_clip
from jhalmo.shots.generation import shots_in_film_order
from jhalmo.shots.hashes import (
    CLIP_PARAMS,
    audio_clip_input_hash,
    cast_hash,
    casting_hash_for_character,
    casting_hash_for_shot,
    shot_characters_input_hash,
    shot_image_input_hash,
    speech_hash_for_shot,
    visual_hash_for_shot,
)


class NothingToCast(Exception):
    """Casting was asked for before there was a cast, or before there were
    shots. Refused in the API rather than in the job, so it costs a 422
    instead of a held credit and a provider call that can only fail."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MissingSheets(Exception):
    """A still was asked for while somebody in the shot has no sheet (M4-D6).

    Generating anyway would produce the drifting face spec section 11 lists
    as a high-severity risk, and would leave the arithmetic wrong for good:
    a still whose reference list is missing a character can never go stale
    when that character changes.
    """

    def __init__(self, names: list[str]) -> None:
        self.names = names
        joined = ", ".join(names)
        super().__init__(joined)
        self.reason = (
            f"Draw a character sheet for {joined} first — stills and clips are made from "
            "the sheets, so a character without one would come out looking like somebody else."
        )


class MissingLine(Exception):
    """A performed clip was asked for before its on-screen line was recorded
    (M7). The model lip-syncs to the recording, or voices the line itself
    from it, so there is nothing to animate the speaker to yet."""

    def __init__(self, shot_id: uuid.UUID) -> None:
        super().__init__(str(shot_id))
        self.shot_id = shot_id
        self.reason = "Record this line first: the clip is lip-synced to it."


class NothingToSay(Exception):
    """Speech was asked for on a shot with no line. Same reasoning: a 422
    rather than a paid recording of silence."""


@dataclass(frozen=True)
class ShotMedia:
    """One shot with everything the Shots page draws for it."""

    shot: Shot
    characters: list[Character]
    still: ShotImage | None
    audio: AudioClip | None
    clip: ShotClip | None


async def _owned_shot(db: DbSession, project_id: uuid.UUID, shot_id: uuid.UUID) -> Shot | None:
    """Joined to Scene so the Project actually owns this shot. Selecting by
    shot id alone would let a caller spend credits against any shot in the
    system as long as they owned *some* Project."""
    return (
        await db.execute(
            select(Shot)
            .join(Scene, Shot.scene_id == Scene.id)
            .where(Shot.id == shot_id, Scene.project_id == project_id)
        )
    ).scalar_one_or_none()


async def _characters_by_shot(
    db: DbSession, project_id: uuid.UUID
) -> dict[uuid.UUID, list[Character]]:
    """The mapping, resolved to character rows and kept in film order.

    Ordered by the character's order_index rather than by the join row, so
    a shot's reference sheets are always attached in the same sequence --
    still_prompt names them in that order, and a sequence that shuffled
    between calls would relabel the references and change the picture
    without changing the hash.
    """
    rows = (
        await db.execute(
            select(ShotCharacter.shot_id, Character)
            .join(Character, ShotCharacter.character_id == Character.id)
            .where(Character.project_id == project_id)
            .order_by(Character.order_index)
        )
    ).all()
    grouped: dict[uuid.UUID, list[Character]] = {}
    for shot_id, character in rows:
        grouped.setdefault(shot_id, []).append(character)
    return grouped


async def _canonical_sheets(
    db: DbSession, project_id: uuid.UUID
) -> dict[uuid.UUID, CharacterImage]:
    """Each character's one sheet, keyed by character id.

    Only sheets that actually have bytes: a row in `generating` or `failed`
    has a content_hash of "" and referencing it would put an empty string
    into a still's input_hash, where it would collide with every other
    unfinished sheet.
    """
    rows = (
        await db.execute(
            select(CharacterImage)
            .join(Character, CharacterImage.character_id == Character.id)
            .where(
                Character.project_id == project_id,
                CharacterImage.kind == CharacterImageKind.SHEET,
                CharacterImage.asset_id.isnot(None),
            )
        )
    ).scalars()
    return {sheet.character_id: sheet for sheet in rows}


async def get_shots(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID
) -> list[ShotMedia] | None:
    """Every shot in one Project with its cast, still and audio, or None if the
    Project is not this user's.

    Goes through get_project first: that is the only place a Project is resolved
    by id, and it is what makes an unauthorised read a 404.
    """
    if await get_project(db, user_id, project_id) is None:
        return None

    shots = await shots_in_film_order(db, project_id)
    shot_ids = [shot.id for shot in shots]
    by_shot = await _characters_by_shot(db, project_id)

    stills = {
        still.shot_id: still
        for still in (
            await db.execute(select(ShotImage).where(ShotImage.shot_id.in_(shot_ids)))
        ).scalars()
    }
    clips = {
        clip.owner_id: clip
        for clip in (
            await db.execute(
                select(AudioClip).where(
                    AudioClip.owner_type == AudioOwnerType.SHOT,
                    AudioClip.owner_id.in_(shot_ids),
                )
            )
        ).scalars()
    }

    videos = {
        video.shot_id: video
        for video in (
            await db.execute(select(ShotClip).where(ShotClip.shot_id.in_(shot_ids)))
        ).scalars()
    }

    return [
        ShotMedia(
            shot=shot,
            characters=by_shot.get(shot.id, []),
            still=stills.get(shot.id),
            audio=clips.get(shot.id),
            clip=videos.get(shot.id),
        )
        for shot in shots
    ]


def count_stale(media: list[ShotMedia]) -> tuple[int, int]:
    stale_stills = sum(
        1 for item in media if item.still is not None and item.still.state is ArtifactState.STALE
    )
    stale_audio = sum(
        1 for item in media if item.audio is not None and item.audio.state is ArtifactState.STALE
    )
    return stale_stills, stale_audio


async def casting_input_hash(db: DbSession, project_id: uuid.UUID) -> str | None:
    """What the shot/character mapping would be produced from right now.

    Returned by the service rather than recomputed in the worker, so the
    hash that priced the job and the hash the job records are the same
    function of the same rows. None when there is nothing to map.
    """
    characters = list(
        (
            await db.execute(
                select(Character)
                .where(Character.project_id == project_id)
                .order_by(Character.order_index)
            )
        ).scalars()
    )
    shots = await shots_in_film_order(db, project_id)
    if not characters or not shots:
        return None
    return shot_characters_input_hash(
        [casting_hash_for_shot(shot) for shot in shots],
        cast_hash([casting_hash_for_character(character) for character in characters]),
    )


async def request_casting(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID
) -> JobDispatch | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None

    input_hash = await casting_input_hash(db, project_id)
    if input_hash is None:
        raise NothingToCast(
            "Generate the script and the cast first — there is nobody to place in a shot yet."
        )

    dispatch = await ensure_job(
        db,
        project_id=project_id,
        kind=JobKind.MAP_SHOT_CHARACTERS,
        target_table="projects",
        target_id=project_id,
        input_hash=input_hash,
    )

    if dispatch.enqueued:
        # Held only when work will actually happen. A cache hit -- this
        # exact cast was mapped onto these exact shots before -- is free,
        # per spec 4.1.
        credits = quote_for(JobKind.MAP_SHOT_CHARACTERS)
        await hold(
            db,
            user_id=user_id,
            job_id=dispatch.job.id,
            project_id=project_id,
            credits=credits,
            description="casting the shots",
        )
        dispatch.job.credits_held = credits
        await db.flush()

    return dispatch


async def request_still(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, shot_id: uuid.UUID
) -> JobDispatch | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None
    shot = await _owned_shot(db, project_id, shot_id)
    if shot is None:
        return None
    if not shot.image_prompt.strip():
        raise NothingToCast("Describe what this shot looks like first.")

    characters = (await _characters_by_shot(db, project_id)).get(shot.id, [])
    sheets = await _canonical_sheets(db, project_id)
    missing = [c.name or "this character" for c in characters if c.id not in sheets]
    if missing:
        raise MissingSheets(missing)

    # Before ensure_job and before the hold (spec 4.5). This one gates the
    # expensive call: an image provider bills us for a refusal the same as
    # for a picture.
    verdict = await check_and_record(db, project, shot.image_prompt)
    if not verdict.allowed:
        raise Blocked(verdict.reason or "This shot can't be used to generate an image.")

    refs = [sheets[character.id] for character in characters]
    input_hash = shot_image_input_hash(
        visual_hash_for_shot(shot), [sheet.content_hash for sheet in refs]
    )

    # One still row per shot, rewritten in place on regeneration. The row is
    # created before the job so target_id is stable across retries and the
    # idempotency key means what it says.
    still = (
        await db.execute(select(ShotImage).where(ShotImage.shot_id == shot.id))
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if still is None:
        still = ShotImage(
            shot_id=shot.id,
            ref_character_image_ids=[sheet.id for sheet in refs],
            input_hash=input_hash,
            state=ArtifactState.GENERATING,
            created_at=now,
            updated_at=now,
        )
        db.add(still)
        await db.flush()

    dispatch = await ensure_job(
        db,
        project_id=project_id,
        kind=JobKind.GENERATE_SHOT_IMAGE,
        target_table="shot_images",
        target_id=still.id,
        input_hash=input_hash,
    )

    if dispatch.enqueued:
        credits = quote_for(JobKind.GENERATE_SHOT_IMAGE)
        await hold(
            db,
            user_id=user_id,
            job_id=dispatch.job.id,
            project_id=project_id,
            credits=credits,
            description="shot still",
        )
        dispatch.job.credits_held = credits
        still.state = ArtifactState.GENERATING
        still.updated_at = now
        await db.flush()

    return dispatch


async def voice_for_shot(db: DbSession, shot: Shot) -> str:
    """Whose voice reads this shot.

    The speaker's, when the casting pass found one; otherwise the default
    narrator voice. Falling back rather than refusing, because unattributed
    narration is the script generator's *preferred* output (spec section 8
    biases away from on-screen dialogue), not an error state.
    """
    if shot.speaker_character_id is None:
        return DEFAULT_VOICE_ID
    speaker = (
        await db.execute(select(Character).where(Character.id == shot.speaker_character_id))
    ).scalar_one_or_none()
    if speaker is None or not speaker.voice_id:
        return DEFAULT_VOICE_ID
    return speaker.voice_id


def audio_kind_for(shot: Shot) -> AudioKind:
    return (
        AudioKind.NARRATION if shot.dialogue_kind is DialogueKind.NARRATION else AudioKind.DIALOGUE
    )


async def request_speech(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, shot_id: uuid.UUID
) -> JobDispatch | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None
    shot = await _owned_shot(db, project_id, shot_id)
    if shot is None:
        return None
    if shot.dialogue_kind is DialogueKind.NONE or not shot.speech_text.strip():
        raise NothingToSay

    verdict = await check_and_record(db, project, shot.speech_text)
    if not verdict.allowed:
        raise Blocked(verdict.reason or "These words can't be read aloud.")

    voice_id = await voice_for_shot(db, shot)
    kind = audio_kind_for(shot)
    input_hash = audio_clip_input_hash(speech_hash_for_shot(shot, voice_id), kind)

    # One clip per shot, keyed on the owner alone rather than on the owner
    # and the kind: switching a line from narration to dialogue re-records
    # it, it does not leave two clips behind for one shot.
    clip = (
        await db.execute(
            select(AudioClip).where(
                AudioClip.owner_type == AudioOwnerType.SHOT, AudioClip.owner_id == shot.id
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if clip is None:
        clip = AudioClip(
            owner_type=AudioOwnerType.SHOT,
            owner_id=shot.id,
            kind=kind,
            text=shot.speech_text,
            voice_id=voice_id,
            input_hash=input_hash,
            state=ArtifactState.GENERATING,
            created_at=now,
            updated_at=now,
        )
        db.add(clip)
        await db.flush()

    dispatch = await ensure_job(
        db,
        project_id=project_id,
        kind=JobKind.GENERATE_SPEECH,
        target_table="audio_clips",
        target_id=clip.id,
        input_hash=input_hash,
    )

    if dispatch.enqueued:
        credits = quote_for(JobKind.GENERATE_SPEECH)
        await hold(
            db,
            user_id=user_id,
            job_id=dispatch.job.id,
            project_id=project_id,
            credits=credits,
            description="shot speech",
        )
        dispatch.job.credits_held = credits
        # Rewritten here rather than only in the worker: these are what the
        # job is about to be generated from, and a user looking at the row
        # while it runs should see the words they are paying to hear.
        clip.kind = kind
        clip.text = shot.speech_text
        clip.voice_id = voice_id
        clip.state = ArtifactState.GENERATING
        clip.updated_at = now
        await db.flush()

    return dispatch


async def clip_plan_for(db: DbSession, project_id: uuid.UUID, shot: Shot) -> ClipPlan:
    """Gather what plan_clip needs for one shot, from the current rows."""
    cast = (await _characters_by_shot(db, project_id)).get(shot.id, [])
    speaker = (
        None
        if shot.speaker_character_id is None
        else (
            await db.execute(select(Character).where(Character.id == shot.speaker_character_id))
        ).scalar_one_or_none()
    )
    still = (
        await db.execute(select(ShotImage).where(ShotImage.shot_id == shot.id))
    ).scalar_one_or_none()
    line = (
        await db.execute(
            select(AudioClip).where(
                AudioClip.owner_type == AudioOwnerType.SHOT, AudioClip.owner_id == shot.id
            )
        )
    ).scalar_one_or_none()
    return plan_clip(
        shot,
        cast=cast,
        speaker=speaker,
        sheets=await _canonical_sheets(db, project_id),
        still=still,
        line=line,
    )


async def request_clip(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, shot_id: uuid.UUID
) -> JobDispatch | None:
    """Queue the one expensive generation in this product: the cast
    performing one shot (M7, spec 14.2).

    Refused with nothing held when somebody in the shot has no sheet, or
    when an on-screen line the model needs has not been recorded: a clip
    made without either would drift or be voiced wrong, and still be billed.

    The prompt is always moderated, before the hold, even with a still:
    since M7 it carries the scene, the performance and the spoken line, and
    the line and the action are user-derived text no earlier gate has seen.
    A verdict is cached against the text (spec 4.5), so an unchanged prompt
    is classified once.
    """
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None
    shot = await _owned_shot(db, project_id, shot_id)
    if shot is None:
        return None

    plan = await clip_plan_for(db, project_id, shot)
    if plan.missing_sheets:
        raise MissingSheets(plan.missing_sheets)
    # A line recorded for words since rewritten is not this shot's line.
    if plan.missing_line or (
        plan.audio is not None and plan.audio.state is not ArtifactState.FRESH
    ):
        raise MissingLine(shot.id)

    verdict = await check_and_record(db, project, plan.prompt)
    if not verdict.allowed:
        raise Blocked(verdict.reason or "This shot can't be used to generate a video.")

    # One clip row per shot, rewritten in place on regeneration -- the same
    # rule as one still per shot. Created before the job so target_id is
    # stable across retries and the idempotency key means what it says.
    clip = (
        await db.execute(select(ShotClip).where(ShotClip.shot_id == shot.id))
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if clip is None:
        clip = ShotClip(
            shot_id=shot.id,
            source_image_id=None if plan.still is None else plan.still.id,
            duration_sec=shot.duration_sec,
            input_hash=plan.input_hash,
            state=ArtifactState.GENERATING,
            created_at=now,
            updated_at=now,
        )
        db.add(clip)
        await db.flush()

    dispatch = await ensure_job(
        db,
        project_id=project_id,
        kind=JobKind.GENERATE_SHOT_CLIP,
        target_table="shot_clips",
        target_id=clip.id,
        input_hash=plan.input_hash,
    )

    if dispatch.enqueued:
        credits = quote_for_clip(shot.duration_sec)
        await hold(
            db,
            user_id=user_id,
            job_id=dispatch.job.id,
            project_id=project_id,
            credits=credits,
            description="shot clip",
        )
        dispatch.job.credits_held = credits
        # Rewritten here, not in the worker: these are what the hold was
        # priced against, and the user can edit the shot, redraw a sheet or
        # re-record the line while the job sits in the queue.
        clip.source_image_id = None if plan.still is None else plan.still.id
        clip.duration_sec = shot.duration_sec
        clip.params = {
            **CLIP_PARAMS,
            "prompt": plan.prompt,
            "ref_character_image_ids": [str(sheet.id) for sheet in plan.refs],
            "first_frame_image_id": None if plan.still is None else str(plan.still.id),
            "audio_clip_id": None if plan.audio is None else str(plan.audio.id),
            "audio_mode": plan.audio_mode,
        }
        clip.state = ArtifactState.GENERATING
        clip.updated_at = now
        await db.flush()

    return dispatch


async def get_job(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, job_id: uuid.UUID
) -> Job | None:
    if await get_project(db, user_id, project_id) is None:
        return None
    # Filtered on project_id as well as id: a job id alone would let any
    # logged-in user poll any other user's job by guessing one.
    return (
        await db.execute(select(Job).where(Job.id == job_id, Job.project_id == project_id))
    ).scalar_one_or_none()
