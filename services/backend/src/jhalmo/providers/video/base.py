from typing import Any, Literal, Protocol

from jhalmo.providers.base import ProviderResult

#: Who voices an on-screen line (spec 14.3).
#:  - "driven": the model takes our recorded WAV and moves the lips to it;
#:    the clip's soundtrack is that WAV.
#:  - "native": the model writes its own soundtrack from the quoted line in
#:    the prompt; our WAV is not sent.
#:  - "none": a silent clip; the Final lays our recorded line over it.
AudioMode = Literal["driven", "native", "none"]


class VideoProvider(Protocol):
    """Spec section 3.3's third adapter, and the expensive one.

    Since M7 (spec 14.2) a clip is the cast performing its shot: `prompt`
    carries the scene, the action and any quoted line with its speaker;
    `refs` are the character sheets of everyone in the shot, so faces hold
    across the film; `first_frame` is the approved still, if there is one;
    `audio` is the speaker's recorded line, sent only to a `driven` model.

    Everything arrives as *bytes* rather than URLs. The worker already holds
    them to hash them, and a URL would mean a provider's fetcher had to reach
    this deployment -- a network topology requirement hidden inside a type
    signature. A hosted adapter that wants a URL can upload and get one.
    """

    name: str
    model: str
    audio_mode: AudioMode
    #: How many reference images the model accepts. The caller truncates.
    max_refs: int

    async def animate(
        self,
        *,
        prompt: str,
        refs: list[bytes],
        first_frame: bytes | None,
        audio: bytes | None,
        duration_sec: float,
        params: dict[str, Any],
    ) -> ProviderResult: ...
