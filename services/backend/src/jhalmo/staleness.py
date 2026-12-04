import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from jhalmo.cast.hashes import (
    character_image_input_hash,
    characters_input_hash,
    visual_hash_for_character,
)
from jhalmo.models.cast import Character, CharacterImage, CharacterImageKind
from jhalmo.models.project import Project, Story
from jhalmo.models.render import Render
from jhalmo.models.script import ArtifactState, Scene, Shot
from jhalmo.models.shots import (
    AudioClip,
    AudioKind,
    AudioOwnerType,
    ShotCharacter,
    ShotClip,
    ShotImage,
)
from jhalmo.providers.speech.voices import DEFAULT_VOICE_ID
from jhalmo.render.hashes import (
    music_clip_input_hash,
    music_hash_for_project,
    music_prompt,
    render_input_hash,
)
from jhalmo.script.hashes import script_input_hash
from jhalmo.shots.clips import plan_clip
from jhalmo.shots.hashes import (
    audio_clip_input_hash,
    shot_image_input_hash,
    speech_hash_for_shot,
    visual_hash_for_shot,
)

# Only these two states are recomputed. A row that is `empty` has nothing to
# be stale about; a `generating` row is owned by a worker that is about to
# write it; a `failed` row's problem is not its inputs. (D5)
_RECOMPUTABLE = (ArtifactState.FRESH, ArtifactState.STALE)


@dataclass(frozen=True)
class StalenessReport:
    stale_scenes: int
    stale_shots: int
    stale_characters: int
    stale_sheets: int
    stale_stills: int
    stale_audio: int
    #: The Project's one score, and its one preview. Counted rather than
    #: flagged as booleans so a caller reads every field of this report
    #: the same way.
    stale_music: int
    stale_renders: int
    stale_clips: int
    #: How many rows this call actually moved. Zero means the API can skip
    #: telling the user anything changed.
    changed: int


def _reconcile(row, expected: str, now: datetime) -> int:
    """Move one row between fresh and stale, and say whether it moved.

    The whole staleness rule, in one place: compare the hash the row was
    generated from against the hash its inputs would produce right now.
    Extracted rather than repeated per node type -- four copies of this
    comparison is four chances for one of them to drift.
    """
    if row.state not in _RECOMPUTABLE:
        return 0
    wanted = ArtifactState.FRESH if row.input_hash == expected else ArtifactState.STALE
    if row.state is wanted:
        return 0
    row.state = wanted
    row.updated_at = now
    return 1


