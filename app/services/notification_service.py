"""In-app notifications and privacy-preserving Q&A notification dispatchers."""
from __future__ import annotations

import logging
import uuid
from typing import List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.models.qa import InAppNotification, QaQuestion
from app.models.subject import Subject
from app.models.user import User, UserRole

_logger = logging.getLogger(__name__)


def create_in_app_notification(
    db: Session,
    *,
    user_id: uuid.UUID,
    event_type: str,
    title: str,
    body: str = "",
    link_url: Optional[str] = None,
    category: str = "qa",
    commit: bool = False,
) -> InAppNotification:
    notif = InAppNotification(
        user_id=user_id,
        category=(category or "qa")[:40],
        event_type=(event_type or "info")[:64],
        title=(title or "")[:180],
        body=(body or "")[:500],
        link_url=(link_url[:300] if link_url else None),
        is_read=False,
    )
    db.add(notif)
    if commit:
        db.commit()
        db.refresh(notif)
    else:
        db.flush()
    return notif


def list_user_notifications(
    db: Session,
    user_id: uuid.UUID,
    *,
    limit: int = 25,
    unread_only: bool = False,
) -> List[InAppNotification]:
    safe_limit = max(1, min(100, int(limit or 25)))
    query = db.query(InAppNotification).filter(InAppNotification.user_id == user_id)
    if unread_only:
        query = query.filter(InAppNotification.is_read.is_(False))
    return (
        query.order_by(InAppNotification.created_at.desc())
        .limit(safe_limit)
        .all()
    )


def count_unread_notifications(db: Session, user_id: uuid.UUID) -> int:
    return int(
        db.query(func.count(InAppNotification.id))
        .filter(
            InAppNotification.user_id == user_id,
            InAppNotification.is_read.is_(False),
        )
        .scalar()
        or 0
    )


def mark_notification_read(
    db: Session,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
) -> bool:
    notif = (
        db.query(InAppNotification)
        .filter(
            InAppNotification.id == notification_id,
            InAppNotification.user_id == user_id,
        )
        .first()
    )
    if notif is None:
        return False
    if not notif.is_read:
        notif.is_read = True
        notif.read_at = now_utc()
        db.commit()
    return True


def mark_all_notifications_read(db: Session, user_id: uuid.UUID) -> int:
    cur_now = now_utc()
    count = (
        db.query(InAppNotification)
        .filter(
            InAppNotification.user_id == user_id,
            InAppNotification.is_read.is_(False),
        )
        .update({"is_read": True, "read_at": cur_now}, synchronize_session=False)
    )
    db.commit()
    return int(count or 0)


def _subject_name(db: Session, question: QaQuestion) -> str:
    if question.subject is not None:
        return question.subject.name
    subj = db.get(Subject, question.subject_id)
    return subj.name if subj is not None else "درس"


def _safe_send_qa_telegram(
    db: Session,
    *,
    user: Optional[User],
    event_type: str,
    idempotency_key: str,
    title_fa: str,
    subject_name: str,
    target_path: str,
) -> None:
    if user is None or not user.is_active or not user.telegram_chat_id:
        return
    try:
        from app.services.telegram_service import send_qa_telegram_notification

        send_qa_telegram_notification(
            db,
            user=user,
            event_type=event_type,
            idempotency_key=idempotency_key,
            title_fa=title_fa,
            subject_name=subject_name,
            target_path=target_path,
        )
    except Exception as exc:
        _logger.debug("Non-fatal QA Telegram notification skipped (%s).", type(exc).__name__)


def _get_qa_admin_recipients(db: Session) -> List[User]:
    """Return active Owner and staff holding qa.reassign or qa.view_all."""
    from app.services.rbac_service import user_has_any_permission

    staff = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .all()
    )
    out: List[User] = []
    for u in staff:
        if u.is_owner or user_has_any_permission(db, u, ("qa.reassign", "qa.view_all")):
            out.append(u)
    return out


def notify_qa_question_assigned(
    db: Session,
    question: QaQuestion,
    teacher: User,
) -> None:
    subj_name = _subject_name(db, question)
    link = f"/teacher/questions/{question.id}"
    create_in_app_notification(
        db,
        user_id=teacher.id,
        category="qa",
        event_type="qa_assigned",
        title="پرسش رفع اشکال جدید به شما تخصیص یافت",
        body=f"درس: {subj_name} — {question.title[:100]}",
        link_url=link,
        commit=False,
    )
    _safe_send_qa_telegram(
        db,
        user=teacher,
        event_type="qa_assigned",
        idempotency_key=f"qa_assigned:{question.id}:{teacher.id}:v{question.version}",
        title_fa="پرسش رفع اشکال جدید به شما تخصیص یافت",
        subject_name=subj_name,
        target_path=link,
    )


def notify_qa_pending_assignment(
    db: Session,
    question: QaQuestion,
) -> None:
    subj_name = _subject_name(db, question)
    link = f"/tutor/admin/qa/questions/{question.id}"
    admins = _get_qa_admin_recipients(db)
    for admin in admins:
        create_in_app_notification(
            db,
            user_id=admin.id,
            category="qa",
            event_type="qa_pending_assignment",
            title="پرسش در انتظار تخصیص دبیر",
            body=f"دبیر واجد شرایطی برای درس {subj_name} یافت نشد.",
            link_url=link,
            commit=False,
        )
        _safe_send_qa_telegram(
            db,
            user=admin,
            event_type="qa_pending_assignment",
            idempotency_key=f"qa_pending:{question.id}:{admin.id}",
            title_fa="پرسش جدید در انتظار تخصیص دبیر",
            subject_name=subj_name,
            target_path=link,
        )


