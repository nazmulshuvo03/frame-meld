from jhalmo.config import settings
from jhalmo.providers.video.base import VideoProvider
from jhalmo.providers.video.gemini import VeoVideoProvider
from jhalmo.providers.video.stub import StubVideoProvider


def video_provider_class() -> type[VideoProvider]:
    """The configured adapter's class, without constructing it.

    Its `audio_mode` and `max_refs` are class attributes, so the clip hash
    and the staleness engine can read them without an API key -- which a
    Veo instance refuses to be built without.
    """
    if settings.video_provider == "stub":
        return StubVideoProvider
    if settings.video_provider == "veo":
        return VeoVideoProvider
    raise ValueError(f"Unknown VIDEO_PROVIDER: {settings.video_provider!r}")


def get_video_provider() -> VideoProvider:
    """Mirrors the other four registries, including the refusal to fall
    back. That matters most here: this is the only adapter whose calls cost
    dollars rather than cents, and a fallback would answer a $24 render
    with a colour field.
    """
    return video_provider_class()()
