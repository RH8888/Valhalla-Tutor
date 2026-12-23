"""Safe cleanup function that removes ONLY demo/mega-demo records and demo files."""
from typing import Iterable, Sequence
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session

from app.core.storage import get_upload_base_path
from app.models.billing import IncomingPaymentSms, Invoice, ZibalPaymentAttempt
from app.models.book import Book, BookChapter
from app.models.bug_report import (
    BugAuditLog,
    BugReport,
    BugReportAttachment,
    BugReportComment,
    ErrorGroup,
    ErrorOccurrence,
)
from app.models.comparison import SavedComparisonGroup
from app.models.exam import (
    Exam,
    ExamAuditLog,
    ExamGradeTrackConfig,
    ExamReportingGroup,
    ExamReportingGroupSubject,
    ExamSeriesAssignment,
    ExamSession,
    ExamSessionAudit,
    ExamSubjectConfiguration,
    ExamTrackConfiguration,
    ExternalExamAssignment,
    HistoricalExamResult,
    HistoricalExamSubjectResult,
    StudentExamGroupResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.meeting import (
    MeetingReminder,
    MeetingRescheduleHistory,
    TutorMeeting,
    WeeklyScheduleItem,
    WeeklyScheduleProposal,
)
from app.models.message import Conversation, Message
from app.models.exam_analysis import ExamQuestionAnalysis
from app.models.org_chart import (
    OrgAuditLog,
    OrgDelegation,
    OrgDepartment,
    OrgMembership,
    OrgNodePosition,
    OrgPosition,
    OrgRelationship,
    OrgStaffProfile,
    OrgStudentTeamHistory,
    OrgTeam,
)
from app.models.plan import CompletionAuditLog, PlanAssignment, StudyPlan
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamAssignment,
    PracticeExamBooklet,
    PracticeExamQuestion,
    PracticeExamReportingGroup,
    StudentPracticeAnswer,
    StudentPracticeAttempt,
    StudentPracticeBookletAttempt,
)
from app.models.qa import (
    InAppNotification,
    QaAnswerTemplate,
    QaAttachment,
    QaAuditLog,
    QaBookmark,
    QaMessage,
    QaQuestion,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherSubjectAssignment,
)
from app.models.radar import (
    RadarAlert,
    RadarAuditLog,
    RadarFollowup,
    RadarRuleOverride,
    RadarStudentAbsence,
)
from app.models.rbac import (
    RbacAuditLog,
    StaffAccessScope,
    StaffApprovalRequest,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.session import UserSession
from app.models.subject import Subject, SubjectGrade
from app.models.track import AcademicTrack, student_custom_subjects, track_subjects
from app.models.user import User
from app.models.workspace_ux import (
    CommandPaletteItem,
    StudentPreviewAuditLog,
    StudentPreviewSession,
)

DEMO_TITLE_PREFIX = "[دمو]"
DEMO_TAG_MARKER = "[دمو]"


def _chunked(items: Sequence, size: int = 500) -> Iterable[Sequence]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _delete_where_in(db: Session, target, column, ids: Sequence) -> int:
    if not ids:
        return 0
    total = 0
    for chunk in _chunked(list(ids), 500):
        res = db.execute(delete(target).where(column.in_(chunk)))
        total += res.rowcount or 0
    return total


def _scalar_ids(db: Session, stmt) -> list:
    return list(db.execute(stmt).scalars().all())


def cleanup_demo_data(db: Session) -> dict[str, int]:
    """Safely delete all demo/mega-tagged records and files without touching real data or settings."""
    counts: dict[str, int] = {}

    demo_user_filter = and_(
        or_(
            User.username.startswith("demo_", autoescape=True),
            User.username.startswith("mega_", autoescape=True),
        ),
        or_(
            User.is_owner.is_(False),
            User.username == "demo_headtutor",
        ),
    )
    demo_user_ids = _scalar_ids(db, select(User.id).where(demo_user_filter))
    demo_exam_ids = _scalar_ids(db, select(Exam.id).where(Exam.title.startswith(DEMO_TITLE_PREFIX, autoescape=True)))
    demo_practice_ids = _scalar_ids(
        db, select(PracticeExam.id).where(PracticeExam.title.startswith(DEMO_TITLE_PREFIX, autoescape=True))
    )
    demo_book_ids = _scalar_ids(db, select(Book.id).where(Book.title.startswith(DEMO_TITLE_PREFIX, autoescape=True)))

    # 1. Study plans, assignments, and completion audit logs (RESTRICT on assignment_id & performed_by_id)
    plan_filters = [StudyPlan.title.startswith(DEMO_TITLE_PREFIX, autoescape=True)]
    if demo_user_ids:
        plan_filters.append(StudyPlan.student_id.in_(demo_user_ids))
        plan_filters.append(StudyPlan.tutor_id.in_(demo_user_ids))
    demo_plan_ids = _scalar_ids(db, select(StudyPlan.id).where(or_(*plan_filters)))

    assignment_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            assignment_id_set.update(
                _scalar_ids(db, select(PlanAssignment.id).where(PlanAssignment.student_id.in_(chunk)))
            )
    if demo_plan_ids:
        for chunk in _chunked(demo_plan_ids):
            assignment_id_set.update(
                _scalar_ids(db, select(PlanAssignment.id).where(PlanAssignment.study_plan_id.in_(chunk)))
            )
    if demo_book_ids:
        for chunk in _chunked(demo_book_ids):
            assignment_id_set.update(
                _scalar_ids(db, select(PlanAssignment.id).where(PlanAssignment.book_id.in_(chunk)))
            )
    demo_assignment_ids = list(assignment_id_set)

    audit_deleted = _delete_where_in(db, CompletionAuditLog, CompletionAuditLog.assignment_id, demo_assignment_ids)
    if demo_user_ids:
        audit_deleted += _delete_where_in(db, CompletionAuditLog, CompletionAuditLog.student_id, demo_user_ids)
        audit_deleted += _delete_where_in(db, CompletionAuditLog, CompletionAuditLog.performed_by_id, demo_user_ids)
    counts["completion_audit_logs"] = audit_deleted
    counts["plan_assignments"] = _delete_where_in(db, PlanAssignment, PlanAssignment.id, demo_assignment_ids)
    counts["study_plans"] = _delete_where_in(db, StudyPlan, StudyPlan.id, demo_plan_ids)

    # 2. Meetings, reminders, reschedule history, and weekly scheduler proposals
    meeting_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            meeting_id_set.update(
                _scalar_ids(
                    db,
                    select(TutorMeeting.id).where(
                        or_(TutorMeeting.student_id.in_(chunk), TutorMeeting.tutor_id.in_(chunk))
                    ),
                )
            )
    demo_meeting_ids = list(meeting_id_set)

    proposal_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            proposal_id_set.update(
                _scalar_ids(db, select(WeeklyScheduleProposal.id).where(WeeklyScheduleProposal.tutor_id.in_(chunk)))
            )
            proposal_id_set.update(
                _scalar_ids(
                    db,
                    select(WeeklyScheduleItem.proposal_id).where(WeeklyScheduleItem.student_id.in_(chunk)).distinct(),
                )
            )
    if demo_meeting_ids:
        for chunk in _chunked(demo_meeting_ids):
            proposal_id_set.update(
                _scalar_ids(
                    db,
                    select(WeeklyScheduleItem.proposal_id).where(WeeklyScheduleItem.meeting_id.in_(chunk)).distinct(),
                )
            )
    demo_proposal_ids = list(proposal_id_set)

    item_deleted = _delete_where_in(db, WeeklyScheduleItem, WeeklyScheduleItem.proposal_id, demo_proposal_ids)
    if demo_user_ids:
        item_deleted += _delete_where_in(db, WeeklyScheduleItem, WeeklyScheduleItem.student_id, demo_user_ids)
    counts["weekly_schedule_items"] = item_deleted
    counts["weekly_schedule_proposals"] = _delete_where_in(
        db, WeeklyScheduleProposal, WeeklyScheduleProposal.id, demo_proposal_ids
    )
    rem_deleted = _delete_where_in(db, MeetingReminder, MeetingReminder.meeting_id, demo_meeting_ids)
    if demo_user_ids:
        rem_deleted += _delete_where_in(db, MeetingReminder, MeetingReminder.tutor_id, demo_user_ids)
    counts["meeting_reminders"] = rem_deleted
    counts["meeting_reschedule_history"] = _delete_where_in(
        db, MeetingRescheduleHistory, MeetingRescheduleHistory.meeting_id, demo_meeting_ids
    )
    counts["tutor_meetings"] = _delete_where_in(db, TutorMeeting, TutorMeeting.id, demo_meeting_ids)

    # 3. Conversations & messages
    conv_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            conv_id_set.update(
                _scalar_ids(
                    db,
                    select(Conversation.id).where(
                        or_(Conversation.student_id.in_(chunk), Conversation.tutor_id.in_(chunk))
                    ),
                )
            )
    demo_conv_ids = list(conv_id_set)
    msg_deleted = _delete_where_in(db, Message, Message.conversation_id, demo_conv_ids)
    if demo_user_ids:
        msg_deleted += _delete_where_in(db, Message, Message.sender_id, demo_user_ids)
    counts["messages"] = msg_deleted
    counts["conversations"] = _delete_where_in(db, Conversation, Conversation.id, demo_conv_ids)

    # 3b. Exam question analyses (must precede deleting practice attempts & exam results)
    counts["exam_question_analyses"] = _delete_where_in(
        db, ExamQuestionAnalysis, ExamQuestionAnalysis.student_id, demo_user_ids
    )

    # 4. Practice exams & attempts
    attempt_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            attempt_id_set.update(
                _scalar_ids(
                    db, select(StudentPracticeAttempt.id).where(StudentPracticeAttempt.student_id.in_(chunk))
                )
            )
    if demo_practice_ids:
        for chunk in _chunked(demo_practice_ids):
            attempt_id_set.update(
                _scalar_ids(
                    db, select(StudentPracticeAttempt.id).where(StudentPracticeAttempt.practice_exam_id.in_(chunk))
                )
            )
    demo_attempt_ids = list(attempt_id_set)

    counts["practice_answers"] = _delete_where_in(
        db, StudentPracticeAnswer, StudentPracticeAnswer.attempt_id, demo_attempt_ids
    )
    counts["practice_booklet_attempts"] = _delete_where_in(
        db, StudentPracticeBookletAttempt, StudentPracticeBookletAttempt.attempt_id, demo_attempt_ids
    )
    counts["practice_attempts"] = _delete_where_in(
        db, StudentPracticeAttempt, StudentPracticeAttempt.id, demo_attempt_ids
    )
    pa_deleted = _delete_where_in(
        db, PracticeExamAssignment, PracticeExamAssignment.practice_exam_id, demo_practice_ids
    )
    if demo_user_ids:
        pa_deleted += _delete_where_in(
            db, PracticeExamAssignment, PracticeExamAssignment.student_id, demo_user_ids
        )
    counts["practice_exam_assignments"] = pa_deleted
    counts["practice_exam_questions"] = _delete_where_in(
        db, PracticeExamQuestion, PracticeExamQuestion.practice_exam_id, demo_practice_ids
    )
    counts["practice_exam_reporting_groups"] = _delete_where_in(
        db, PracticeExamReportingGroup, PracticeExamReportingGroup.practice_exam_id, demo_practice_ids
    )
    counts["practice_exam_booklets"] = _delete_where_in(
        db, PracticeExamBooklet, PracticeExamBooklet.practice_exam_id, demo_practice_ids
    )
    counts["practice_exams"] = _delete_where_in(db, PracticeExam, PracticeExam.id, demo_practice_ids)

    # 5. External exams, sessions, results & historical exams
    demo_session_ids = _scalar_ids(
        db, select(ExamSession.id).where(ExamSession.exam_id.in_(demo_exam_ids))
    ) if demo_exam_ids else []

    result_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            result_id_set.update(
                _scalar_ids(db, select(StudentExamResult.id).where(StudentExamResult.student_id.in_(chunk)))
            )
    if demo_session_ids:
        for chunk in _chunked(demo_session_ids):
            result_id_set.update(
                _scalar_ids(db, select(StudentExamResult.id).where(StudentExamResult.exam_session_id.in_(chunk)))
            )
    demo_result_ids = list(result_id_set)

    counts["exam_group_results"] = _delete_where_in(
        db, StudentExamGroupResult, StudentExamGroupResult.student_exam_result_id, demo_result_ids
    )
    counts["exam_subject_results"] = _delete_where_in(
        db, StudentExamSubjectResult, StudentExamSubjectResult.student_exam_result_id, demo_result_ids
    )
    counts["exam_results"] = _delete_where_in(db, StudentExamResult, StudentExamResult.id, demo_result_ids)

    exam_audit_deleted = _delete_where_in(db, ExamAuditLog, ExamAuditLog.exam_id, demo_exam_ids)
    if demo_user_ids:
        exam_audit_deleted += _delete_where_in(db, ExamAuditLog, ExamAuditLog.actor_id, demo_user_ids)
    counts["exam_audit_logs"] = exam_audit_deleted

    session_audit_deleted = _delete_where_in(
        db, ExamSessionAudit, ExamSessionAudit.exam_session_id, demo_session_ids
    )
    if demo_user_ids:
        session_audit_deleted += _delete_where_in(db, ExamSessionAudit, ExamSessionAudit.actor_id, demo_user_ids)
    counts["exam_session_audits"] = session_audit_deleted

    ext_assign_deleted = _delete_where_in(
        db, ExternalExamAssignment, ExternalExamAssignment.exam_session_id, demo_session_ids
    )
    if demo_user_ids:
        ext_assign_deleted += _delete_where_in(
            db, ExternalExamAssignment, ExternalExamAssignment.student_id, demo_user_ids
        )
    counts["external_exam_assignments"] = ext_assign_deleted

    demo_tc_ids = (
        _scalar_ids(
            db, select(ExamTrackConfiguration.id).where(ExamTrackConfiguration.exam_session_id.in_(demo_session_ids))
        )
        if demo_session_ids
        else []
    )
    counts["exam_subject_configurations"] = _delete_where_in(
        db, ExamSubjectConfiguration, ExamSubjectConfiguration.exam_track_config_id, demo_tc_ids
    )
    counts["exam_track_configurations"] = _delete_where_in(
        db, ExamTrackConfiguration, ExamTrackConfiguration.id, demo_tc_ids
    )

    demo_gtc_ids = (
        _scalar_ids(db, select(ExamGradeTrackConfig.id).where(ExamGradeTrackConfig.exam_id.in_(demo_exam_ids)))
        if demo_exam_ids
        else []
    )
    rg_id_set = set()
    if demo_session_ids:
        for chunk in _chunked(demo_session_ids):
            rg_id_set.update(
                _scalar_ids(db, select(ExamReportingGroup.id).where(ExamReportingGroup.exam_session_id.in_(chunk)))
            )
    if demo_gtc_ids:
        for chunk in _chunked(demo_gtc_ids):
            rg_id_set.update(
                _scalar_ids(
                    db, select(ExamReportingGroup.id).where(ExamReportingGroup.exam_grade_track_config_id.in_(chunk))
                )
            )
    demo_rg_ids = list(rg_id_set)
    counts["exam_reporting_group_subjects"] = _delete_where_in(
        db, ExamReportingGroupSubject, ExamReportingGroupSubject.group_id, demo_rg_ids
    )
    counts["exam_reporting_groups"] = _delete_where_in(db, ExamReportingGroup, ExamReportingGroup.id, demo_rg_ids)
    counts["exam_grade_track_configs"] = _delete_where_in(
        db, ExamGradeTrackConfig, ExamGradeTrackConfig.id, demo_gtc_ids
    )

    sa_deleted = _delete_where_in(db, ExamSeriesAssignment, ExamSeriesAssignment.exam_id, demo_exam_ids)
    if demo_user_ids:
        sa_deleted += _delete_where_in(db, ExamSeriesAssignment, ExamSeriesAssignment.student_id, demo_user_ids)
    counts["exam_series_assignments"] = sa_deleted
    counts["exam_sessions"] = _delete_where_in(db, ExamSession, ExamSession.id, demo_session_ids)
    counts["exams"] = _delete_where_in(db, Exam, Exam.id, demo_exam_ids)

    hist_id_set = set(
        _scalar_ids(
            db,
            select(HistoricalExamResult.id).where(
                HistoricalExamResult.exam_name.startswith(DEMO_TITLE_PREFIX, autoescape=True)
            ),
        )
    )
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            hist_id_set.update(
                _scalar_ids(db, select(HistoricalExamResult.id).where(HistoricalExamResult.student_id.in_(chunk)))
            )
    demo_hist_ids = list(hist_id_set)
    counts["historical_exam_subject_results"] = _delete_where_in(
        db, HistoricalExamSubjectResult, HistoricalExamSubjectResult.historical_exam_result_id, demo_hist_ids
    )
    counts["historical_exams"] = _delete_where_in(db, HistoricalExamResult, HistoricalExamResult.id, demo_hist_ids)

    # 6. Books
    counts["book_chapters"] = _delete_where_in(db, BookChapter, BookChapter.book_id, demo_book_ids)
    counts["books"] = _delete_where_in(db, Book, Book.id, demo_book_ids)

    # 6b. Teachers, Q&A, notifications, and Smart Radar rows owned by demo users
    q_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            q_id_set.update(
                _scalar_ids(
                    db,
                    select(QaQuestion.id).where(
                        or_(QaQuestion.student_id.in_(chunk), QaQuestion.assigned_teacher_id.in_(chunk))
                    ),
                )
            )
    demo_q_ids = list(q_id_set)
    counts["qa_bookmarks"] = _delete_where_in(db, QaBookmark, QaBookmark.question_id, demo_q_ids)
    if demo_user_ids:
        counts["qa_bookmarks"] += _delete_where_in(db, QaBookmark, QaBookmark.user_id, demo_user_ids)
    counts["qa_audit_logs"] = _delete_where_in(db, QaAuditLog, QaAuditLog.question_id, demo_q_ids)
    if demo_user_ids:
        counts["qa_audit_logs"] += _delete_where_in(db, QaAuditLog, QaAuditLog.actor_id, demo_user_ids)
    counts["qa_attachments"] = _delete_where_in(db, QaAttachment, QaAttachment.question_id, demo_q_ids)
    counts["qa_messages"] = _delete_where_in(db, QaMessage, QaMessage.question_id, demo_q_ids)
    counts["qa_questions"] = _delete_where_in(db, QaQuestion, QaQuestion.id, demo_q_ids)
    counts["qa_answer_templates"] = _delete_where_in(db, QaAnswerTemplate, QaAnswerTemplate.teacher_user_id, demo_user_ids)
    counts["teacher_student_assignments"] = _delete_where_in(
        db, TeacherStudentAssignment, TeacherStudentAssignment.student_id, demo_user_ids
    ) + _delete_where_in(
        db, TeacherStudentAssignment, TeacherStudentAssignment.teacher_user_id, demo_user_ids
    )
    counts["teacher_subject_assignments"] = _delete_where_in(
        db, TeacherSubjectAssignment, TeacherSubjectAssignment.teacher_user_id, demo_user_ids
    )
    counts["teacher_profiles"] = _delete_where_in(db, TeacherProfile, TeacherProfile.user_id, demo_user_ids)
    counts["in_app_notifications"] = _delete_where_in(db, InAppNotification, InAppNotification.user_id, demo_user_ids)

    alert_id_set = set()
    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            alert_id_set.update(
                _scalar_ids(
                    db,
                    select(RadarAlert.id).where(
                        or_(RadarAlert.student_id.in_(chunk), RadarAlert.assigned_staff_id.in_(chunk))
                    ),
                )
            )
    demo_alert_ids = list(alert_id_set)
    counts["radar_followups"] = _delete_where_in(db, RadarFollowup, RadarFollowup.alert_id, demo_alert_ids)
    if demo_user_ids:
        counts["radar_followups"] += _delete_where_in(db, RadarFollowup, RadarFollowup.student_id, demo_user_ids)
        counts["radar_followups"] += _delete_where_in(db, RadarFollowup, RadarFollowup.author_id, demo_user_ids)
    radar_audit_del = _delete_where_in(db, RadarAuditLog, RadarAuditLog.actor_id, demo_user_ids)
    radar_audit_del += db.execute(delete(RadarAuditLog).where(RadarAuditLog.action == "RADAR_DEMO_EVALUATED")).rowcount or 0
    counts["radar_audit_logs"] = radar_audit_del
    counts["radar_alerts"] = _delete_where_in(db, RadarAlert, RadarAlert.id, demo_alert_ids)
    counts["radar_rule_overrides"] = _delete_where_in(db, RadarRuleOverride, RadarRuleOverride.student_id, demo_user_ids)
    counts["radar_student_absences"] = _delete_where_in(db, RadarStudentAbsence, RadarStudentAbsence.student_id, demo_user_ids)

    # 6c. Billing invoices & demo bank SMS (break circular nullable FKs first)
    demo_invoice_ids = (
        _scalar_ids(db, select(Invoice.id).where(Invoice.student_id.in_(demo_user_ids)))
        if demo_user_ids
        else []
    )
    sms_id_set = set(
        _scalar_ids(
            db,
            select(IncomingPaymentSms.id).where(
                IncomingPaymentSms.idempotency_hash.startswith("demo_", autoescape=True)
            ),
        )
    )
    if demo_invoice_ids:
        for chunk in _chunked(demo_invoice_ids):
            sms_id_set.update(
                _scalar_ids(db, select(IncomingPaymentSms.id).where(IncomingPaymentSms.matched_invoice_id.in_(chunk)))
            )
    demo_sms_ids = list(sms_id_set)
    for chunk in _chunked(demo_invoice_ids):
        db.execute(update(Invoice).where(Invoice.id.in_(chunk)).values(matched_sms_id=None))
    for chunk in _chunked(demo_sms_ids):
        db.execute(update(IncomingPaymentSms).where(IncomingPaymentSms.id.in_(chunk)).values(matched_invoice_id=None))
    counts["zibal_payment_attempts"] = _delete_where_in(
        db, ZibalPaymentAttempt, ZibalPaymentAttempt.invoice_id, demo_invoice_ids
    )
    counts["incoming_payment_sms"] = _delete_where_in(db, IncomingPaymentSms, IncomingPaymentSms.id, demo_sms_ids)
    counts["invoices"] = _delete_where_in(db, Invoice, Invoice.id, demo_invoice_ids)

    # 6d. Bug reports, error groups, comparison groups & UX items
    demo_err_group_ids = _scalar_ids(
        db, select(ErrorGroup.id).where(ErrorGroup.fingerprint.startswith("demo_", autoescape=True))
    )
    bug_filters = [BugReport.reference_id.startswith("DMBUG", autoescape=True)]
    if demo_user_ids:
        bug_filters.append(BugReport.reporter_id.in_(demo_user_ids))
    demo_bug_report_ids = _scalar_ids(db, select(BugReport.id).where(or_(*bug_filters)))
    bug_audit_del = _delete_where_in(db, BugAuditLog, BugAuditLog.actor_id, demo_user_ids)
    if demo_err_group_ids:
        bug_audit_del += _delete_where_in(
            db, BugAuditLog, BugAuditLog.target_id, [str(x) for x in demo_err_group_ids]
        )
    counts["bug_audit_logs"] = bug_audit_del
    counts["bug_report_comments"] = (
        _delete_where_in(db, BugReportComment, BugReportComment.report_id, demo_bug_report_ids)
        + _delete_where_in(db, BugReportComment, BugReportComment.error_group_id, demo_err_group_ids)
        + _delete_where_in(db, BugReportComment, BugReportComment.author_id, demo_user_ids)
    )
    counts["bug_report_attachments"] = _delete_where_in(
        db, BugReportAttachment, BugReportAttachment.report_id, demo_bug_report_ids
    )
    counts["bug_reports"] = _delete_where_in(db, BugReport, BugReport.id, demo_bug_report_ids)
    counts["error_occurrences"] = _delete_where_in(db, ErrorOccurrence, ErrorOccurrence.group_id, demo_err_group_ids)
    counts["error_groups"] = _delete_where_in(db, ErrorGroup, ErrorGroup.id, demo_err_group_ids)

    cmp_filters = [SavedComparisonGroup.title.startswith(DEMO_TITLE_PREFIX, autoescape=True)]
    if demo_user_ids:
        cmp_filters.append(SavedComparisonGroup.owner_user_id.in_(demo_user_ids))
    counts["saved_comparison_groups"] = db.execute(delete(SavedComparisonGroup).where(or_(*cmp_filters))).rowcount or 0
    counts["command_palette_items"] = _delete_where_in(db, CommandPaletteItem, CommandPaletteItem.user_id, demo_user_ids)
    counts["student_preview_audit_logs"] = (
        _delete_where_in(db, StudentPreviewAuditLog, StudentPreviewAuditLog.staff_user_id, demo_user_ids)
        + _delete_where_in(db, StudentPreviewAuditLog, StudentPreviewAuditLog.student_id, demo_user_ids)
    )
    counts["student_preview_sessions"] = (
        _delete_where_in(db, StudentPreviewSession, StudentPreviewSession.staff_user_id, demo_user_ids)
        + _delete_where_in(db, StudentPreviewSession, StudentPreviewSession.student_id, demo_user_ids)
    )

    # 6e. Org tree, advisor teams, relationships, delegations, approvals & RBAC rows
    demo_dept_ids = _scalar_ids(
        db,
        select(OrgDepartment.id).where(
            and_(
                OrgDepartment.slug.startswith("demo-", autoescape=True),
                OrgDepartment.description.endswith(DEMO_TAG_MARKER, autoescape=True),
            )
        ),
    )
    demo_pos_ids = (
        _scalar_ids(db, select(OrgPosition.id).where(OrgPosition.department_id.in_(demo_dept_ids)))
        if demo_dept_ids
        else []
    )
    rel_filters = [OrgRelationship.notes.endswith(DEMO_TAG_MARKER, autoescape=True)]
    if demo_user_ids:
        rel_filters.append(OrgRelationship.source_user_id.in_(demo_user_ids))
        rel_filters.append(OrgRelationship.target_user_id.in_(demo_user_ids))
    counts["org_relationships"] = db.execute(delete(OrgRelationship).where(or_(*rel_filters))).rowcount or 0

    counts["org_student_team_history"] = (
        _delete_where_in(db, OrgStudentTeamHistory, OrgStudentTeamHistory.advisor_user_id, demo_user_ids)
        + _delete_where_in(db, OrgStudentTeamHistory, OrgStudentTeamHistory.student_id, demo_user_ids)
    )
    dlg_filters = [OrgDelegation.reason.endswith(DEMO_TAG_MARKER, autoescape=True)]
    if demo_user_ids:
        dlg_filters.append(OrgDelegation.delegator_user_id.in_(demo_user_ids))
        dlg_filters.append(OrgDelegation.delegate_user_id.in_(demo_user_ids))
    if demo_dept_ids:
        dlg_filters.append(OrgDelegation.department_id.in_(demo_dept_ids))
    counts["org_delegations"] = db.execute(delete(OrgDelegation).where(or_(*dlg_filters))).rowcount or 0

    mem_del = _delete_where_in(db, OrgMembership, OrgMembership.user_id, demo_user_ids)
    mem_del += _delete_where_in(db, OrgMembership, OrgMembership.department_id, demo_dept_ids)
    mem_del += _delete_where_in(db, OrgMembership, OrgMembership.position_id, demo_pos_ids)
    counts["org_memberships"] = mem_del

    if demo_user_ids:
        for chunk in _chunked(demo_user_ids):
            db.execute(update(OrgStaffProfile).where(OrgStaffProfile.manager_user_id.in_(chunk)).values(manager_user_id=None))
    if demo_dept_ids:
        for chunk in _chunked(demo_dept_ids):
            db.execute(
                update(OrgStaffProfile).where(OrgStaffProfile.primary_department_id.in_(chunk)).values(primary_department_id=None)
            )
    counts["org_staff_profiles"] = _delete_where_in(db, OrgStaffProfile, OrgStaffProfile.user_id, demo_user_ids)

    node_keys = [f"staff:{uid}" for uid in demo_user_ids] + [f"dept:{did}" for did in demo_dept_ids]
    counts["org_node_positions"] = _delete_where_in(db, OrgNodePosition, OrgNodePosition.node_key, node_keys)

    if demo_pos_ids:
        for chunk in _chunked(demo_pos_ids):
            db.execute(update(OrgPosition).where(OrgPosition.reports_to_position_id.in_(chunk)).values(reports_to_position_id=None))
    counts["org_positions"] = _delete_where_in(db, OrgPosition, OrgPosition.id, demo_pos_ids)

    if demo_dept_ids:
        for chunk in _chunked(demo_dept_ids):
            db.execute(update(OrgDepartment).where(OrgDepartment.parent_department_id.in_(chunk)).values(parent_department_id=None))
            db.execute(update(OrgDepartment).where(OrgDepartment.id.in_(chunk)).values(parent_department_id=None))
    counts["org_departments"] = _delete_where_in(db, OrgDepartment, OrgDepartment.id, demo_dept_ids)

    db.flush()
    removed_teams = 0
    team_filters = [OrgTeam.description.endswith(DEMO_TAG_MARKER, autoescape=True)]
    if demo_user_ids:
        team_filters.append(OrgTeam.advisor_user_id.in_(demo_user_ids))
    candidate_teams = db.execute(select(OrgTeam).where(or_(*team_filters))).scalars().all()
    for tm in candidate_teams:
        still_used = db.execute(select(OrgRelationship.id).where(OrgRelationship.team_id == tm.id).limit(1)).first()
        if not still_used:
            db.execute(delete(OrgTeam).where(OrgTeam.id == tm.id))
            removed_teams += 1
    counts["org_teams"] = removed_teams

    org_audit_filters = [OrgAuditLog.summary.endswith(DEMO_TAG_MARKER, autoescape=True)]
    if demo_user_ids:
        org_audit_filters.append(OrgAuditLog.actor_id.in_(demo_user_ids))
        org_audit_filters.append(OrgAuditLog.target_user_id.in_(demo_user_ids))
    counts["org_audit_logs"] = db.execute(delete(OrgAuditLog).where(or_(*org_audit_filters))).rowcount or 0

    app_filters = [StaffApprovalRequest.target_label.endswith(DEMO_TAG_MARKER, autoescape=True)]
    if demo_user_ids:
        app_filters.append(StaffApprovalRequest.requester_id.in_(demo_user_ids))
        app_filters.append(StaffApprovalRequest.target_user_id.in_(demo_user_ids))
    counts["staff_approval_requests"] = db.execute(delete(StaffApprovalRequest).where(or_(*app_filters))).rowcount or 0

    counts["staff_student_assignments"] = (
        _delete_where_in(db, StaffStudentAssignment, StaffStudentAssignment.staff_user_id, demo_user_ids)
        + _delete_where_in(db, StaffStudentAssignment, StaffStudentAssignment.student_id, demo_user_ids)
    )
    counts["staff_access_scopes"] = _delete_where_in(db, StaffAccessScope, StaffAccessScope.user_id, demo_user_ids)
    counts["staff_user_roles"] = _delete_where_in(db, StaffUserRole, StaffUserRole.user_id, demo_user_ids)
    counts["rbac_audit_logs"] = (
        _delete_where_in(db, RbacAuditLog, RbacAuditLog.actor_id, demo_user_ids)
        + _delete_where_in(db, RbacAuditLog, RbacAuditLog.target_user_id, demo_user_ids)
    )

    # 7. User sessions, custom subjects, and demo users
    counts["user_sessions"] = _delete_where_in(db, UserSession, UserSession.user_id, demo_user_ids)
    counts["student_custom_subjects"] = _delete_where_in(
        db, student_custom_subjects, student_custom_subjects.c.student_id, demo_user_ids
    )
    counts["users"] = _delete_where_in(db, User, User.id, demo_user_ids)
    counts["students"] = counts["users"]  # backward-compatible alias

    # 8. Demo-tagged tracks & subjects ONLY if they have zero remaining references
    db.flush()
    tagged_tracks = db.execute(
        select(AcademicTrack).where(AcademicTrack.description.endswith(DEMO_TAG_MARKER, autoescape=True))
    ).scalars().all()
    removed_tracks = 0
    for trk in tagged_tracks:
        in_use = any([
            db.execute(select(User.id).where(User.academic_track_id == trk.id).limit(1)).first(),
            db.execute(select(Book.id).where(Book.academic_track_id == trk.id).limit(1)).first(),
            db.execute(select(PracticeExam.id).where(PracticeExam.academic_track_id == trk.id).limit(1)).first(),
            db.execute(select(ExamTrackConfiguration.id).where(ExamTrackConfiguration.track_id == trk.id).limit(1)).first(),
            db.execute(select(ExamGradeTrackConfig.id).where(ExamGradeTrackConfig.track_id == trk.id).limit(1)).first(),
            db.execute(select(StudentExamResult.id).where(StudentExamResult.academic_track_id == trk.id).limit(1)).first(),
            db.execute(select(HistoricalExamResult.id).where(HistoricalExamResult.academic_track_id == trk.id).limit(1)).first(),
        ])
        if not in_use:
            db.execute(delete(track_subjects).where(track_subjects.c.track_id == trk.id))
            db.execute(delete(AcademicTrack).where(AcademicTrack.id == trk.id))
            removed_tracks += 1
    counts["tracks"] = removed_tracks

    tagged_subjects = db.execute(
        select(Subject).where(Subject.description.endswith(DEMO_TAG_MARKER, autoescape=True))
    ).scalars().all()
    removed_subjects = 0
    for sub in tagged_subjects:
        in_use = any([
            db.execute(select(track_subjects.c.subject_id).where(track_subjects.c.subject_id == sub.id).limit(1)).first(),
            db.execute(select(student_custom_subjects.c.subject_id).where(student_custom_subjects.c.subject_id == sub.id).limit(1)).first(),
            db.execute(select(Book.id).where(Book.subject_id == sub.id).limit(1)).first(),
            db.execute(select(PlanAssignment.id).where(PlanAssignment.subject_id == sub.id).limit(1)).first(),
            db.execute(select(ExamSubjectConfiguration.id).where(ExamSubjectConfiguration.subject_id == sub.id).limit(1)).first(),
            db.execute(select(StudentExamSubjectResult.id).where(StudentExamSubjectResult.subject_id == sub.id).limit(1)).first(),
            db.execute(select(ExamReportingGroupSubject.subject_id).where(ExamReportingGroupSubject.subject_id == sub.id).limit(1)).first(),
            db.execute(select(PracticeExamQuestion.id).where(PracticeExamQuestion.subject_id == sub.id).limit(1)).first(),
            db.execute(select(TeacherSubjectAssignment.subject_id).where(TeacherSubjectAssignment.subject_id == sub.id).limit(1)).first(),
            db.execute(select(QaQuestion.subject_id).where(QaQuestion.subject_id == sub.id).limit(1)).first(),
        ])
        if not in_use:
            db.execute(delete(SubjectGrade).where(SubjectGrade.subject_id == sub.id))
            db.execute(delete(Subject).where(Subject.id == sub.id))
            removed_subjects += 1
    counts["subjects"] = removed_subjects

    # 9. Demo PDF files on disk
    upload_base = get_upload_base_path()
    removed_files = 0
    bytes_freed = 0
    if upload_base.exists():
        for p in upload_base.rglob("demo_*.pdf"):
            try:
                bytes_freed += p.stat().st_size
                p.unlink()
                removed_files += 1
            except OSError:
                pass
    counts["files_removed"] = removed_files
    counts["bytes_freed"] = bytes_freed

    db.commit()
    return counts