def notify_qa_teacher_replied(
    db: Session,
    question: QaQuestion,
    teacher: User,
    *,
    is_clarification: bool = False,
    message_id: Optional[uuid.UUID] = None,
) -> None:
    subj_name = _subject_name(db, question)
    link = f"/student/qa/{question.id}"
    if is_clarification:
        event_type = "qa_clarification_requested"
        title = "دبیر درخواست توضیح بیشتر ثبت کرد"
    else:
        event_type = "qa_teacher_replied"
        title = "پاسخ جدید به پرسش رفع اشکال شما"
    create_in_app_notification(
        db,
        user_id=question.student_id,
        category="qa",
        event_type=event_type,
        title=title,
        body=f"درس: {subj_name} — {question.title[:100]}",
        link_url=link,
        commit=False,
    )
    student = db.get(User, question.student_id)
    idem = f"{event_type}:{question.id}:{message_id or uuid.uuid4().hex[:8]}"
    _safe_send_qa_telegram(
        db,
        user=student,
        event_type=event_type,
        idempotency_key=idem,
        title_fa=title,
        subject_name=subj_name,
        target_path=link,
    )


def notify_qa_student_followup(
    db: Session,
    question: QaQuestion,
    student: User,
    *,
    message_id: Optional[uuid.UUID] = None,
) -> None:
    if not question.assigned_teacher_id:
        return
    subj_name = _subject_name(db, question)
    link = f"/teacher/questions/{question.id}"
    create_in_app_notification(
        db,
        user_id=question.assigned_teacher_id,
        category="qa",
        event_type="qa_student_followup",
        title="پیام جدید دانش‌آموز در پرسش رفع اشکال",
        body=f"درس: {subj_name} — {question.title[:100]}",
        link_url=link,
        commit=False,
    )
    teacher = db.get(User, question.assigned_teacher_id)
    idem = f"qa_followup:{question.id}:{message_id or uuid.uuid4().hex[:8]}"
    _safe_send_qa_telegram(
        db,
        user=teacher,
        event_type="qa_student_followup",
        idempotency_key=idem,
        title_fa="پیام جدید دانش‌آموز در پرسش رفع اشکال",
        subject_name=subj_name,
        target_path=link,
    )


def notify_qa_question_reassigned(
    db: Session,
    question: QaQuestion,
    new_teacher: User,
) -> None:
    subj_name = _subject_name(db, question)
    teacher_link = f"/teacher/questions/{question.id}"
    student_link = f"/student/qa/{question.id}"
    create_in_app_notification(
        db,
        user_id=new_teacher.id,
        category="qa",
        event_type="qa_reassigned",
        title="یک پرسش رفع اشکال به شما بازتخصیص یافت",
        body=f"درس: {subj_name} — {question.title[:100]}",
        link_url=teacher_link,
        commit=False,
    )
    _safe_send_qa_telegram(
        db,
        user=new_teacher,
        event_type="qa_reassigned",
        idempotency_key=f"qa_reassigned_t:{question.id}:{new_teacher.id}:v{question.version}",
        title_fa="پرسش رفع اشکال به شما بازتخصیص یافت",
        subject_name=subj_name,
        target_path=teacher_link,
    )
    create_in_app_notification(
        db,
        user_id=question.student_id,
        category="qa",
        event_type="qa_reassigned",
        title="دبیر پرسش رفع اشکال شما تغییر کرد",
        body=f"درس: {subj_name} — دبیر جدید: {new_teacher.full_name}",
        link_url=student_link,
        commit=False,
    )
    student = db.get(User, question.student_id)
    _safe_send_qa_telegram(
        db,
        user=student,
        event_type="qa_reassigned",
        idempotency_key=f"qa_reassigned_s:{question.id}:{new_teacher.id}:v{question.version}",
        title_fa="دبیر پرسش رفع اشکال شما به‌روزرسانی شد",
        subject_name=subj_name,
        target_path=student_link,
    )


def notify_qa_question_overdue(
    db: Session,
    question: QaQuestion,
) -> None:
    subj_name = _subject_name(db, question)
    if question.assigned_teacher_id:
        t_link = f"/teacher/questions/{question.id}"
        create_in_app_notification(
            db,
            user_id=question.assigned_teacher_id,
            category="qa",
            event_type="qa_overdue",
            title="هشدار تأخیر در پاسخ‌گویی به پرسش",
            body=f"درس: {subj_name} — {question.title[:100]}",
            link_url=t_link,
            commit=False,
        )
        teacher = db.get(User, question.assigned_teacher_id)
        _safe_send_qa_telegram(
            db,
            user=teacher,
            event_type="qa_overdue",
            idempotency_key=f"qa_overdue_t:{question.id}",
            title_fa="هشدار تأخیر در پاسخ‌گویی به پرسش رفع اشکال",
            subject_name=subj_name,
            target_path=t_link,
        )
    a_link = f"/tutor/admin/qa/questions/{question.id}"
    for admin in _get_qa_admin_recipients(db):
        if admin.id == question.assigned_teacher_id:
            continue
        create_in_app_notification(
            db,
            user_id=admin.id,
            category="qa",
            event_type="qa_overdue",
            title="پرسش رفع اشکال بدون پاسخ بیش از مهلت",
            body=f"درس: {subj_name} — {question.title[:100]}",
            link_url=a_link,
            commit=False,
        )
        _safe_send_qa_telegram(
            db,
            user=admin,
            event_type="qa_overdue",
            idempotency_key=f"qa_overdue_a:{question.id}:{admin.id}",
            title_fa="هشدار تأخیر پاسخ در یک پرسش رفع اشکال",
            subject_name=subj_name,
            target_path=a_link,
        )
