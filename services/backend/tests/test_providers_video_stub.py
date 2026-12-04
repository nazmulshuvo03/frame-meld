import pytest

from jhalmo.config import settings
from jhalmo.providers.base import ProviderRefusedError
from jhalmo.providers.images.stub import solid_png
from jhalmo.providers.video.registry import get_video_provider
from jhalmo.providers.video.stub import StubVideoProvider

STILL = solid_png(8, 8, (12, 34, 56))


async def test_the_stub_returns_a_real_mp4():
    """M6-D8, and the strongest case for the rule yet: these bytes are
    stored, signed, decoded by Remotion, muxed into a second MP4 and played
    in a browser. A placeholder blob would let all five ship broken."""
    result = await StubVideoProvider().animate(
        prompt="a slow push in", refs=[], first_frame=STILL, audio=None, duration_sec=2.0, params={}
    )
    assert result.bytes_ is not None
    # An MP4's first box is `ftyp`, at offset 4 after its length.
    assert result.bytes_[4:8] == b"ftyp"
    assert result.raw["mimeType"] == "video/mp4"


async def test_two_different_stills_do_not_animate_to_the_same_clip():
    """Two shots sharing a motion prompt and holding different pictures must
    not collide -- this stands in for an *image*-to-video model."""
    first = await StubVideoProvider().animate(
        prompt="same", refs=[], first_frame=STILL, audio=None, duration_sec=1.0, params={}
    )
    second = await StubVideoProvider().animate(
        prompt="same",
        refs=[],
        first_frame=solid_png(8, 8, (200, 10, 10)),
        audio=None,
        duration_sec=1.0,
        params={},
    )
    assert first.bytes_ != second.bytes_


async def test_animating_nothing_is_refused_rather_than_billed():
    with pytest.raises(ProviderRefusedError):
        await StubVideoProvider().animate(
            prompt="x", refs=[], first_frame=b"", audio=None, duration_sec=2.0, params={}
        )


@pytest.mark.parametrize("duration", [0.0, -1.0, 8.5, 60.0])
async def test_a_clip_outside_the_model_limit_is_refused(duration):
    """The shot cap (spec 14.5) is why shots.duration_sec has a constraint.
    A caller that lost it finds out here, not in a Final render."""
    with pytest.raises(ProviderRefusedError):
        await StubVideoProvider().animate(
            prompt="x", refs=[], first_frame=STILL, audio=None, duration_sec=duration, params={}
        )


async def test_the_stub_costs_nothing():
    result = await StubVideoProvider().animate(
        prompt="x", refs=[], first_frame=STILL, audio=None, duration_sec=1.0, params={}
    )
    assert result.cost_usd == 0


def test_an_unknown_provider_name_raises_rather_than_falling_back(monkeypatch):
    """This is the adapter whose calls cost dollars rather than cents. A
    fallback would answer a $24 render with a colour field."""
    monkeypatch.setattr(settings, "video_provider", "wan")
    with pytest.raises(ValueError, match="Unknown VIDEO_PROVIDER"):
        get_video_provider()


async def test_the_same_still_given_different_instructions_differs_too():
    """The other half. A real model reads both, and keying on only one of
    them would make the other look like it had no effect -- which the
    staleness engine, sitting downstream of these bytes, would then report
    as fact.
    """
    first = await StubVideoProvider().animate(
        prompt="a slow push in", refs=[], first_frame=STILL, audio=None, duration_sec=1.0, params={}
    )
    second = await StubVideoProvider().animate(
        prompt="a violent whip pan",
        refs=[],
        first_frame=STILL,
        audio=None,
        duration_sec=1.0,
        params={},
    )
    assert first.bytes_ != second.bytes_


def test_the_veo_name_resolves_to_the_veo_adapter(monkeypatch):
    """The other half of the registry's contract. M6-D9 kept the branch
    shape so that adding Veo would be a two-line change; this pins that the
    two lines actually connect."""
    from jhalmo.providers.video.gemini import VeoVideoProvider

    monkeypatch.setattr(settings, "video_provider", "veo")
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    assert isinstance(get_video_provider(), VeoVideoProvider)


def _tone_wav(seconds: float) -> bytes:
    """A 440 Hz tone, so the AAC encoder has something other than silence."""
    import math
    import struct

    from jhalmo.providers.speech.wav import SAMPLE_RATE, wrap_pcm16

    frames = int(SAMPLE_RATE * seconds)
    pcm = b"".join(
        struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / SAMPLE_RATE)))
        for i in range(frames)
    )
    return wrap_pcm16(pcm)


def _audio_seconds(mp4: bytes) -> float | None:
    """Decode the audio stream and read how far ffmpeg got, or None if the
    file has no audio stream. ffmpeg rather than ffprobe: imageio-ffmpeg
    ships only the one binary."""
    import re
    import subprocess
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "clip.mp4"
        path.write_bytes(mp4)
        result = subprocess.run(
            [StubVideoProvider._ffmpeg(), "-i", str(path), "-map", "0:a?", "-f", "null", "-"],
            capture_output=True,
            check=False,
        )
    log = result.stderr.decode("utf-8", "replace")
    if "Audio:" not in log:
        return None
    h, m, s = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)[-1]
    return int(h) * 3600 + int(m) * 60 + float(s)


async def test_stub_muxes_driving_audio():
    """A `driven` model speaks the line it was given, so the stub's clip
    carries that WAV as its soundtrack."""
    result = await StubVideoProvider().animate(
        prompt="Ada says hello",
        refs=[STILL],
        first_frame=None,
        audio=_tone_wav(1.5),
        duration_sec=3.0,
        params={},
    )
    seconds = _audio_seconds(result.bytes_)
    assert seconds is not None
    assert abs(seconds - 1.5) <= 0.1


async def test_stub_without_audio_is_silent():
    result = await StubVideoProvider().animate(
        prompt="Ada looks out to sea",
        refs=[STILL],
        first_frame=None,
        audio=None,
        duration_sec=1.0,
        params={},
    )
    assert _audio_seconds(result.bytes_) is None


async def test_stub_refuses_more_refs_than_max():
    provider = StubVideoProvider()
    with pytest.raises(ProviderRefusedError):
        await provider.animate(
            prompt="x",
            refs=[STILL] * (provider.max_refs + 1),
            first_frame=None,
            audio=None,
            duration_sec=1.0,
            params={},
        )


def test_stub_declares_driven_audio():
    assert StubVideoProvider.audio_mode == "driven"
    assert StubVideoProvider.max_refs == 9
