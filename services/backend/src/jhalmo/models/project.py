import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from jhalmo.db import Base
from jhalmo.models.columns import enum_column


class ProjectStage(enum.StrEnum):
    STORY = "story"
    SCRIPT = "script"
    CAST = "cast"
    SHOTS = "shots"
    FILM = "film"


class ProjectStatus(enum.StrEnum):
    DRAFT = "draft"
    COMPLETE = "complete"
    ARCHIVED = "archived"


class ModerationState(enum.StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FLAGGED = "flagged"


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))

    # See jhalmo.models.columns.enum_column for why all four Enum
    # arguments are required.
    stage: Mapped[ProjectStage] = mapped_column(
        enum_column(ProjectStage, "project_stage"), default=ProjectStage.STORY
    )
    status: Mapped[ProjectStatus] = mapped_column(
        enum_column(ProjectStatus, "project_status"), default=ProjectStatus.DRAFT
    )
    moderation_state: Mapped[ModerationState] = mapped_column(
        enum_column(ModerationState, "project_moderation_state"),
        default=ModerationState.PENDING,
    )
    #: The content hash the moderation_state above applies to. Without it a
    #: `passed` verdict would outlive the text it was about, and a user
    #: could get a benign story approved and then rewrite it.
    moderation_hash: Mapped[str] = mapped_column(String(64), default="")

    aspect_ratio: Mapped[str] = mapped_column(String(10), default="16:9")
    style_preset: Mapped[str | None] = mapped_column(String(50), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    story: Mapped["Story | None"] = relationship(
        back_populates="project", cascade="all, delete-orphan", uselist=False
    )


class Story(Base):
    __tablename__ = "stories"

    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), unique=True, index=True
    )
    text: Mapped[str] = mapped_column(Text, default="")
    # The short premise "Write the full story" last expanded into `text`
    # (M7). Kept, so the user can see and re-run what produced their story.
    premise: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Renamed from input_hash in M2. A story has no generation behind it —
    # the user wrote it — so what this holds has always been a hash of the
    # row's own content. See the spec's §4.1 correction blockquote.
    content_hash: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    project: Mapped["Project"] = relationship(back_populates="story")
