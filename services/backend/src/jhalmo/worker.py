import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

from arq.connections import RedisSettings
from arq.typing import WorkerCoroutine
from arq.worker import Retry
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from jhalmo.assets.service import store_asset
from jhalmo.cast.generation import (
    CHARACTERS_JSON_SCHEMA,
    apply_characters,
    build_character_messages,
    parse_characters,
    sheet_prompt,
)
from jhalmo.cast.hashes import SHEET_PARAMS, content_hash_for_character_image
from jhalmo.config import settings
from jhalmo.credits.service import refund, settle
from jhalmo.db import SessionLocal
from jhalmo.jobs.service import mark_failed, mark_for_retry, mark_running, mark_succeeded
from jhalmo.models.asset import Asset
from jhalmo.models.cast import Character, CharacterImage
from jhalmo.models.job import Job, JobState
from jhalmo.models.project import Project, Story
from jhalmo.models.render import Render, RenderKind
from jhalmo.models.script import ArtifactState, Shot
from jhalmo.models.shots import AudioClip, ShotClip, ShotImage
from jhalmo.projects.expansion import (
    STORY_JSON_SCHEMA,
    build_expand_messages,
    expand_input_hash,
    parse_expansion,
)
from jhalmo.providers.base import ProviderError, ProviderResponseError
from jhalmo.providers.images.registry import get_image_provider
from jhalmo.providers.music.registry import get_music_provider
from jhalmo.providers.registry import get_llm_provider
from jhalmo.providers.speech.registry import get_speech_provider
from jhalmo.providers.speech.wav import WAV_MIME
from jhalmo.providers.video.registry import get_video_provider
from jhalmo.render.client import get_render_client
from jhalmo.render.hashes import (
    content_hash_for_render,
    render_input_hash,
)
from jhalmo.render.service import (
    MissingClips,
    MissingStills,
    NothingToRender,
    build_scene_spec,
)
from jhalmo.script.generation import (
    SCRIPT_JSON_SCHEMA,
    apply_script,
    build_messages,
    parse_script,
)
from jhalmo.script.hashes import content_hash_for_story
from jhalmo.shots.generation import (
    SHOT_CHARACTERS_JSON_SCHEMA,
    apply_shot_characters,
    build_casting_messages,
    parse_shot_characters,
    shots_in_film_order,
    still_prompt,
)
from jhalmo.shots.hashes import (
    CLIP_PARAMS,
    SPEECH_PARAMS,
    STILL_PARAMS,
    content_hash_for_audio_clip,
    content_hash_for_shot_clip,
    content_hash_for_shot_image,
)
from jhalmo.staleness import recompute_staleness
from jhalmo.storage.registry import get_storage

logger = logging.getLogger(__name__)

#: Spec section 5.4: three attempts. Counted on the job row rather than in
#: arq, so a redelivery after a worker crash cannot restart the budget.
MAX_ATTEMPTS = 3

#: The formats an image provider may hand back. Anything else is a
#: response this codebase cannot store under a name a browser will
#: recognise, so it is a terminal response error rather than a file called
#: ".bin" that renders as a broken image forever.
_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


@dataclass(frozen=True)
class JobOutcome:
    state: JobState
    #: Whether asking for this job again could plausibly succeed. Decided by
    #: the adapter (see ProviderError), never inferred from the state — a
    #: FAILED job may be a timeout worth retrying or a refusal that never
    #: will be, and the two look identical from outside.
    retryable: bool


async def _close_hold(db: DbSession, job: Job, *, succeeded: bool) -> None:
    """Every terminal job closes its hold exactly once.

    On success this calls settle with used == held, which writes no row
    today: both M3 actions are a single unit of work, so nothing is ever
    returned. It is still called, rather than skipped, so the invariant is
    one greppable line -- and so the first action with variable units (M4's
    per-shot images) has one place to report what it actually did.

    On failure the whole hold comes back (spec section 4.3), including for
    a provider content refusal, which is terminal rather than retried.
    """
    if not job.credits_held:
        return

    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if project is None:
        # Nothing to refund to. A soft-deleted Project still returns a row, so
        # reaching this means a hard delete raced the worker.
        logger.error("job %s has no project to settle against", job.id)
        return

    if succeeded:
        await settle(
            db,
            job_id=job.id,
            user_id=project.user_id,
            held=job.credits_held,
            used=job.credits_held,
            description=job.kind.value,
        )
    else:
        await refund(
            db,
            job_id=job.id,
            user_id=project.user_id,
            held=job.credits_held,
            description=f"{job.kind.value} failed",
        )


