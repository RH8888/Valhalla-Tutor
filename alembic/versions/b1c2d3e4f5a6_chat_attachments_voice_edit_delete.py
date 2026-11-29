"""chat_attachments_voice_edit_delete

Revision ID: b1c2d3e4f5a6
Revises: ae0f1a2b3c4d
Create Date: 2026-11-29 18:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, Sequence[str], None] = "ae0f1a2b3c4d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("messages", schema=None) as batch_op:
        batch_op.drop_constraint("ck_messages_content_not_empty", type_="check")
        batch_op.add_column(sa.Column("attachment_path", sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column("attachment_name", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("attachment_mime", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("attachment_size", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("attachment_kind", sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column("voice_duration_seconds", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_check_constraint(
            "ck_messages_has_content_or_attachment",
            "length(trim(content)) > 0 OR attachment_path IS NOT NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("messages", schema=None) as batch_op:
        batch_op.drop_constraint("ck_messages_has_content_or_attachment", type_="check")
        batch_op.drop_column("edited_at")
        batch_op.drop_column("voice_duration_seconds")
        batch_op.drop_column("attachment_kind")
        batch_op.drop_column("attachment_size")
        batch_op.drop_column("attachment_mime")
        batch_op.drop_column("attachment_name")
        batch_op.drop_column("attachment_path")
        batch_op.create_check_constraint(
            "ck_messages_content_not_empty",
            "length(trim(content)) > 0",
        )