async def recompute_staleness(db: DbSession, project_id: uuid.UUID) -> StalenessReport:
    """Bring every generated row in one Project back in line with its inputs.

    The one place staleness is decided, so there is one answer rather than
    one per call site. Called after any edit to an upstream artifact —
    in M2 that means the story.

    Rows are never regenerated here and never deleted: regeneration costs
    money, so it stays an explicit user action (spec §4.1). All this does is
    flip `state` between `fresh` and `stale`, in both directions.

    Loads the rows rather than issuing a bulk UPDATE. A Project holds at most
    30 shots (spec §1), and the D5 filter plus the per-row counts are far
    clearer in Python than in SQL. Revisit if a Project ever holds thousands.
    """
    project = (
        await db.execute(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if project is None:
        return StalenessReport(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    story = (
        await db.execute(select(Story).where(Story.project_id == project_id))
    ).scalar_one_or_none()
    if story is None:
        return StalenessReport(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)

    expected = script_input_hash(story.content_hash)

    scenes = list((await db.execute(select(Scene).where(Scene.project_id == project_id))).scalars())
    shots = list(
        (
            await db.execute(
                select(Shot)
                .join(Scene, Shot.scene_id == Scene.id)
                .where(Scene.project_id == project_id)
            )
        ).scalars()
    )

    characters = list(
        (await db.execute(select(Character).where(Character.project_id == project_id))).scalars()
    )
    images = list(
        (
            await db.execute(
                select(CharacterImage)
                .join(Character, CharacterImage.character_id == Character.id)
                .where(Character.project_id == project_id)
            )
        ).scalars()
    )

    now = datetime.now(UTC)
    changed = 0
    for row in (*scenes, *shots):
        changed += _reconcile(row, expected, now)

    expected_cast = characters_input_hash(story.content_hash)
    for character in characters:
        changed += _reconcile(character, expected_cast, now)

    # Each sheet is compared against its OWN character's current content --
    # not against one Project-wide expectation, because that is what the
    # two-hash rule means here: editing one character's appearance must
    # invalidate that character's sheet and no one else's.
    by_id = {character.id: character for character in characters}
    for image in images:
        owner = by_id.get(image.character_id)
        if owner is None:
            continue
        changed += _reconcile(
            image, character_image_input_hash(visual_hash_for_character(owner), image.kind), now
        )

    # Stills are the first multi-parent node (M4-D2): each one is compared
    # against its own shot's visual hash *and* the current content_hash of
    # every sheet it referenced. `ref_character_image_ids` is the historical
    # record of what was sent, so a sheet that has since been redrawn moves
    # its content_hash and the still that used it correctly goes stale.
    shots_by_id = {shot.id: shot for shot in shots}
    sheet_content = {image.id: image.content_hash for image in images}
    stills = list(
        (
            await db.execute(
                select(ShotImage)
                .join(Shot, ShotImage.shot_id == Shot.id)
                .join(Scene, Shot.scene_id == Scene.id)
                .where(Scene.project_id == project_id)
            )
        ).scalars()
    )
    # What the shot references *now*, which is not the same as what the
    # still was drawn from: adding a character to a shot must invalidate a
    # still that was drawn without them.
    current_refs: dict[uuid.UUID, list[str]] = {}
    for shot_id, image_id in (
        await db.execute(
            select(ShotCharacter.shot_id, CharacterImage.id)
            .join(Character, ShotCharacter.character_id == Character.id)
            .join(CharacterImage, CharacterImage.character_id == Character.id)
            .where(Character.project_id == project_id)
        )
    ).all():
        content = sheet_content.get(image_id)
        if content:
            current_refs.setdefault(shot_id, []).append(content)

    for still in stills:
        shot = shots_by_id.get(still.shot_id)
        if shot is None:
            continue
        changed += _reconcile(
            still,
            shot_image_input_hash(visual_hash_for_shot(shot), current_refs.get(still.shot_id, [])),
            now,
        )

    # A performed clip keys on every input it was made from (spec 14.2):
    # its prompt, the sheets of everyone in the shot, the still and the
    # recorded line. plan_clip is the one definition, shared with
    # request_clip, so what was charged for and what is judged stale agree.
    videos = list(
        (
            await db.execute(
                select(ShotClip)
                .join(Shot, ShotClip.shot_id == Shot.id)
                .join(Scene, Shot.scene_id == Scene.id)
                .where(Scene.project_id == project_id)
            )
        ).scalars()
    )
    if videos:
        cast_by_shot: dict[uuid.UUID, list[Character]] = {}
        for shot_id, character_id in (
            await db.execute(
                select(ShotCharacter.shot_id, ShotCharacter.character_id).where(
                    ShotCharacter.shot_id.in_(list(shots_by_id))
                )
            )
        ).all():
            if character_id in by_id:
                cast_by_shot.setdefault(shot_id, []).append(by_id[character_id])
        sheets = {
            image.character_id: image
            for image in images
            if image.kind is CharacterImageKind.SHEET and image.asset_id is not None
        }
        still_by_shot = {still.shot_id: still for still in stills}
        lines = {
            line.owner_id: line
            for line in (
                await db.execute(
                    select(AudioClip).where(
                        AudioClip.owner_type == AudioOwnerType.SHOT,
                        AudioClip.owner_id.in_(list(shots_by_id)),
                    )
                )
            ).scalars()
        }
        for video in videos:
            shot = shots_by_id.get(video.shot_id)
            if shot is None:
                continue
            plan = plan_clip(
                shot,
                cast=sorted(cast_by_shot.get(shot.id, []), key=lambda c: c.order_index),
                speaker=by_id.get(shot.speaker_character_id),
                sheets=sheets,
                still=still_by_shot.get(shot.id),
                line=lines.get(shot.id),
            )
            changed += _reconcile(video, plan.input_hash, now)

    clips = list(
        (
            await db.execute(
                select(AudioClip).where(
                    AudioClip.owner_type == AudioOwnerType.SHOT,
                    AudioClip.owner_id.in_(list(shots_by_id)),
                )
            )
        ).scalars()
    )
    # The clip's own voice_id, not the speaker's current one. Both are
    # compared: the hash covers the voice the clip was recorded in, and
    # `_voice_now` below is what it would be recorded in today, so changing
    # a character's voice invalidates their lines and nothing else.
    voices = {character.id: character.voice_id or DEFAULT_VOICE_ID for character in characters}
    for clip in clips:
        shot = shots_by_id.get(clip.owner_id)
        if shot is None:
            continue
        voice_now = (
            DEFAULT_VOICE_ID
            if shot.speaker_character_id is None
            else voices.get(shot.speaker_character_id, DEFAULT_VOICE_ID)
        )
        changed += _reconcile(
            clip, audio_clip_input_hash(speech_hash_for_shot(shot, voice_now), clip.kind), now
        )

    # The score keys on the Project's own title, style and scene headings, and
    # on the film's length (M5-D3). It deliberately does not key on the
    # stills or the spoken lines, so redrawing a face never re-scores a
    # film -- but re-heading a scene, or changing a shot's duration, does.
    music = (
        (
            await db.execute(
                select(AudioClip).where(
                    AudioClip.owner_type == AudioOwnerType.PROJECT,
                    AudioClip.owner_id == project_id,
                    AudioClip.kind == AudioKind.MUSIC,
                )
            )
        )
        .scalars()
        .all()
    )
    if music:
        ordered_scenes = sorted(scenes, key=lambda scene: scene.order_index)
        film_seconds = float(sum(shot.duration_sec for shot in shots))
        expected_music = music_clip_input_hash(
            music_hash_for_project(music_prompt(project, ordered_scenes), film_seconds)
        )
        for track in music:
            changed += _reconcile(track, expected_music, now)

    # The render is the last node in spec 4.1's graph and the only one with
    # every other node upstream of it. It is reconciled against the spec
    # that would be assembled right now -- which is why build_scene_spec
    # lives in the render service and is imported here rather than
    # reimplemented: two answers to "what film is this" is one answer too
    # many.
    renders = list(
        (await db.execute(select(Render).where(Render.project_id == project_id))).scalars()
    )
    if renders:
        # Imported here rather than at module scope: render.service imports
        # projects.service, which would close a cycle back through this module.
        from jhalmo.render.service import MissingStills, NothingToRender, build_scene_spec

        for render in renders:
            try:
                spec = await build_scene_spec(db, project_id, render.kind)
            except (MissingStills, NothingToRender):
                # A film that can no longer be assembled at all -- a still
                # was regenerated and is mid-flight, or the script went
                # away. Stale rather than failed: the file it produced is
                # still watchable and still that user's, it just no longer
                # describes the Project.
                changed += _reconcile(render, "", now)
                continue
            changed += _reconcile(
                render, render_input_hash(spec.to_hash_payload(), render.kind), now
            )

    if changed:
        await db.flush()

    return StalenessReport(
        stale_scenes=sum(1 for scene in scenes if scene.state is ArtifactState.STALE),
        stale_shots=sum(1 for shot in shots if shot.state is ArtifactState.STALE),
        stale_characters=sum(1 for c in characters if c.state is ArtifactState.STALE),
        stale_sheets=sum(1 for image in images if image.state is ArtifactState.STALE),
        stale_stills=sum(1 for still in stills if still.state is ArtifactState.STALE),
        stale_audio=sum(1 for clip in clips if clip.state is ArtifactState.STALE),
        stale_music=sum(1 for track in music if track.state is ArtifactState.STALE),
        stale_renders=sum(1 for r in renders if r.state is ArtifactState.STALE),
        stale_clips=sum(1 for v in videos if v.state is ArtifactState.STALE),
        changed=changed,
    )
