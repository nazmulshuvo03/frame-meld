"""story premise expand job

Revision ID: 7cd99641fb2f
Revises: 979c8b8552cd
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7cd99641fb2f'
down_revision: Union[str, Sequence[str], None] = '979c8b8552cd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported from jhalmo.models.job, for the reason
# 77f9548e4df1 gives: a migration describes the schema at one point in time.
_JOB_KINDS_BEFORE = (
    'generate_script',
    'generate_characters',
    'generate_character_image',
    'generate_shot_image',
    'generate_speech',
    'generate_music',
    'render_preview',
    'generate_shot_clip',
    'render_final',
    'map_shot_characters',
)
_JOB_KINDS_AFTER = _JOB_KINDS_BEFORE + ('expand_story',)


def _job_kind_check(values: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{value}'" for value in values) + ")"


def upgrade() -> None:
    """Add stories.premise and the expand_story job kind."""
    op.add_column('stories', sa.Column('premise', sa.Text(), server_default='', nullable=False))
    # Hand-written: autogenerate does not diff the body of a CHECK.
    op.drop_constraint('job_kind', 'jobs', type_='check')
    op.create_check_constraint('job_kind', 'jobs', sa.text(_job_kind_check(_JOB_KINDS_AFTER)))


def downgrade() -> None:
    # expand_story rows would violate the narrower CHECK.
    op.execute("DELETE FROM jobs WHERE kind = 'expand_story'")
    op.drop_constraint('job_kind', 'jobs', type_='check')
    op.create_check_constraint('job_kind', 'jobs', sa.text(_job_kind_check(_JOB_KINDS_BEFORE)))
    op.drop_column('stories', 'premise')
