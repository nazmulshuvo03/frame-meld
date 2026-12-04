"""SQLAlchemy models. Import every model module here so that
Base.metadata is populated for Alembic autogenerate and for the
test-schema fixture."""

from jhalmo.models.asset import Asset
from jhalmo.models.cast import (
    MAX_CHARACTERS,
    Character,
    CharacterImage,
    CharacterImageKind,
    CharacterRole,
)
from jhalmo.models.credits import CreditKind, CreditLedger
from jhalmo.models.job import Job, JobKind, JobState
from jhalmo.models.project import ModerationState, Project, ProjectStage, ProjectStatus, Story
from jhalmo.models.render import Render, RenderKind
from jhalmo.models.script import (
    MAX_SHOT_SECONDS,
    MAX_SHOTS,
    ArtifactState,
    CameraAngle,
    DialogueKind,
    Scene,
    Shot,
)
from jhalmo.models.shots import (
    AudioClip,
    AudioKind,
    AudioOwnerType,
    ShotCharacter,
    ShotClip,
    ShotImage,
)
from jhalmo.models.user import Session, User

__all__ = [
    "MAX_CHARACTERS",
    "MAX_SHOTS",
    "MAX_SHOT_SECONDS",
    "ArtifactState",
    "Asset",
    "AudioClip",
    "AudioKind",
    "AudioOwnerType",
    "CameraAngle",
    "Character",
    "CharacterImage",
    "CharacterImageKind",
    "CharacterRole",
    "CreditKind",
    "CreditLedger",
    "DialogueKind",
    "Job",
    "JobKind",
    "JobState",
    "ModerationState",
    "Project",
    "ProjectStage",
    "ProjectStatus",
    "Render",
    "RenderKind",
    "Scene",
    "Session",
    "Shot",
    "ShotCharacter",
    "ShotClip",
    "ShotImage",
    "Story",
    "User",
]