async def run_generate_script(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Generate one Project's script.

    Everything the arq task does except talk to arq, so it can be driven by
    an ordinary session with no Redis in the test suite.
    """
    job = await mark_running(db, job_id)
    if job is None:
        # Already running, already finished, or unknown. A redelivered
        # message must not generate the same script a second time.
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    story = (
        await db.execute(select(Story).where(Story.project_id == job.project_id))
    ).scalar_one_or_none()
    if project is None or story is None:
        await mark_failed(db, job, "This Project no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_llm_provider()
    system, user = build_messages(story.text)

    try:
        result = await provider.complete(system=system, user=user, json_schema=SCRIPT_JSON_SCHEMA)
        draft = parse_script(result.text or "")
    except ProviderError as exc:
        # The message reaches the user through jobs.error, so adapters and
        # the parser both phrase their errors for a reader, not a log.
        logger.warning("generate_script failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        # Anything unforeseen still has to leave the row in a state a user
        # can act on. mark_running now commits its claim, so an exception
        # escaping here strands the job in `running` rather than `queued` --
        # either way ensure_job treats it as live and will not re-enqueue
        # it, so the catch-all is what turns a crash into a row the user can
        # act on and a hold that comes back.
        logger.exception("generate_script crashed for job %s", job.id)
        await mark_failed(db, job, "Generating the script failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    await apply_script(db, project, draft, job.input_hash)

    # The user may have edited the story while this ran. The rows just
    # written carry the hash of the story this job was queued for, so if
    # that is no longer current they are genuinely out of date and must say
    # so rather than claim fresh.
    await recompute_staleness(db, job.project_id)

    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_script(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Owns the session and the redelivery; the work itself,
    including the retry decision, is in run_generate_script."""
    async with SessionLocal() as db:
        outcome = await run_generate_script(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        # Committed before any Retry is raised, so the recorded failure and
        # the incremented attempt count survive the re-queue. Raising first
        # would roll them back and the budget would never be spent.
        await db.commit()

    if outcome.retryable:
        # Exponential backoff: 2s, then 4s. The budget itself was already
        # decided in run_generate_script; a True here only ever means
        # "retry", never "retry forever" — a content refusal or a bad
        # response is terminal by spec 5.4 and never sets retryable=True.
        raise Retry(defer=2 ** (attempts or 1))

    return outcome.state.value


async def run_generate_characters(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Extract one Project's cast from its story.

    Everything the arq task does except talk to arq, so it can be driven by
    an ordinary session with no Redis in the test suite.
    """
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    story = (
        await db.execute(select(Story).where(Story.project_id == job.project_id))
    ).scalar_one_or_none()
    if project is None or story is None:
        await mark_failed(db, job, "This Project no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_llm_provider()
    system, user = build_character_messages(story.text)

    try:
        result = await provider.complete(
            system=system, user=user, json_schema=CHARACTERS_JSON_SCHEMA
        )
        draft = parse_characters(result.text or "")
    except ProviderError as exc:
        logger.warning("generate_characters failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            # No refund: the hold stays until the job is terminal, or a
            # retry would have to take it again and could fail on a balance
            # the user has since spent elsewhere.
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_characters crashed for job %s", job.id)
        await mark_failed(db, job, "Extracting the cast failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    await apply_characters(db, project, draft, job.input_hash)

    # The user may have edited the story while this ran. The rows just
    # written carry the hash of the story this job was queued for, so if
    # that is no longer current they are genuinely out of date and must say
    # so rather than claim fresh.
    await recompute_staleness(db, job.project_id)

    job.cost_usd = result.cost_usd
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_characters(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Identical in shape to generate_script -- owns the
    session and the redelivery; the work and the retry decision live in
    run_generate_characters."""
    async with SessionLocal() as db:
        outcome = await run_generate_characters(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def run_expand_story(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Write one Project's story from its premise (M7 Task 3)."""
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    story = (
        await db.execute(select(Story).where(Story.project_id == job.project_id))
    ).scalar_one_or_none()
    if story is None:
        await mark_failed(db, job, "This Project no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    if expand_input_hash(story.premise) != job.input_hash:
        # The premise was changed after this job was queued; the newer
        # request has its own job and its own hold.
        await mark_failed(db, job, "The premise changed before this ran.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_llm_provider()
    system, user = build_expand_messages(story.premise)
    try:
        result = await provider.complete(system=system, user=user, json_schema=STORY_JSON_SCHEMA)
        text = parse_expansion(result.text or "")
    except ProviderError as exc:
        logger.warning("expand_story failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("expand_story crashed for job %s", job.id)
        await mark_failed(db, job, "Writing the story failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    now = datetime.now(UTC)
    story.text = text
    story.content_hash = content_hash_for_story(text)
    story.updated_at = now
    await db.execute(update(Project).where(Project.id == job.project_id).values(updated_at=now))
    await db.flush()
    # The story is the root of the graph: the script goes stale, correctly.
    await recompute_staleness(db, job.project_id)

    job.cost_usd = result.cost_usd
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def expand_story(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task, the same shape as generate_characters."""
    async with SessionLocal() as db:
        outcome = await run_expand_story(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def run_generate_character_image(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    image = (
        await db.execute(select(CharacterImage).where(CharacterImage.id == job.target_id))
    ).scalar_one_or_none()
    character = (
        None
        if image is None
        else (
            await db.execute(select(Character).where(Character.id == image.character_id))
        ).scalar_one_or_none()
    )
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if image is None or character is None or project is None:
        await mark_failed(db, job, "This character no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_image_provider()
    try:
        result = await provider.generate(
            prompt=sheet_prompt(character), refs=[], params=SHEET_PARAMS
        )
        if not result.bytes_:
            raise ProviderResponseError("The image model returned no image.")
        extension = _IMAGE_EXTENSIONS.get(str(result.raw.get("mimeType", "image/png")))
        if extension is None:
            raise ProviderResponseError("The image model returned a format we cannot store.")
    except ProviderError as exc:
        logger.warning("generate_character_image failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        image.state = ArtifactState.FAILED
        image.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_character_image crashed for job %s", job.id)
        image.state = ArtifactState.FAILED
        image.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Generating the sheet failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    mime = str(result.raw.get("mimeType", "image/png"))
    asset = await store_asset(
        db, user_id=project.user_id, data=result.bytes_, mime=mime, ext=extension
    )

    now = datetime.now(UTC)
    image.asset_id = asset.id
    image.content_hash = content_hash_for_character_image(asset.sha256)
    image.input_hash = job.input_hash
    image.state = ArtifactState.FRESH
    image.provider = result.provider
    image.model = result.model
    image.params = dict(SHEET_PARAMS)
    image.credits_spent = job.credits_held
    image.updated_at = now

    job.cost_usd = result.cost_usd
    # The user may have edited the character's appearance while this ran.
    # Same rule as the script stage: rows carrying a hash that is no longer
    # current must say stale rather than claim fresh.
    await recompute_staleness(db, job.project_id)
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_character_image(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_characters."""
    async with SessionLocal() as db:
        outcome = await run_generate_character_image(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def run_map_shot_characters(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Work out which characters are in which shot (M4-D1).

    The pass M3-D2 deferred. Same shape as the other two LLM jobs; the only
    difference is that it reads two artifacts rather than one, which is why
    its input_hash has two parents.
    """
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    characters = (
        []
        if project is None
        else list(
            (
                await db.execute(
                    select(Character)
                    .where(Character.project_id == job.project_id)
                    .order_by(Character.order_index)
                )
            ).scalars()
        )
    )
    shots = [] if project is None else await shots_in_film_order(db, job.project_id)
    if project is None or not characters or not shots:
        # The cast or the script was regenerated out from under this job.
        # Terminal rather than retried: re-running would map a cast that is
        # no longer there.
        await mark_failed(db, job, "The cast or the script changed. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_llm_provider()
    system, user = build_casting_messages(characters, shots)

    try:
        result = await provider.complete(
            system=system, user=user, json_schema=SHOT_CHARACTERS_JSON_SCHEMA
        )
        draft = parse_shot_characters(result.text or "")
    except ProviderError as exc:
        logger.warning("map_shot_characters failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("map_shot_characters crashed for job %s", job.id)
        await mark_failed(db, job, "Working out who is in each shot failed. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    await apply_shot_characters(db, project, characters, shots, draft)

    # The mapping changes which sheets a still references, so a still
    # generated before this pass is keyed on the wrong parents and must say
    # stale rather than claim fresh.
    await recompute_staleness(db, job.project_id)

    job.cost_usd = result.cost_usd
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def map_shot_characters(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_characters."""
    async with SessionLocal() as db:
        outcome = await run_map_shot_characters(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def _load_refs(db: DbSession, ref_ids: list[uuid.UUID]) -> tuple[list[bytes], list[str]]:
    """The reference sheets a still or clip was queued to use, as bytes, plus
    who each one is.

    Read from storage on every call, with no cache (M4-D10). A shot with
    four characters is four reads; M3's roadmap flagged a cache here as
    worth measuring before building, and it has not been measured.

    Order is the recorded `ref_ids`, exactly as the service wrote them,
    because still_prompt names the references in the order they are
    attached. Sorting or regrouping them here would silently relabel every
    face.
    """
    if not ref_ids:
        return [], []

    rows = (
        await db.execute(
            select(CharacterImage, Character)
            .join(Character, CharacterImage.character_id == Character.id)
            .where(CharacterImage.id.in_(ref_ids))
        )
    ).all()
    by_id = {image.id: (image, character) for image, character in rows}

    storage = get_storage()
    data: list[bytes] = []
    names: list[str] = []
    for ref_id in ref_ids:
        found = by_id.get(ref_id)
        if found is None:
            # A sheet that existed when the job was queued and does not now.
            # Terminal: the hash this job carries describes a reference set
            # that can no longer be assembled.
            raise ProviderResponseError("A character sheet this shot needs has gone. Try again.")
        image, character = found
        asset = (
            await db.execute(select(Asset).where(Asset.id == image.asset_id))
        ).scalar_one_or_none()
        if asset is None:
            raise ProviderResponseError("A character sheet this shot needs has gone. Try again.")
        try:
            data.append(await storage.get(key=asset.storage_key))
        except FileNotFoundError as exc:
            raise ProviderResponseError(
                "A character sheet this shot needs could not be read. Try again."
            ) from exc
        names.append(character.name or "an unnamed character")
    return data, names


async def run_generate_shot_image(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    still = (
        await db.execute(select(ShotImage).where(ShotImage.id == job.target_id))
    ).scalar_one_or_none()
    shot = (
        None
        if still is None
        else (await db.execute(select(Shot).where(Shot.id == still.shot_id))).scalar_one_or_none()
    )
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if still is None or shot is None or project is None:
        await mark_failed(db, job, "This shot no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_image_provider()
    try:
        refs, names = await _load_refs(db, still.ref_character_image_ids)
        result = await provider.generate(
            prompt=still_prompt(shot, names), refs=refs, params=STILL_PARAMS
        )
        if not result.bytes_:
            raise ProviderResponseError("The image model returned no image.")
        extension = _IMAGE_EXTENSIONS.get(str(result.raw.get("mimeType", "image/png")))
        if extension is None:
            raise ProviderResponseError("The image model returned a format we cannot store.")
    except ProviderError as exc:
        logger.warning("generate_shot_image failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        still.state = ArtifactState.FAILED
        still.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_shot_image crashed for job %s", job.id)
        still.state = ArtifactState.FAILED
        still.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Generating the still failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    mime = str(result.raw.get("mimeType", "image/png"))
    asset = await store_asset(
        db, user_id=project.user_id, data=result.bytes_, mime=mime, ext=extension
    )

    now = datetime.now(UTC)
    still.asset_id = asset.id
    still.content_hash = content_hash_for_shot_image(asset.sha256)
    still.input_hash = job.input_hash
    still.state = ArtifactState.FRESH
    still.provider = result.provider
    still.model = result.model
    still.params = dict(STILL_PARAMS)
    still.credits_spent = job.credits_held
    still.updated_at = now

    job.cost_usd = result.cost_usd
    # The user may have edited the shot, or a character, while this ran.
    # Rows carrying a hash that is no longer current must say stale rather
    # than claim fresh.
    await recompute_staleness(db, job.project_id)
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_shot_image(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_character_image."""
    async with SessionLocal() as db:
        outcome = await run_generate_shot_image(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def run_generate_speech(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    clip = (
        await db.execute(select(AudioClip).where(AudioClip.id == job.target_id))
    ).scalar_one_or_none()
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if clip is None or project is None:
        await mark_failed(db, job, "This shot no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_speech_provider()
    try:
        # The words and the voice are read from the clip row, not from the
        # shot: the row is what the hold was priced against, and the user
        # may have edited the shot since. Reading the shot here would let a
        # job quietly record something the user never approved.
        result = await provider.speak(text=clip.text, voice_id=clip.voice_id, params=SPEECH_PARAMS)
        if not result.bytes_:
            raise ProviderResponseError("The speech model returned no audio.")
    except ProviderError as exc:
        logger.warning("generate_speech failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_speech crashed for job %s", job.id)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Generating the audio failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    asset = await store_asset(
        db, user_id=project.user_id, data=result.bytes_, mime=WAV_MIME, ext="wav"
    )

    now = datetime.now(UTC)
    clip.asset_id = asset.id
    clip.content_hash = content_hash_for_audio_clip(asset.sha256)
    clip.input_hash = job.input_hash
    clip.state = ArtifactState.FRESH
    clip.provider = result.provider
    clip.model = result.model
    clip.params = dict(SPEECH_PARAMS)
    clip.credits_spent = job.credits_held
    # Copied from the asset rather than recomputed: M5's scene spec lays
    # out a timeline from this column and must not have to join to `assets`
    # for a number that can be null on either side.
    clip.duration_sec = asset.duration_sec
    clip.updated_at = now

    job.cost_usd = result.cost_usd
    await recompute_staleness(db, job.project_id)
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_speech(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_shot_image."""
    async with SessionLocal() as db:
        outcome = await run_generate_speech(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


#: The video container the render service returns. Fixed rather than read
#: off the response, because the composition writes exactly one format and
#: a surprise here is a file a browser will not play.
_VIDEO_MIME = "video/mp4"

#: The file extension each audio container is stored under. Only the music
#: job needs this: speech is always a WAV, because the speech adapter wraps
#: the provider's raw PCM itself.
_AUDIO_EXT = {"audio/mpeg": "mp3", "audio/wav": "wav"}


def _audio_ext(mime: str) -> str:
    """`mp3` for `audio/mpeg`, and the subtype for anything unrecognised.

    Falling back rather than raising, deliberately: by the time this runs
    the provider has been paid and the bytes are in hand, so refusing to
    file them under an unfamiliar name would throw away work the user is
    already being charged for. A slightly odd extension is recoverable; a
    failed job after a successful generation is not.
    """
    return _AUDIO_EXT.get(mime, mime.rpartition("/")[2] or "bin")


async def run_generate_music(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Score one Project (M5-D2).

    Same shape as run_generate_speech, and reads its inputs from the clip
    row for the same reason: the prompt and the requested length are what
    the job was keyed on, and the user can edit a shot's duration while
    this sits in the queue.
    """
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    clip = (
        await db.execute(select(AudioClip).where(AudioClip.id == job.target_id))
    ).scalar_one_or_none()
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if clip is None or project is None:
        await mark_failed(db, job, "This film no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_music_provider()
    try:
        result = await provider.compose(
            prompt=clip.text,
            duration_sec=float(clip.params.get("duration_sec") or 0),
            params=clip.params,
        )
        if not result.bytes_:
            raise ProviderResponseError("The music model returned no audio.")
    except ProviderError as exc:
        logger.warning("generate_music failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_music crashed for job %s", job.id)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Scoring the film failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    # The music provider decides the container, and the two that exist
    # disagree: the stub writes a WAV, Lyria answers with MP3. The asset's
    # mime is what the asset route serves as Content-Type and what
    # Remotion's decoder reads, so storing every score as `audio/wav` would
    # hand the renderer an MP3 wearing a WAV label -- and the file extension
    # would lie about it on disk too.
    mime = str(result.raw.get("mimeType") or WAV_MIME)
    asset = await store_asset(
        db, user_id=project.user_id, data=result.bytes_, mime=mime, ext=_audio_ext(mime)
    )

    clip.asset_id = asset.id
    clip.content_hash = content_hash_for_audio_clip(asset.sha256)
    clip.input_hash = job.input_hash
    clip.state = ArtifactState.FRESH
    clip.provider = result.provider
    clip.model = result.model
    clip.credits_spent = job.credits_held
    # None for anything that is not a WAV, which now includes every real
    # score. Nothing reads a music clip's duration -- M5-D12 makes the score
    # one track laid across the whole film and trimmed by the composition,
    # so its own length is not an input to anything.
    clip.duration_sec = asset.duration_sec
    clip.updated_at = datetime.now(UTC)

    job.cost_usd = result.cost_usd
    await recompute_staleness(db, job.project_id)
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_music(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_speech."""
    async with SessionLocal() as db:
        outcome = await run_generate_music(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


def _progress_writer(db: DbSession, job_id: uuid.UUID):
    """A callback that records a render's progress as it arrives.

    It has to *commit*, not merely flush, or it is pointless: the api reads
    the job on a different connection, and an uncommitted number is one only
    this transaction can see -- the same mistake `mark_running` made until
    2026-09-19.

    Committing the job's own session is safe here precisely because of that
    fix. `mark_running` now commits its claim, and between it and the render
    call `_run_render` only *reads* -- it builds the scene spec and checks a
    hash. So there is nothing pending for this commit to flush early. **If a
    write is ever added before `client.render()`, it lands in the first
    progress commit**, and belongs either after the render or in its own
    transaction.
    """

    async def record(percent: int) -> None:
        await db.execute(update(Job).where(Job.id == job_id).values(progress_pct=percent))
        await db.commit()

    return record


async def _run_render(db: DbSession, job_id: uuid.UUID, kind: RenderKind) -> JobOutcome:
    """Assemble one Project into a film (spec section 4.2).

    The scene spec is rebuilt here rather than read back off the render
    row, because the row stores the hash payload -- content hashes, no
    asset ids -- and a signed URL cannot be recovered from that. The
    rebuild is then checked against the key the job was queued under: a
    film the user has edited since is a *different* film, and rendering it
    under the old key would leave a render claiming to be something it is
    not. A Preview involves no money (M5-D7) and a Final refunds in full,
    so the honest answer is to say so and let them press the button again.
    """
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    render = (
        await db.execute(select(Render).where(Render.id == job.target_id))
    ).scalar_one_or_none()
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    if render is None or project is None:
        await mark_failed(db, job, "This film no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    try:
        spec = await build_scene_spec(db, job.project_id, kind)
    except (MissingClips, MissingStills, NothingToRender) as exc:
        render.state = ArtifactState.FAILED
        render.updated_at = datetime.now(UTC)
        await mark_failed(db, job, exc.reason)
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    if render_input_hash(spec.to_hash_payload(), kind) != job.input_hash:
        render.state = ArtifactState.STALE
        render.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "The film changed while it was rendering. Render it again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    client = get_render_client()
    try:
        video = await client.render(spec.to_request(), _progress_writer(db, job_id))
    except ProviderError as exc:
        logger.warning("%s failed for job %s: %s", job.kind.value, job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        render.state = ArtifactState.FAILED
        render.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("%s crashed for job %s", job.kind.value, job.id)
        render.state = ArtifactState.FAILED
        render.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Assembling the film failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    asset = await store_asset(db, user_id=project.user_id, data=video, mime=_VIDEO_MIME, ext="mp4")

    render.asset_id = asset.id
    render.content_hash = content_hash_for_render(asset.sha256)
    render.input_hash = job.input_hash
    render.scene_spec = spec.to_hash_payload()
    render.duration_sec = spec.duration_sec
    render.resolution = spec.resolution
    render.state = ArtifactState.FRESH
    render.provider = "remotion"
    render.model = kind.value
    render.credits_spent = job.credits_held
    render.updated_at = datetime.now(UTC)

    # A Preview holds nothing (M5-D7), so this is a no-op for it -- called
    # anyway rather than branched around, so "every terminal job closes its
    # hold" stays one greppable line.
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def run_render_preview(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    return await _run_render(db, job_id, RenderKind.PREVIEW)


async def run_render_final(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    return await _run_render(db, job_id, RenderKind.FINAL)


async def render_preview(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as the rest."""
    async with SessionLocal() as db:
        outcome = await run_render_preview(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def run_generate_shot_clip(db: DbSession, job_id: uuid.UUID) -> JobOutcome:
    """Animate one approved still into a clip (M6).

    The expensive one: at spec section 7's prices this single call is more
    than everything else in a film put together, which is why the still it
    reads comes off the *clip row* and not off the shot. The user can
    redraw a still while this sits in the queue, and a job that quietly
    animated a different picture would charge 80 credits for something
    nobody approved (M4's rule, at twenty times the stake).
    """
    job = await mark_running(db, job_id)
    if job is None:
        existing = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        state = JobState.CANCELLED if existing is None else existing.state
        return JobOutcome(state, retryable=False)

    clip = (
        await db.execute(select(ShotClip).where(ShotClip.id == job.target_id))
    ).scalar_one_or_none()
    still = (
        None
        if clip is None or clip.source_image_id is None
        else (
            await db.execute(select(ShotImage).where(ShotImage.id == clip.source_image_id))
        ).scalar_one_or_none()
    )
    project = (
        await db.execute(select(Project).where(Project.id == job.project_id))
    ).scalar_one_or_none()
    # A clip queued with a first frame whose still has since been deleted
    # (source_image_id is ON DELETE SET NULL) is not animated from nothing:
    # that would charge for a different clip than the one that was priced.
    first_frame_id = None if clip is None else clip.params.get("first_frame_image_id")
    if clip is None or project is None or (first_frame_id and still is None):
        await mark_failed(db, job, "This shot no longer exists.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    provider = get_video_provider()
    storage = get_storage()

    async def _asset_bytes(asset_id: uuid.UUID | None, what: str) -> bytes:
        asset = (
            None
            if asset_id is None
            else (await db.execute(select(Asset).where(Asset.id == asset_id))).scalar_one_or_none()
        )
        if asset is None:
            raise ProviderResponseError(f"The {what} this clip is made from has gone. Try again.")
        try:
            return await storage.get(key=asset.storage_key)
        except FileNotFoundError as exc:
            raise ProviderResponseError(
                f"The {what} this clip is made from could not be read. Try again."
            ) from exc

    try:
        # Everything from the row, never from the shot: what the hold was
        # priced against (M4/M6 rule).
        image = None if still is None else await _asset_bytes(still.asset_id, "still")
        refs, _names = await _load_refs(
            db, [uuid.UUID(ref) for ref in clip.params.get("ref_character_image_ids", [])]
        )
        audio_clip_id = clip.params.get("audio_clip_id")
        line = (
            None
            if not audio_clip_id
            else (
                await db.execute(select(AudioClip).where(AudioClip.id == uuid.UUID(audio_clip_id)))
            ).scalar_one_or_none()
        )
        if audio_clip_id and line is None:
            raise ProviderResponseError("The line this clip is made from has gone. Try again.")
        audio = None if line is None else await _asset_bytes(line.asset_id, "recorded line")

        result = await provider.animate(
            prompt=str(clip.params.get("prompt", "")),
            refs=refs,
            first_frame=image,
            audio=audio,
            duration_sec=float(clip.duration_sec or 0),
            params=clip.params,
        )
        if not result.bytes_:
            raise ProviderResponseError("The video model returned no clip.")
    except ProviderError as exc:
        logger.warning("generate_shot_clip failed for job %s: %s", job.id, exc)
        if exc.retryable and job.attempts < MAX_ATTEMPTS:
            await mark_for_retry(db, job, str(exc))
            return JobOutcome(JobState.QUEUED, retryable=True)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, str(exc))
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)
    except Exception:
        logger.exception("generate_shot_clip crashed for job %s", job.id)
        clip.state = ArtifactState.FAILED
        clip.updated_at = datetime.now(UTC)
        await mark_failed(db, job, "Animating the shot failed unexpectedly. Try again.")
        await _close_hold(db, job, succeeded=False)
        return JobOutcome(JobState.FAILED, retryable=False)

    stored = await store_asset(
        db, user_id=project.user_id, data=result.bytes_, mime=_VIDEO_MIME, ext="mp4"
    )

    clip.asset_id = stored.id
    clip.content_hash = content_hash_for_shot_clip(stored.sha256)
    clip.input_hash = job.input_hash
    clip.state = ArtifactState.FRESH
    clip.provider = result.provider
    clip.model = result.model
    # Whether the clip's own soundtrack speaks the line, so the Final lays
    # exactly one voice (Review Focus 3).
    clip.params = {
        **clip.params,
        **CLIP_PARAMS,
        "has_speech": bool(audio_clip_id) and provider.audio_mode in ("driven", "native"),
    }
    clip.credits_spent = job.credits_held
    clip.updated_at = datetime.now(UTC)

    job.cost_usd = result.cost_usd
    await recompute_staleness(db, job.project_id)
    await _close_hold(db, job, succeeded=True)
    await mark_succeeded(db, job)
    return JobOutcome(JobState.SUCCEEDED, retryable=False)


async def generate_shot_clip(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as generate_shot_image."""
    async with SessionLocal() as db:
        outcome = await run_generate_shot_clip(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


async def render_final(ctx: dict[str, Any], job_id: str) -> str:
    """The arq task. Same shape as render_preview."""
    async with SessionLocal() as db:
        outcome = await run_render_final(db, uuid.UUID(job_id))
        attempts = (
            await db.execute(select(Job.attempts).where(Job.id == uuid.UUID(job_id)))
        ).scalar_one_or_none()
        await db.commit()

    if outcome.retryable:
        raise Retry(defer=2 ** (attempts or 1))
    return outcome.state.value


class WorkerSettings:
    """arq's entry point: `arq jhalmo.worker.WorkerSettings`."""

    functions: ClassVar[list[WorkerCoroutine]] = [
        generate_script,
        generate_characters,
        generate_character_image,
        map_shot_characters,
        generate_shot_image,
        generate_speech,
        generate_music,
        render_preview,
        generate_shot_clip,
        render_final,
        expand_story,
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    #: arq checks `job_try > max_tries` before executing, so this gates the
    #: explicit Retry above, not just arq's own automatic retries. Set below
    #: MAX_ATTEMPTS and a retryable failure is dropped rather than retried.
    max_tries = MAX_ATTEMPTS
    #: Long enough for a preview render, which the worker waits on in
    #: line (M5-D10). settings.render_timeout_seconds bounds the render
    #: itself; this has to be comfortably above it, or arq kills the job
    #: while the render service is still working and nothing records why.
    job_timeout = settings.render_timeout_seconds + 120
