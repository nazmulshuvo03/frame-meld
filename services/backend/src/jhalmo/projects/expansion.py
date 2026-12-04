"""Expand a short premise into the full story (spec 14, M7 Task 3)."""

import json
from typing import Any

from jhalmo.config import settings
from jhalmo.hashing import canonical_hash
from jhalmo.providers.base import ProviderResponseError

#: Bump whenever the prompt or the schema changes in a way that would
#: expand the same premise differently. Part of the job's input hash, so a
#: bump makes "Write the full story" run again rather than return the old job.
EXPAND_PROMPT_VERSION = 1

#: A one-field object rather than plain text: every LLM adapter already
#: speaks structured output, and a schema keeps a model from wrapping the
#: story in commentary ("Here is your story: ...").
STORY_JSON_SCHEMA: dict[str, Any] = {
    "name": "story",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["story"],
        "properties": {"story": {"type": "string"}},
    },
}

_SYSTEM = """\
You are a screenwriter. The user message is the premise of a short film, \
verbatim. Expand this premise into a complete short story of 600-1,500 words \
for a 1-3 minute film. Keep every name and event the premise gives. Name each \
character. Write scenes with dialogue: the characters will speak their own \
lines on camera. Return only the story.
"""


def build_expand_messages(premise: str) -> tuple[str, str]:
    """The premise is the whole user message, so the stub's empty-input
    refusal fires for a blank one, as it does for an empty story."""
    return _SYSTEM, premise


def expand_input_hash(premise: str) -> str:
    """What would produce this story if it were expanded right now. Reads the
    current provider configuration, like every other input hash (M2-D2)."""
    return canonical_hash(
        {
            "kind": "expand_story",
            "premise": premise,
            "prompt_version": EXPAND_PROMPT_VERSION,
            "provider": settings.llm_provider,
            "model": settings.llm_model,
        }
    )


def parse_expansion(text: str) -> str:
    """The story, or a terminal ProviderResponseError the user can read."""
    try:
        story = json.loads(text)["story"]
    except (TypeError, KeyError, json.JSONDecodeError) as exc:
        raise ProviderResponseError(
            "The model did not return a story. Try writing it again."
        ) from exc
    if not isinstance(story, str) or not story.strip():
        raise ProviderResponseError("The model returned an empty story. Try writing it again.")
    return story.strip()
