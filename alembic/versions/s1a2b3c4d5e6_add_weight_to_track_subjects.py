"""add weight to track_subjects

Revision ID: s1a2b3c4d5e6
Revises: r9a0b1c2d3e4
Create Date: 2026-12-10 20:46:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "s1a2b3c4d5e6"
down_revision: Union[str, Sequence[str], None] = "r9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "track_subjects",
        sa.Column("weight", sa.Float(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("track_subjects", "weight")
