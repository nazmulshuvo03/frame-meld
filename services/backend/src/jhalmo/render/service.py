import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from jhalmo.credits.pricing import quote_for, quote_for_clip
from jhalmo.credits.service import hold
from jhalmo.jobs.service import JobDispatch, ensure_job
from jhalmo.models.asset import Asset
from jhalmo.models.job import JobKind
from jhalmo.models.project import Project
from jhalmo.models.render import Render, RenderKind
from jhalmo.models.script import ArtifactState, DialogueKind, Scene, Shot
from jhalmo.models.shots import AudioClip, AudioKind, AudioOwnerType, ShotClip, ShotImage
from jhalmo.moderation.service import Blocked, check_and_record
from jhalmo.projects.service import get_project
from jhalmo.render.hashes import (
    MUSIC_PARAMS,
    music_clip_input_hash,
    music_hash_for_project,
    music_prompt,
    render_input_hash,
)
from jhalmo.render.spec import SceneSpec, SpecAudio, SpecShot, ken_burns, size_for
from jhalmo.shots.generation import shots_in_film_order


class NothingToRender(Exception):
    """Asked for a film before there was a script. Refused in the API so it
    costs a 422 rather than a job that can only fail."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MissingStills(Exception):
    """A preview was asked for while some shot has no finished still (M5-D4).

    Rendering anyway produces a film with holes in it -- which is not the
    deliverable the user asked for, and whose only repair is to notice,
    fix and render again. A shot with no *audio* is not refused: a shot
    with no line is a correct shot, and silence over it is the right
    answer.
    """

    def __init__(self, count: int, total: int) -> None:
        self.count = count
        self.total = total
        super().__init__(f"{count}/{total}")
        self.reason = (
            f"{count} of {total} shots have no finished still yet. "
            "Draw them on the Shots page, then come back — a preview with gaps in it "
            "would not tell you anything about the film."
        )


class MissingClips(Exception):
    """A Final render was asked for while some shot has no clip (M6-D7).

    Same shape and same reason as MissingStills above, with more money on
    it: a deliverable with a hole in it is worse than a refusal, and the
    user has by then paid for every clip that *is* there.
    """

    def __init__(self, count: int, total: int) -> None:
        self.count = count
        self.total = total
        super().__init__(f"{count}/{total}")
        self.reason = (
            f"{count} of {total} shots have no clip yet. "
            "Animate them first — a final render with gaps in it is not the film."
        )


@dataclass(frozen=True)
class FilmView:
    """Everything the Film page draws."""

    shot_count: int
    #: Shots with a still that actually has bytes. The page's readiness
    #: line is `stills_ready` of `shot_count`, and the render button is
    #: refused below that.
    stills_ready: int
    #: The same for clips, which gate the Final render instead (M6-D7).
    #: `clips_stale` is counted separately because a stale clip still lets
    #: a Final render happen -- it is the user's call whether to pay 80
    #: credits to redo it.
    clips_ready: int
    clips_stale: int
    #: What animating every shot without a fresh clip costs (spec 14.6),
    #: the sum the Film page's one button charges.
    animate_quote: int
    duration_sec: float
    music: AudioClip | None
    render: Render | None
    final: Render | None


async def _film_shots(db: DbSession, project_id: uuid.UUID) -> list[Shot]:
    return await shots_in_film_order(db, project_id)


async def _stills_by_shot(db: DbSession, shot_ids: list[uuid.UUID]) -> dict[uuid.UUID, ShotImage]:
    """Only stills that actually have bytes.

    A row in `generating` or `failed` has no asset and would put a null
    where a URL belongs, so from here on "has a still" means "has a file".
    """
    if not shot_ids:
        return {}
    rows = (
        await db.execute(
            select(ShotImage).where(ShotImage.shot_id.in_(shot_ids), ShotImage.asset_id.isnot(None))
        )
    ).scalars()
    return {still.shot_id: still for still in rows}


async def _speech_by_shot(db: DbSession, shot_ids: list[uuid.UUID]) -> dict[uuid.UUID, AudioClip]:
    if not shot_ids:
        return {}
    rows = (
        await db.execute(
            select(AudioClip).where(
                AudioClip.owner_type == AudioOwnerType.SHOT,
                AudioClip.owner_id.in_(shot_ids),
                AudioClip.asset_id.isnot(None),
            )
        )
    ).scalars()
    return {clip.owner_id: clip for clip in rows}


async def _clips_by_shot(db: DbSession, shot_ids: list[uuid.UUID]) -> dict[uuid.UUID, ShotClip]:
    """Only clips that actually have bytes, for the same reason as stills."""
    if not shot_ids:
        return {}
    rows = (
        await db.execute(
            select(ShotClip).where(ShotClip.shot_id.in_(shot_ids), ShotClip.asset_id.isnot(None))
        )
    ).scalars()
    return {clip.shot_id: clip for clip in rows}


async def _asset_durations(db: DbSession, asset_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Measured lengths (assets.duration_sec), skipping the unmeasured."""
    if not asset_ids:
        return {}
    rows = await db.execute(select(Asset.id, Asset.duration_sec).where(Asset.id.in_(asset_ids)))
    return {asset_id: seconds for asset_id, seconds in rows if seconds is not None}


