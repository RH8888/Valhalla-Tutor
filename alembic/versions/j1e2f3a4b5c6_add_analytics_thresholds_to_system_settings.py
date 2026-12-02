"""add analytics thresholds to system_settings

Revision ID: j1e2f3a4b5c6
Revises: i0d1e2f3a4b5
Create Date: 2026-12-02 15:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "j1e2f3a4b5c6"
down_revision: Union[str, Sequence[str], None] = "i0d1e2f3a4b5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("analytics_weak_threshold", sa.Float(), nullable=False, server_default="60.0"),
    )
    op.add_column(
        "system_settings",
        sa.Column("analytics_mastered_threshold", sa.Float(), nullable=False, server_default="80.0"),
    )
    op.add_column(
        "system_settings",
        sa.Column("analytics_drop_threshold", sa.Float(), nullable=False, server_default="10.0"),
    )
    op.add_column(
        "system_settings",
        sa.Column("analytics_cache_ttl_seconds", sa.Integer(), nullable=False, server_default="120"),
    )


def downgrade() -> None:
    op.drop_column("system_settings", "analytics_cache_ttl_seconds")
    op.drop_column("system_settings", "analytics_drop_threshold")
    op.drop_column("system_settings", "analytics_mastered_threshold")
    op.drop_column("system_settings", "analytics_weak_threshold")
