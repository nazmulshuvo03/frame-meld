from jhalmo.config import settings
from jhalmo.providers.images.base import ImageProvider
from jhalmo.providers.images.stub import StubImageProvider


def get_image_provider() -> ImageProvider:
    """Mirrors providers/registry.py, including the lazy import: a
    stub-configured install never pays for the real adapter's imports, and
    an unknown name raises rather than falling back to the stub, which
    would let a misconfigured production instance serve placeholder
    artwork to paying users."""
    if settings.image_provider == "stub":
        return StubImageProvider()
    if settings.image_provider == "gemini":
        from jhalmo.providers.images.gemini import GeminiImageProvider

        return GeminiImageProvider()
    if settings.image_provider == "comfyui":
        from jhalmo.providers.images.comfyui import ComfyUIImageProvider

        return ComfyUIImageProvider()
    raise ValueError(f"Unknown IMAGE_PROVIDER: {settings.image_provider!r}")
