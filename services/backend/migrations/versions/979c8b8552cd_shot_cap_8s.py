"""shot cap 8s

Revision ID: 979c8b8552cd
Revises: 6de36f26b6a1
Create Date: 2026-12-05 02:12:43.082420

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '979c8b8552cd'
down_revision: Union[str, Sequence[str], None] = '6de36f26b6a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Spec 14.5: a performed shot may run to 8 seconds."""
    op.drop_constraint("ck_shots_duration_sec", "shots", type_="check")
    op.create_check_constraint(
        "ck_shots_duration_sec", "shots", "duration_sec > 0 AND duration_sec <= 8.0"
    )


def downgrade() -> None:
    """Back to 5 seconds. Longer shots are clamped first, or the old CHECK
    would refuse to be created over them."""
    op.execute("UPDATE shots SET duration_sec = 5.0 WHERE duration_sec > 5.0")
    op.drop_constraint("ck_shots_duration_sec", "shots", type_="check")
    op.create_check_constraint(
        "ck_shots_duration_sec", "shots", "duration_sec > 0 AND duration_sec <= 5.0"
    )
