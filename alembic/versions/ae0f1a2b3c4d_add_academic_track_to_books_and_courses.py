"""add academic_track_id to books and courses

Revision ID: ae0f1a2b3c4d
Revises: 9d0e1f2a3b4c
Create Date: 2026-11-29 17:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "ae0f1a2b3c4d"
down_revision: Union[str, Sequence[str], None] = "9d0e1f2a3b4c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("books") as batch_op:
        batch_op.add_column(sa.Column("academic_track_id", sa.Uuid(), nullable=True))
        batch_op.create_index("ix_books_academic_track_id", ["academic_track_id"])
        batch_op.create_foreign_key(
            "fk_books_academic_track_id_academic_tracks",
            "academic_tracks",
            ["academic_track_id"],
            ["id"],
            ondelete="SET NULL",
        )

    with op.batch_alter_table("courses") as batch_op:
        batch_op.add_column(sa.Column("academic_track_id", sa.Uuid(), nullable=True))
        batch_op.create_index("ix_courses_academic_track_id", ["academic_track_id"])
        batch_op.create_foreign_key(
            "fk_courses_academic_track_id_academic_tracks",
            "academic_tracks",
            ["academic_track_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("courses") as batch_op:
        batch_op.drop_constraint(
            "fk_courses_academic_track_id_academic_tracks",
            type_="foreignkey",
        )
        batch_op.drop_index("ix_courses_academic_track_id")
        batch_op.drop_column("academic_track_id")

    with op.batch_alter_table("books") as batch_op:
        batch_op.drop_constraint(
            "fk_books_academic_track_id_academic_tracks",
            type_="foreignkey",
        )
        batch_op.drop_index("ix_books_academic_track_id")
        batch_op.drop_column("academic_track_id")