async def _music_clip(db: DbSession, project_id: uuid.UUID) -> AudioClip | None:
    """The Project's one score. `audio_clips`' polymorphic owner finally has
    its second writer (M4-D4 declared it for exactly this)."""
    return (
        await db.execute(
            select(AudioClip).where(
                AudioClip.owner_type == AudioOwnerType.PROJECT,
                AudioClip.owner_id == project_id,
                AudioClip.kind == AudioKind.MUSIC,
            )
        )
    ).scalar_one_or_none()


async def _latest_render(db: DbSession, project_id: uuid.UUID, kind: RenderKind) -> Render | None:
    """One render row per Project per kind, rewritten in place -- the same rule
    as one still per shot. Ordered by created_at anyway, so a row left by an
    older schema cannot make this ambiguous."""
    return (
        await db.execute(
            select(Render)
            .where(Render.project_id == project_id, Render.kind == kind)
            .order_by(Render.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def film_duration(shots: list[Shot]) -> float:
    return float(sum(shot.duration_sec for shot in shots))


async def get_film(db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID) -> FilmView | None:
    if await get_project(db, user_id, project_id) is None:
        return None

    shots = await _film_shots(db, project_id)
    stills = await _stills_by_shot(db, [shot.id for shot in shots])
    clips = await _clips_by_shot(db, [shot.id for shot in shots])
    return FilmView(
        shot_count=len(shots),
        stills_ready=sum(1 for shot in shots if shot.id in stills),
        clips_ready=sum(1 for shot in shots if shot.id in clips),
        clips_stale=sum(1 for clip in clips.values() if clip.state is ArtifactState.STALE),
        animate_quote=sum(
            quote_for_clip(shot.duration_sec)
            for shot in shots
            if shot.id not in clips or clips[shot.id].state is ArtifactState.STALE
        ),
        duration_sec=film_duration(shots),
        music=await _music_clip(db, project_id),
        render=await _latest_render(db, project_id, RenderKind.PREVIEW),
        final=await _latest_render(db, project_id, RenderKind.FINAL),
    )


async def build_scene_spec(db: DbSession, project_id: uuid.UUID, kind: RenderKind) -> SceneSpec:
    """Resolve one Project into the document the render service renders.

    The only place the film's shape is decided. Raises rather than
    returning a partial spec, because a spec missing a still is a film with
    a hole in it and there is no caller that wants one.

    Called twice per render -- once by the API to price and key the job,
    once by the worker to send it -- and deliberately so: the hash that
    identified the work and the document that performs it are then the same
    function of the same rows, rather than two walks that must agree.
    """
    shots = await _film_shots(db, project_id)
    if not shots:
        raise NothingToRender("Generate the script first — there are no shots to assemble.")

    stills = await _stills_by_shot(db, [shot.id for shot in shots])
    speech = await _speech_by_shot(db, [shot.id for shot in shots])
    music = await _music_clip(db, project_id)

    # Only a Final reads clips. A Preview that happened to find some would
    # animate the stills anyway (spec 4.2), and putting them in its hash
    # would mean animating a shot invalidated the free draft.
    clips = (
        await _clips_by_shot(db, [shot.id for shot in shots]) if kind is RenderKind.FINAL else {}
    )
    if kind is RenderKind.FINAL:
        absent = [shot for shot in shots if shot.id not in clips]
        if absent:
            raise MissingClips(len(absent), len(shots))
        # A Final plays the clips, so a shot needs no still of its own: a
        # clip can be made from the script alone.
    else:
        missing = [shot for shot in shots if shot.id not in stills]
        if missing:
            raise MissingStills(len(missing), len(shots))

    clip_lengths = await _asset_durations(db, [clip.asset_id for clip in clips.values()])

    spec_shots = []
    for index, shot in enumerate(shots):
        still = stills.get(shot.id)
        clip = speech.get(shot.id)
        video = clips.get(shot.id)
        motion_from, motion_to = ken_burns(shot, index)
        # The clip speaks the line itself (M7), so laying our recording too
        # would be two voices. Narration is never in the clip, so it stays.
        speaks = (
            video is not None
            and bool(video.params.get("has_speech"))
            and shot.dialogue_kind is DialogueKind.ON_SCREEN
        )
        length = None if video is None else clip_lengths.get(video.asset_id)
        spec_shots.append(
            SpecShot(
                shot_id=shot.id,
                duration_sec=float(shot.duration_sec),
                # _stills_by_shot filtered on asset_id, and a Preview refused
                # a missing still above; only a Final can reach here without.
                still_asset_id=None if still is None else still.asset_id,
                still_content_hash=None if still is None else still.content_hash,
                clip_asset_id=None if video is None else video.asset_id,
                clip_content_hash=None if video is None else video.content_hash,
                clip_has_speech=speaks,
                clip_duration_sec=None if length is None else float(length),
                motion_from=motion_from,
                motion_to=motion_to,
                audio=(
                    []
                    if clip is None or clip.asset_id is None or speaks
                    else [
                        SpecAudio(
                            asset_id=clip.asset_id,
                            content_hash=clip.content_hash,
                            # Speech starts with the shot. A lead-in would
                            # be a pacing decision, and pacing is what the
                            # user is watching this preview to judge.
                            start_sec=0.0,
                            gain_db=0.0,
                        )
                    ]
                ),
            )
        )

    width, height = size_for(kind)
    return SceneSpec(
        kind=kind,
        width=width,
        height=height,
        shots=spec_shots,
        music=(
            None
            if music is None or music.asset_id is None
            else SpecAudio(
                asset_id=music.asset_id,
                content_hash=music.content_hash,
                start_sec=0.0,
                # The duck lives in the spec's music_gain_db, not here, so
                # a reader of one shot's audio list is never looking at a
                # number that means something different from its neighbours.
                gain_db=0.0,
            )
        ),
    )


async def _scenes(db: DbSession, project_id: uuid.UUID) -> list[Scene]:
    return list(
        (
            await db.execute(
                select(Scene).where(Scene.project_id == project_id).order_by(Scene.order_index)
            )
        ).scalars()
    )


async def music_brief(db: DbSession, project: Project) -> tuple[str, float]:
    """The prompt and the length this Project's score is made from (M5-D3)."""
    shots = await _film_shots(db, project.id)
    return music_prompt(project, await _scenes(db, project.id)), film_duration(shots)


async def request_music(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID
) -> JobDispatch | None:
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None

    prompt, duration = await music_brief(db, project)
    if duration <= 0:
        raise NothingToRender("Generate the script first — there is no film to score yet.")

    # Before ensure_job and before the hold (spec 4.5). The prompt is built
    # from the user's own title and scene headings, so it is user text
    # reaching a provider like any other.
    verdict = await check_and_record(db, project, prompt)
    if not verdict.allowed:
        raise Blocked(verdict.reason or "This film can't be scored from that description.")

    input_hash = music_clip_input_hash(music_hash_for_project(prompt, duration))

    clip = await _music_clip(db, project_id)
    now = datetime.now(UTC)
    if clip is None:
        clip = AudioClip(
            owner_type=AudioOwnerType.PROJECT,
            owner_id=project_id,
            kind=AudioKind.MUSIC,
            # `text` holds the prompt rather than spoken words here. It is
            # what was sent and what explains the audio that exists, which
            # is the column's job on a speech clip too.
            text=prompt,
            voice_id="",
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
        kind=JobKind.GENERATE_MUSIC,
        target_table="audio_clips",
        target_id=clip.id,
        input_hash=input_hash,
    )

    if dispatch.enqueued:
        credits = quote_for(JobKind.GENERATE_MUSIC)
        await hold(
            db,
            user_id=user_id,
            job_id=dispatch.job.id,
            project_id=project_id,
            credits=credits,
            description="film music",
        )
        dispatch.job.credits_held = credits
        clip.text = prompt
        # Written here, not by the worker, and for the reason M4's
        # _load_refs reads the clip row rather than the live shot: this is
        # what the job was keyed on, and the user can edit a shot's
        # duration while the job sits in the queue. A worker that measured
        # the film again would score a film nobody asked it to.
        clip.params = {**MUSIC_PARAMS, "duration_sec": round(duration)}
        clip.duration_sec = None
        clip.state = ArtifactState.GENERATING
        clip.updated_at = now
        await db.flush()

    return dispatch


#: Which job kind renders which sort of film, and what a hold costs.
#: Preview is deliberately absent from QUOTES (M5-D7), so the two kinds
#: differ in exactly one place rather than in two parallel functions.
_RENDER_JOB = {
    RenderKind.PREVIEW: JobKind.RENDER_PREVIEW,
    RenderKind.FINAL: JobKind.RENDER_FINAL,
}


async def _request_render(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID, kind: RenderKind
) -> JobDispatch | None:
    """Queue one render of either sort.

    One function rather than two, because the two differ only in size, in
    whether a shot's source is its still or its clip, and in whether money
    changes hands -- and every one of those differences is already data.
    Two near-identical functions would be two places for the idempotency
    rule to drift.
    """
    project = await get_project(db, user_id, project_id)
    if project is None:
        return None

    spec = await build_scene_spec(db, project_id, kind)
    input_hash = render_input_hash(spec.to_hash_payload(), kind)

    render = await _latest_render(db, project_id, kind)
    now = datetime.now(UTC)
    if render is None:
        render = Render(project_id=project_id, kind=kind, input_hash=input_hash)
        db.add(render)
        await db.flush()

    dispatch = await ensure_job(
        db,
        project_id=project_id,
        kind=_RENDER_JOB[kind],
        target_table="renders",
        target_id=render.id,
        input_hash=input_hash,
    )

    if dispatch.enqueued:
        if kind is RenderKind.FINAL:
            # A Preview takes no hold at all (M5-D7); a Final is the
            # deliverable and is charged like every other generation.
            credits = quote_for(JobKind.RENDER_FINAL)
            await hold(
                db,
                user_id=user_id,
                job_id=dispatch.job.id,
                project_id=project_id,
                credits=credits,
                description="final render",
            )
            dispatch.job.credits_held = credits
            render.credits_spent = credits

        # The spec is stored now rather than by the worker, so a render
        # that never finishes still says what it was asked to make. Asset
        # ids, never the signed URLs -- a stored signature is a stored
        # credential that also expires.
        render.scene_spec = spec.to_hash_payload()
        render.duration_sec = spec.duration_sec
        render.resolution = spec.resolution
        render.input_hash = input_hash
        render.state = ArtifactState.GENERATING
        render.updated_at = now
        await db.flush()

    return dispatch


async def request_preview(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID
) -> JobDispatch | None:
    """Queue a Preview render. No quote and no hold (M5-D7).

    Spec 4.2 and 9 both say Preview is free, and it is free for a reason:
    it is the approval gate that makes a $6 Final render humane. What stops
    a script pressing this thirty thousand times is the mechanism that
    already exists -- the render's input_hash is its idempotency key, so a
    second press with nothing changed starts no work at all.
    """
    return await _request_render(db, user_id, project_id, RenderKind.PREVIEW)


async def request_final(
    db: DbSession, user_id: uuid.UUID, project_id: uuid.UUID
) -> JobDispatch | None:
    """Queue the deliverable (M6). Charged, and refused with gaps."""
    return await _request_render(db, user_id, project_id, RenderKind.FINAL)
