import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _StrippedTitle:
    """Shared by ProjectCreate and ProjectRename. min_length=1 only rejects an
    empty string -- "   " passes it as written, since it is not empty until
    stripped. Stripped rather than merely rejected, so "  My Film  " does
    not force the caller to trim it themselves; rejected only when nothing
    is left after stripping."""

    @field_validator("title", mode="before")
    @classmethod
    def _strip_and_reject_blank(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError("title must not be blank")
            return stripped
        return value


class ProjectCreate(_StrippedTitle, BaseModel):
    title: str = Field(default="Untitled Project", min_length=1, max_length=200)


class ProjectRename(_StrippedTitle, BaseModel):
    title: str = Field(min_length=1, max_length=200)


class StorySave(BaseModel):
    # No min_length: clearing the editor is a valid save.
    text: str = Field(max_length=200_000)
    # The content_hash the client believes it is editing. Omitted on the
    # first save after a load; sent on every save after that, so a second
    # tab cannot silently overwrite the first.
    if_content_hash: str | None = Field(default=None, min_length=64, max_length=64)


class StoryExpand(BaseModel):
    # A premise is a few sentences; the cap only stops a pasted novel.
    premise: str = Field(min_length=1, max_length=4_000)
    #: Required to overwrite a story that already has text (409 otherwise).
    replace: bool = False


class StoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    text: str
    premise: str
    content_hash: str
    updated_at: datetime


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    stage: str
    status: str
    aspect_ratio: str
    created_at: datetime
    updated_at: datetime


class ProjectDetail(ProjectOut):
    story: StoryOut | None
