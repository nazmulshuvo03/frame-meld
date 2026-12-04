"""What a performed clip is made from (spec 14.2), in one place.

`request_clip` and the staleness engine both call `plan_clip`, so the inputs
a clip is charged for and the inputs it is later judged stale against can
never disagree.
"""

import uuid
from dataclasses import dataclass

from jhalmo.models.cast import Character, CharacterImage
from jhalmo.models.script import DialogueKind, Shot
from jhalmo.models.shots import AudioClip, ShotImage
from jhalmo.providers.video.base import AudioMode
from jhalmo.providers.video.registry import video_provider_class
from jhalmo.shots.generation import clip_prompt
from jhalmo.shots.hashes import clip_prompt_hash, shot_clip_input_hash


@dataclass(frozen=True)
class ClipPlan:
    prompt: str
    #: The sheets to send, in M4 order (character order_index), capped at
    #: the model's max_refs with the speaker always kept.
    refs: list[CharacterImage]
    #: The approved still, if it has bytes.
    still: ShotImage | None
    #: The recorded on-screen line, sent when the shot needs one.
    audio: AudioClip | None
    audio_mode: AudioMode
    input_hash: str
    #: In-shot characters (speaker included) with no sheet to send.
    missing_sheets: list[str]
    #: An on-screen line the model needs and that has not been recorded.
    missing_line: bool


def needs_line(shot: Shot, audio_mode: AudioMode) -> bool:
    return (
        shot.dialogue_kind is DialogueKind.ON_SCREEN
        and bool(shot.speech_text.strip())
        and audio_mode != "none"
    )


def plan_clip(
    shot: Shot,
    *,
    cast: list[Character],
    speaker: Character | None,
    sheets: dict[uuid.UUID, CharacterImage],
    still: ShotImage | None,
    line: AudioClip | None,
) -> ClipPlan:
    """Pure: everything comes in, nothing is read.

    `cast` is the shot's characters in order_index order; `sheets` maps
    character id to its one sheet with bytes; `line` is the shot's recorded
    audio, whatever its kind.
    """
    provider = video_provider_class()
    audio_mode: AudioMode = provider.audio_mode

    # The speaker's sheet is sent even when the casting pass left them out
    # of the shot: a driven model needs the face it animates (Review Focus 1).
    people = list(cast)
    if speaker is not None and all(c.id != speaker.id for c in people):
        people.append(speaker)
        people.sort(key=lambda c: c.order_index)

    missing = [c.name or "this character" for c in people if c.id not in sheets]
    with_sheets = [c for c in people if c.id in sheets]
    if len(with_sheets) > provider.max_refs:
        # Truncated in sheet order, but never dropping the speaker.
        keep_speaker = speaker is not None and speaker.id in sheets
        others = [c for c in with_sheets if speaker is None or c.id != speaker.id]
        kept = others[: provider.max_refs - keep_speaker]
        if keep_speaker:
            kept.append(speaker)
        with_sheets = sorted(kept, key=lambda c: c.order_index)
    refs = [sheets[c.id] for c in with_sheets]

    still = still if still is not None and still.asset_id is not None else None
    audio: AudioClip | None = None
    if needs_line(shot, audio_mode) and line is not None and line.asset_id is not None:
        audio = line

    prompt = clip_prompt(shot, None if speaker is None else speaker.name)
    input_hash = shot_clip_input_hash(
        clip_prompt_hash(prompt, shot.duration_sec),
        [sheet.content_hash for sheet in refs],
        None if still is None else still.content_hash,
        None if audio is None else audio.content_hash,
    )
    return ClipPlan(
        prompt=prompt,
        refs=refs,
        still=still,
        audio=audio,
        audio_mode=audio_mode,
        input_hash=input_hash,
        missing_sheets=missing,
        missing_line=needs_line(shot, audio_mode) and audio is None,
    )
