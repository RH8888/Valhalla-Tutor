"""add_student_telegram_linking_and_logs

Revision ID: n5c6d7e8f9a0
Revises: m4b5c6d7e8f9
Create Date: 2026-12-03 15:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "n5c6d7e8f9a0"
down_revision: Union[str, Sequence[str], None] = "m4b5c6d7e8f9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Student Telegram linking & notification preferences on users
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("telegram_username", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("telegram_linked_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("telegram_link_token", sa.String(length=128), nullable=True))
        batch_op.add_column(
            sa.Column("telegram_link_token_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("tg_notify_billing", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        batch_op.add_column(
            sa.Column("tg_notify_academic", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        batch_op.add_column(
            sa.Column("tg_notify_messages", sa.Boolean(), nullable=False, server_default=sa.true())
        )

    op.create_index("ix_users_telegram_chat_id", "users", ["telegram_chat_id"], unique=True)
    op.create_index("ix_users_telegram_link_token", "users", ["telegram_link_token"], unique=True)

    # 2. Idempotent Telegram notification delivery audit log
    op.create_table(
        "telegram_notification_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="sent"),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('sent', 'failed', 'skipped')",
            name="ck_tg_notif_status",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_telegram_notification_logs_user_id",
        "telegram_notification_logs",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_telegram_notification_logs_event_type",
        "telegram_notification_logs",
        ["event_type"],
        unique=False,
    )
    op.create_index(
        "ix_telegram_notification_logs_idempotency_key",
        "telegram_notification_logs",
        ["idempotency_key"],
        unique=True,
    )
    op.create_index(
        "ix_telegram_notification_logs_created_at",
        "telegram_notification_logs",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_telegram_notification_logs_created_at", table_name="telegram_notification_logs")
    op.drop_index("ix_telegram_notification_logs_idempotency_key", table_name="telegram_notification_logs")
    op.drop_index("ix_telegram_notification_logs_event_type", table_name="telegram_notification_logs")
    op.drop_index("ix_telegram_notification_logs_user_id", table_name="telegram_notification_logs")
    op.drop_table("telegram_notification_logs")

    op.drop_index("ix_users_telegram_link_token", table_name="users")
    op.drop_index("ix_users_telegram_chat_id", table_name="users")

    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("tg_notify_messages")
        batch_op.drop_column("tg_notify_academic")
        batch_op.drop_column("tg_notify_billing")
        batch_op.drop_column("telegram_link_token_expires_at")
        batch_op.drop_column("telegram_link_token")
        batch_op.drop_column("telegram_linked_at")
        batch_op.drop_column("telegram_username")
        batch_op.drop_column("telegram_chat_id")
