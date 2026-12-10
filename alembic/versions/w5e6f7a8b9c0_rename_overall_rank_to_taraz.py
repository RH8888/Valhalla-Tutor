"""rename overall_rank to taraz on exam results

Revision ID: w5e6f7a8b9c0
Revises: v4d5e6f7a8b9
Create Date: 2026-12-10 22:45:00.000000
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "w5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "v4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("student_exam_results", schema=None) as batch_op:
        batch_op.alter_column("overall_rank", new_column_name="taraz")
    with op.batch_alter_table("historical_exam_results", schema=None) as batch_op:
        batch_op.alter_column("overall_rank", new_column_name="taraz")


def downgrade() -> None:
    with op.batch_alter_table("historical_exam_results", schema=None) as batch_op:
        batch_op.alter_column("taraz", new_column_name="overall_rank")
    with op.batch_alter_table("student_exam_results", schema=None) as batch_op:
        batch_op.alter_column("taraz", new_column_name="overall_rank")
