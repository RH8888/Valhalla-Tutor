"""Add teacher profiles, subject/student assignments, academic Q&A, and in-app notifications."""
from alembic import op
import sqlalchemy as sa

revision = "a1c2d3e4f5a6"
down_revision = "z8b9c0d1e2f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teacher_profiles",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("bio", sa.String(length=1000), nullable=True),
        sa.Column("avatar_path", sa.String(length=500), nullable=True),
        sa.Column("avatar_mime", sa.String(length=80), nullable=True),
        sa.Column("student_scope_mode", sa.String(length=20), nullable=False, server_default="all_eligible"),
        sa.Column("is_available", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("daily_capacity", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "student_scope_mode IN ('all_eligible', 'assigned_only')",
            name="ck_teacher_profiles_student_scope_mode",
        ),
        sa.CheckConstraint(
            "daily_capacity IS NULL OR daily_capacity >= 1",
            name="ck_teacher_profiles_daily_capacity_positive",
        ),
    )
    op.create_index("ix_teacher_profiles_is_available", "teacher_profiles", ["is_available"])

    op.create_table(
        "teacher_subject_assignments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "teacher_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "subject_id",
            sa.Uuid(),
            sa.ForeignKey("subjects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("allowed_grades", sa.JSON(), nullable=True),
        sa.Column("allowed_track_ids", sa.JSON(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("teacher_user_id", "subject_id", name="uq_teacher_subject_assignment"),
    )
    op.create_index("ix_teacher_subject_assignments_teacher_user_id", "teacher_subject_assignments", ["teacher_user_id"])
    op.create_index("ix_teacher_subject_assignments_subject_id", "teacher_subject_assignments", ["subject_id"])

    op.create_table(
        "teacher_student_assignments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "teacher_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "student_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "assigned_by_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("teacher_user_id", "student_id", name="uq_teacher_student_assignment"),
    )
    op.create_index("ix_teacher_student_assignments_teacher_user_id", "teacher_student_assignments", ["teacher_user_id"])
    op.create_index("ix_teacher_student_assignments_student_id", "teacher_student_assignments", ["student_id"])

    op.create_table(
        "qa_settings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("qa_enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("daily_question_limit_per_student", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("max_open_questions_per_student", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("max_attachment_size_mb", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("allowed_attachment_types", sa.JSON(), nullable=False),
        sa.Column("auto_assignment_enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("expected_response_hours", sa.Integer(), nullable=False, server_default="24"),
        sa.Column("allow_student_reopen", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("reopen_window_days", sa.Integer(), nullable=False, server_default="7"),
        sa.Column("ratings_enabled", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column("disabled_subject_ids", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_qa_settings_singleton"),
        sa.CheckConstraint(
            "daily_question_limit_per_student >= 1 AND daily_question_limit_per_student <= 100",
            name="ck_qa_settings_daily_limit",
        ),
        sa.CheckConstraint(
            "max_open_questions_per_student >= 1 AND max_open_questions_per_student <= 100",
            name="ck_qa_settings_max_open",
        ),
        sa.CheckConstraint(
            "max_attachment_size_mb >= 1 AND max_attachment_size_mb <= 25",
            name="ck_qa_settings_max_att_mb",
        ),
        sa.CheckConstraint(
            "expected_response_hours >= 1 AND expected_response_hours <= 336",
            name="ck_qa_settings_sla_hours",
        ),
        sa.CheckConstraint(
            "reopen_window_days >= 0 AND reopen_window_days <= 365",
            name="ck_qa_settings_reopen_days",
        ),
    )

    op.create_table(
        "qa_questions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("assigned_teacher_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("assignment_mode", sa.String(length=20), nullable=False, server_default="auto"),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="new"),
        sa.Column("reference_type", sa.String(length=30), nullable=True),
        sa.Column(
            "reference_assignment_id",
            sa.Uuid(),
            sa.ForeignKey("plan_assignments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reference_book_id", sa.Uuid(), sa.ForeignKey("books.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "reference_chapter_id",
            sa.Uuid(),
            sa.ForeignKey("book_chapters.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "reference_practice_exam_id",
            sa.Uuid(),
            sa.ForeignKey("practice_exams.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reference_question_number", sa.Integer(), nullable=True),
        sa.Column("reference_label_snapshot", sa.String(length=255), nullable=True),
        sa.Column("student_unread_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("teacher_unread_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_response_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("overdue_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reopened_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rating", sa.Integer(), nullable=True),
        sa.Column("rating_comment", sa.String(length=500), nullable=True),
        sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "rating IS NULL OR (rating >= 1 AND rating <= 5)",
            name="ck_qa_questions_rating_range",
        ),
    )
    op.create_index("ix_qa_questions_student_id", "qa_questions", ["student_id"])
    op.create_index("ix_qa_questions_subject_id", "qa_questions", ["subject_id"])
    op.create_index("ix_qa_questions_assigned_teacher_id", "qa_questions", ["assigned_teacher_id"])
    op.create_index("ix_qa_questions_status", "qa_questions", ["status"])
    op.create_index("ix_qa_questions_last_message_at", "qa_questions", ["last_message_at"])
    op.create_index("ix_qa_questions_created_at", "qa_questions", ["created_at"])
    op.create_index("ix_qa_questions_teacher_status", "qa_questions", ["assigned_teacher_id", "status"])
    op.create_index("ix_qa_questions_student_status", "qa_questions", ["student_id", "status"])
    op.create_index("ix_qa_questions_subject_status", "qa_questions", ["subject_id", "status"])

    op.create_table(
        "qa_messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sender_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sender_role_label", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_clarification_request", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("is_hidden_by_moderation", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("moderation_reason", sa.String(length=300), nullable=True),
        sa.Column("moderated_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("moderated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_qa_messages_question_id", "qa_messages", ["question_id"])
    op.create_index("ix_qa_messages_sender_id", "qa_messages", ["sender_id"])
    op.create_index("ix_qa_messages_created_at", "qa_messages", ["created_at"])
    op.create_index("ix_qa_messages_question_created", "qa_messages", ["question_id", "created_at"])

    op.create_table(
        "qa_attachments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("message_id", sa.Uuid(), sa.ForeignKey("qa_messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("storage_path", sa.String(length=500), nullable=False),
        sa.Column("original_name", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=120), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("attachment_kind", sa.String(length=20), nullable=False),
        sa.Column("voice_duration_seconds", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_qa_attachments_message_id", "qa_attachments", ["message_id"])
    op.create_index("ix_qa_attachments_question_id", "qa_attachments", ["question_id"])

    op.create_table(
        "qa_bookmarks",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("qa_questions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("note", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "qa_answer_templates",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("teacher_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_qa_answer_templates_teacher_user_id", "qa_answer_templates", ["teacher_user_id"])

    op.create_table(
        "qa_audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("question_id", sa.Uuid(), sa.ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_qa_audit_logs_question_id", "qa_audit_logs", ["question_id"])
    op.create_index("ix_qa_audit_logs_actor_id", "qa_audit_logs", ["actor_id"])
    op.create_index("ix_qa_audit_logs_action", "qa_audit_logs", ["action"])
    op.create_index("ix_qa_audit_logs_created_at", "qa_audit_logs", ["created_at"])

    op.create_table(
        "in_app_notifications",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("category", sa.String(length=40), nullable=False, server_default="qa"),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=180), nullable=False),
        sa.Column("body", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("link_url", sa.String(length=300), nullable=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_in_app_notifications_user_id", "in_app_notifications", ["user_id"])
    op.create_index("ix_in_app_notifications_category", "in_app_notifications", ["category"])
    op.create_index("ix_in_app_notifications_is_read", "in_app_notifications", ["is_read"])
    op.create_index("ix_in_app_notifications_created_at", "in_app_notifications", ["created_at"])
    op.create_index(
        "ix_in_app_notifications_user_read_created",
        "in_app_notifications",
        ["user_id", "is_read", "created_at"],
    )


def downgrade() -> None:
    op.drop_table("in_app_notifications")
    op.drop_table("qa_audit_logs")
    op.drop_table("qa_answer_templates")
    op.drop_table("qa_bookmarks")
    op.drop_table("qa_attachments")
    op.drop_table("qa_messages")
    op.drop_table("qa_questions")
    op.drop_table("qa_settings")
    op.drop_table("teacher_student_assignments")
    op.drop_table("teacher_subject_assignments")
    op.drop_table("teacher_profiles")
