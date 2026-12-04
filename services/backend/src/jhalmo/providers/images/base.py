from typing import Any, Protocol

from jhalmo.providers.base import ProviderResult


class ImageProvider(Protocol):
    name: str
    model: str

    async def generate(
        self, *, prompt: str, refs: list[bytes], params: dict[str, Any]
    ) -> ProviderResult: ...
