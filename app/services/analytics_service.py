import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.i18n import format_jalali
from app.core.timezone import now_utc
from app.models.exam import (
    Exam,
    ExamSession,
    HistoricalExamResult,
    HistoricalExamSubjectResult,
    StudentExamGroupResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamQuestion,
    PracticeExamReportingGroup,
    StudentPracticeAnswer,
    StudentPracticeAttempt,
)
from app.models.settings import SystemSettings
from app.models.subject import Subject
from app.models.user import User, UserRole

DEFAULT_WEAK_THRESHOLD = 60.0
DEFAULT_MASTERED_THRESHOLD = 80.0
DEFAULT_DROP_THRESHOLD = 10.0
DEFAULT_CACHE_TTL_SECONDS = 120

_COHORT_CACHE_LOCK = threading.Lock()
_COHORT_CACHE: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}


def invalidate_analytics_cache() -> None:
    """Clear all cached cohort analytics snapshots immediately."""
    with _COHORT_CACHE_LOCK:
        _COHORT_CACHE.clear()


def get_analytics_thresholds(db: Session) -> Dict[str, Any]:
    """Read configurable analytics thresholds from SystemSettings (id=1), falling back safely."""
    try:
        row = (
            db.query(
                SystemSettings.analytics_weak_threshold,
                SystemSettings.analytics_mastered_threshold,
                SystemSettings.analytics_drop_threshold,
                SystemSettings.analytics_cache_ttl_seconds,
            )
            .filter(SystemSettings.id == 1)
            .first()
        )
        if row:
            weak = float(row[0]) if row[0] is not None else DEFAULT_WEAK_THRESHOLD
            mastered = float(row[1]) if row[1] is not None else DEFAULT_MASTERED_THRESHOLD
            drop = float(row[2]) if row[2] is not None else DEFAULT_DROP_THRESHOLD
            ttl = int(row[3]) if row[3] is not None else DEFAULT_CACHE_TTL_SECONDS
            return {
                "weak_threshold": round(max(1.0, min(95.0, weak)), 1),
                "mastered_threshold": round(max(weak + 1.0, min(100.0, mastered)), 1),
                "drop_threshold": round(max(1.0, min(100.0, drop)), 1),
                "cache_ttl_seconds": max(0, min(3600, ttl)),
            }
    except Exception:
        pass
    return {
        "weak_threshold": DEFAULT_WEAK_THRESHOLD,
        "mastered_threshold": DEFAULT_MASTERED_THRESHOLD,
        "drop_threshold": DEFAULT_DROP_THRESHOLD,
        "cache_ttl_seconds": DEFAULT_CACHE_TTL_SECONDS,
    }


def update_analytics_thresholds(
    db: Session,
    *,
    weak_threshold: float,
    mastered_threshold: float,
    drop_threshold: float,
    cache_ttl_seconds: int,
) -> Dict[str, Any]:
    """Validate and persist analytics thresholds on SystemSettings (id=1) and clear cache."""
    weak = round(float(weak_threshold), 1)
    mastered = round(float(mastered_threshold), 1)
    drop = round(float(drop_threshold), 1)
    ttl = int(cache_ttl_seconds)

    if not (1.0 <= weak <= 95.0):
        raise ValueError("Weak threshold must be between 1% and 95%.")
    if not (weak < mastered <= 100.0):
        raise ValueError("Mastered threshold must be greater than Weak threshold and at most 100%.")
    if not (1.0 <= drop <= 100.0):
        raise ValueError("Score drop alert threshold must be between 1% and 100%.")
    if not (0 <= ttl <= 3600):
        raise ValueError("Cache TTL must be between 0 and 3600 seconds.")

    rec = db.query(SystemSettings).filter(SystemSettings.id == 1).first()
    if not rec:
        rec = SystemSettings(
            id=1,
            maintenance_enabled=False,
            maintenance_message=None,
            updated_at=now_utc(),
        )
        db.add(rec)

    rec.analytics_weak_threshold = weak
    rec.analytics_mastered_threshold = mastered
    rec.analytics_drop_threshold = drop
    rec.analytics_cache_ttl_seconds = ttl
    rec.updated_at = now_utc()
    db.commit()
    invalidate_analytics_cache()
    return {
        "weak_threshold": weak,
        "mastered_threshold": mastered,
        "drop_threshold": drop,
        "cache_ttl_seconds": ttl,
    }


def _clamp_percent(value: Optional[float]) -> float:
    """Normalize a numeric percentage safely into the inclusive range [0.0, 100.0]."""
    if value is None:
        return 0.0
    return round(max(0.0, min(100.0, float(value))), 1)


def _normalize_subject_filter(subject: Optional[str]) -> Optional[str]:
    if not subject:
        return None
    cleaned = subject.strip()
    if not cleaned or cleaned.lower() == "all" or cleaned == "همه دروس":
        return None
    return cleaned


def _format_local_date_label(d: date, locale: str) -> str:
    if locale == "fa":
        return format_jalali(d)
    return d.strftime("%b %d, %Y")


def _mastery_status(
    accuracy_percent: float,
    *,
    weak_threshold: float = DEFAULT_WEAK_THRESHOLD,
    mastered_threshold: float = DEFAULT_MASTERED_THRESHOLD,
) -> str:
    if accuracy_percent >= mastered_threshold:
        return "mastered"
    if accuracy_percent >= weak_threshold:
        return "developing"
    return "needs_focus"


def _compute_student_timeline_and_topics(
    *,
    external_results: List[StudentExamResult],
    practice_attempts: List[StudentPracticeAttempt],
    historical_results: List[HistoricalExamResult],
    session_peer_avgs: Dict[uuid.UUID, Dict[Optional[str], float]],
    practice_peer_avgs: Dict[uuid.UUID, Dict[Optional[str], float]],
    subject_filter: Optional[str] = None,
    locale: str = "fa",
    weak_threshold: float = DEFAULT_WEAK_THRESHOLD,
    mastered_threshold: float = DEFAULT_MASTERED_THRESHOLD,
) -> Dict[str, Any]:
    """Pure in-memory computation from eager-loaded student records (zero N+1 queries)."""
    available_subjects: Set[str] = set()
    raw_points: List[Dict[str, Any]] = []
    topic_buckets: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _get_topic_bucket(topic_name: str, subject_name: str) -> Dict[str, Any]:
        key = (topic_name, subject_name)
        if key not in topic_buckets:
            topic_buckets[key] = {
                "topic_name": topic_name,
                "subject": subject_name,
                "attempt_keys": set(),
                "correct_count": 0,
                "total_count": 0,
                "score_samples": [],
                "uses_question_counts": False,
            }
        return topic_buckets[key]

    # 1. External Exam Series Results
    for res in external_results:
        sess = res.exam_session
        if not sess:
            continue
        exam_date = sess.date
        title = sess.title or (sess.exam.title if sess.exam else "Exam")
        sess_peers = session_peer_avgs.get(sess.id, {})

        matched_sub_scores: List[float] = []
        matched_subject_names: List[str] = []

        if res.subject_results:
            for sr in res.subject_results:
                sub_name = sr.subject.name if sr.subject else "General"
                available_subjects.add(sub_name)
                pct = _clamp_percent(sr.percentage)

                if subject_filter is None or sub_name == subject_filter:
                    matched_sub_scores.append(pct)
                    matched_subject_names.append(sub_name)

                    bucket = _get_topic_bucket(sub_name, sub_name)
                    bucket["attempt_keys"].add(f"ext-{res.id}")
                    bucket["score_samples"].append(pct)
                    q_total = (sr.correct_answers or 0) + (sr.incorrect_answers or 0)
                    if q_total > 0:
                        bucket["correct_count"] += sr.correct_answers or 0
                        bucket["total_count"] += q_total
                        bucket["uses_question_counts"] = True
        elif res.group_results:
            for gr in res.group_results:
                grp_title = gr.group_title or "General"
                included = [
                    s.strip()
                    for s in (gr.included_subject_names or "").split(",")
                    if s.strip()
                ]
                parent_subject = included[0] if len(included) == 1 else grp_title
                available_subjects.add(parent_subject)
                if len(included) > 1:
                    for inc in included:
                        available_subjects.add(inc)
                pct = _clamp_percent(gr.percentage)

                matches = (
                    subject_filter is None
                    or grp_title == subject_filter
                    or parent_subject == subject_filter
                    or subject_filter in included
                )
                if matches:
                    matched_sub_scores.append(pct)
                    matched_subject_names.append(parent_subject)

                    bucket = _get_topic_bucket(grp_title, parent_subject)
                    bucket["attempt_keys"].add(f"ext-{res.id}")
                    bucket["score_samples"].append(pct)

        if matched_sub_scores:
            avg_score = round(sum(matched_sub_scores) / len(matched_sub_scores), 1)
            subj_label = (
                subject_filter
                if subject_filter
                else (matched_subject_names[0] if len(set(matched_subject_names)) == 1 else "Multiple")
            )
            class_avg = sess_peers.get(subject_filter) if subject_filter else sess_peers.get(None)
            raw_points.append({
                "source": "external_exam",
                "id": str(res.id),
                "date": exam_date.isoformat(),
                "date_label": _format_local_date_label(exam_date, locale),
                "sort_dt": datetime.combine(exam_date, datetime.min.time()).isoformat(),
                "title": title,
                "subject": subj_label,
                "score_percent": avg_score,
                "class_avg_percent": round(class_avg, 1) if class_avg is not None else None,
            })

    # 2. Online Practice Exam Completed Attempts
    for attempt in practice_attempts:
        pexam = attempt.practice_exam
        if not pexam:
            continue
        dt_val = attempt.completed_at or attempt.started_at or attempt.created_at
        attempt_date = dt_val.date()
        questions = pexam.questions or []
        ans_by_q = {a.question_number: a for a in (attempt.answers or [])}
        peer_map = practice_peer_avgs.get(pexam.id, {})

        per_sub_counts: Dict[str, Tuple[int, int]] = defaultdict(lambda: (0, 0))
        q_matched_correct = 0
        q_matched_total = 0

        for q in questions:
            sub_name = q.subject.name if q.subject else "General"
            topic_name = (
                q.reporting_group.title
                if q.reporting_group and q.reporting_group.title
                else sub_name
            )
            available_subjects.add(sub_name)

            ans = ans_by_q.get(q.question_number)
            is_correct = bool(
                ans is not None
                and (
                    ans.is_correct is True
                    or (q.correct_choice is not None and ans.selected_choice == q.correct_choice)
                )
            )
            c_cur, t_cur = per_sub_counts[sub_name]
            per_sub_counts[sub_name] = (c_cur + (1 if is_correct else 0), t_cur + 1)

            topic_matches = (
                subject_filter is None
                or sub_name == subject_filter
                or topic_name == subject_filter
            )
            if topic_matches:
                q_matched_total += 1
                if is_correct:
                    q_matched_correct += 1
                bucket = _get_topic_bucket(topic_name, sub_name)
                bucket["attempt_keys"].add(f"prac-{attempt.id}")
                bucket["total_count"] += 1
                if is_correct:
                    bucket["correct_count"] += 1
                bucket["uses_question_counts"] = True

        if subject_filter is None:
            if attempt.overall_percentage is not None:
                score_pct = _clamp_percent(attempt.overall_percentage)
            elif q_matched_total > 0:
                score_pct = round((q_matched_correct / q_matched_total) * 100.0, 1)
            else:
                score_pct = 0.0

            sub_keys = list(per_sub_counts.keys())
            subj_label = sub_keys[0] if len(sub_keys) == 1 else "Multiple"
            class_avg = peer_map.get(None)
            raw_points.append({
                "source": "practice_exam",
                "id": str(attempt.id),
                "date": attempt_date.isoformat(),
                "date_label": _format_local_date_label(attempt_date, locale),
                "sort_dt": dt_val.isoformat(),
                "title": pexam.title,
                "subject": subj_label,
                "score_percent": score_pct,
                "class_avg_percent": round(class_avg, 1) if class_avg is not None else None,
            })
        elif q_matched_total > 0:
            score_pct = round((q_matched_correct / q_matched_total) * 100.0, 1)
            class_avg = peer_map.get(subject_filter)
            raw_points.append({
                "source": "practice_exam",
                "id": str(attempt.id),
                "date": attempt_date.isoformat(),
                "date_label": _format_local_date_label(attempt_date, locale),
                "sort_dt": dt_val.isoformat(),
                "title": pexam.title,
                "subject": subject_filter,
                "score_percent": score_pct,
                "class_avg_percent": round(class_avg, 1) if class_avg is not None else None,
            })

    # 3. Historical Exam Results
    for hr in historical_results:
        sub_results = hr.subject_results or []
        matched_scores: List[float] = []
        matched_names: List[str] = []

        for hs in sub_results:
            sub_name = hs.subject_name
            available_subjects.add(sub_name)
            pct = _clamp_percent(hs.percentage)
            if subject_filter is None or sub_name == subject_filter:
                matched_scores.append(pct)
                matched_names.append(sub_name)
                bucket = _get_topic_bucket(sub_name, sub_name)
                bucket["attempt_keys"].add(f"hist-{hr.id}")
                bucket["score_samples"].append(pct)

        if matched_scores:
            avg_score = round(sum(matched_scores) / len(matched_scores), 1)
            subj_label = (
                subject_filter
                if subject_filter
                else (matched_names[0] if len(set(matched_names)) == 1 else "Multiple")
            )
            raw_points.append({
                "source": "historical_exam",
                "id": str(hr.id),
                "date": hr.exam_date.isoformat(),
                "date_label": _format_local_date_label(hr.exam_date, locale),
                "sort_dt": datetime.combine(hr.exam_date, datetime.min.time()).isoformat(),
                "title": hr.exam_name,
                "subject": subj_label,
                "score_percent": avg_score,
                "class_avg_percent": None,
            })

    # Sort chronologically and compute 3-point moving average
    raw_points.sort(key=lambda pt: (pt["date"], pt["sort_dt"], pt["title"]))
    timeline: List[Dict[str, Any]] = []
    scores_seq: List[float] = []
    for idx, pt in enumerate(raw_points):
        scores_seq.append(pt["score_percent"])
        window = scores_seq[max(0, idx - 2) : idx + 1]
        rolling_avg = round(sum(window) / len(window), 1)
        timeline.append({
            "source": pt["source"],
            "id": pt["id"],
            "date": pt["date"],
            "date_label": pt["date_label"],
            "title": pt["title"],
            "subject": pt["subject"],
            "score_percent": pt["score_percent"],
            "class_avg_percent": pt["class_avg_percent"],
            "rolling_avg_percent": rolling_avg,
        })

    # Summary KPIs
    attempts_count = len(scores_seq)
    if attempts_count == 0:
        kpis: Dict[str, Any] = {
            "attempts_count": 0,
            "current_avg_percent": None,
            "latest_percent": None,
            "best_percent": None,
            "delta_percent": None,
            "trend_status": "insufficient_data",
        }
    elif attempts_count == 1:
        kpis = {
            "attempts_count": 1,
            "current_avg_percent": round(scores_seq[0], 1),
            "latest_percent": round(scores_seq[0], 1),
            "best_percent": round(scores_seq[0], 1),
            "delta_percent": None,
            "trend_status": "insufficient_data",
        }
    else:
        delta = round(scores_seq[-1] - scores_seq[-2], 1)
        if delta >= 2.0:
            trend = "improving"
        elif delta <= -2.0:
            trend = "declining"
        else:
            trend = "steady"
        kpis = {
            "attempts_count": attempts_count,
            "current_avg_percent": round(sum(scores_seq) / attempts_count, 1),
            "latest_percent": round(scores_seq[-1], 1),
            "best_percent": round(max(scores_seq), 1),
            "delta_percent": delta,
            "trend_status": trend,
        }

    # Topic mastery breakdown sorted weakest-first (`needs_focus` at top)
    topics_list: List[Dict[str, Any]] = []
    for bucket in topic_buckets.values():
        if bucket["uses_question_counts"] and bucket["total_count"] > 0:
            if (
                not bucket["score_samples"]
                or (len(bucket["score_samples"]) <= len(bucket["attempt_keys"]) and bucket["correct_count"] > 0)
            ):
                acc = round((bucket["correct_count"] / bucket["total_count"]) * 100.0, 1)
            elif bucket["score_samples"]:
                acc = round(sum(bucket["score_samples"]) / len(bucket["score_samples"]), 1)
            else:
                acc = round((bucket["correct_count"] / bucket["total_count"]) * 100.0, 1)
        elif bucket["total_count"] > 0:
            acc = round((bucket["correct_count"] / bucket["total_count"]) * 100.0, 1)
        elif bucket["score_samples"]:
            acc = round(sum(bucket["score_samples"]) / len(bucket["score_samples"]), 1)
        else:
            acc = 0.0

        topics_list.append({
            "topic_name": bucket["topic_name"],
            "subject": bucket["subject"],
            "accuracy_percent": acc,
            "attempts_count": len(bucket["attempt_keys"]),
            "correct_count": bucket["correct_count"],
            "total_count": bucket["total_count"],
            "status": _mastery_status(
                acc,
                weak_threshold=weak_threshold,
                mastered_threshold=mastered_threshold,
            ),
        })

    topics_list.sort(
        key=lambda t: (t["accuracy_percent"], -t["attempts_count"], t["topic_name"])
    )

    strongest_topic = max(topics_list, key=lambda t: t["accuracy_percent"]) if topics_list else None
    weakest_topic = topics_list[0] if topics_list else None

    return {
        "has_data": attempts_count > 0,
        "selected_subject": subject_filter or "all",
        "available_subjects": sorted(available_subjects),
        "timeline": timeline,
        "kpis": kpis,
        "topics": topics_list,
        "strongest_topic": strongest_topic,
        "weakest_topic": weakest_topic,
        "thresholds": {
            "weak_threshold": weak_threshold,
            "mastered_threshold": mastered_threshold,
        },
    }


def _compute_batch_peer_averages(
    db: Session,
    *,
    session_ids: Set[uuid.UUID],
    practice_exam_ids: Set[uuid.UUID],
    subject_filter: Optional[str] = None,
) -> Tuple[Dict[uuid.UUID, Dict[Optional[str], float]], Dict[uuid.UUID, Dict[Optional[str], float]]]:
    """
    Compute peer class averages using lightweight SQL GROUP BY queries
    rather than loading all peer ORM objects and answers into memory.
    """
    session_avgs: Dict[uuid.UUID, Dict[Optional[str], float]] = defaultdict(dict)
    if session_ids:
        if subject_filter is None:
            # Overall average per student per session -> averaged across students
            sub_rows = (
                db.query(
                    StudentExamResult.exam_session_id,
                    StudentExamResult.id,
                    func.avg(StudentExamSubjectResult.percentage),
                )
                .join(
                    StudentExamSubjectResult,
                    StudentExamSubjectResult.student_exam_result_id == StudentExamResult.id,
                )
                .filter(StudentExamResult.exam_session_id.in_(session_ids))
                .group_by(StudentExamResult.exam_session_id, StudentExamResult.id)
                .all()
            )
            per_sess: Dict[uuid.UUID, List[float]] = defaultdict(list)
            seen_results: Set[uuid.UUID] = set()
            for sid, rid, avg_pct in sub_rows:
                seen_results.add(rid)
                per_sess[sid].append(_clamp_percent(avg_pct))

            # Fallback to group_results only for results that had no subject_results
            grp_rows = (
                db.query(
                    StudentExamResult.exam_session_id,
                    StudentExamResult.id,
                    func.avg(StudentExamGroupResult.percentage),
                )
                .join(
                    StudentExamGroupResult,
                    StudentExamGroupResult.student_exam_result_id == StudentExamResult.id,
                )
                .filter(StudentExamResult.exam_session_id.in_(session_ids))
                .group_by(StudentExamResult.exam_session_id, StudentExamResult.id)
                .all()
            )
            for sid, rid, avg_pct in grp_rows:
                if rid not in seen_results:
                    per_sess[sid].append(_clamp_percent(avg_pct))

            for sid, vals in per_sess.items():
                if vals:
                    session_avgs[sid][None] = round(sum(vals) / len(vals), 1)
        else:
            sub_rows = (
                db.query(
                    StudentExamResult.exam_session_id,
                    func.avg(StudentExamSubjectResult.percentage),
                )
                .join(
                    StudentExamSubjectResult,
                    StudentExamSubjectResult.student_exam_result_id == StudentExamResult.id,
                )
                .join(Subject, Subject.id == StudentExamSubjectResult.subject_id)
                .filter(
                    StudentExamResult.exam_session_id.in_(session_ids),
                    Subject.name == subject_filter,
                )
                .group_by(StudentExamResult.exam_session_id)
                .all()
            )
            for sid, avg_pct in sub_rows:
                if avg_pct is not None:
                    session_avgs[sid][subject_filter] = round(_clamp_percent(avg_pct), 1)

    practice_avgs: Dict[uuid.UUID, Dict[Optional[str], float]] = defaultdict(dict)
    if practice_exam_ids:
        if subject_filter is None:
            rows = (
                db.query(
                    StudentPracticeAttempt.practice_exam_id,
                    func.avg(StudentPracticeAttempt.overall_percentage),
                )
                .filter(
                    StudentPracticeAttempt.practice_exam_id.in_(practice_exam_ids),
                    StudentPracticeAttempt.status == "COMPLETED",
                )
                .group_by(StudentPracticeAttempt.practice_exam_id)
                .all()
            )
            for pid, avg_pct in rows:
                if avg_pct is not None:
                    practice_avgs[pid][None] = round(_clamp_percent(avg_pct), 1)
        else:
            rows = (
                db.query(
                    PracticeExamQuestion.practice_exam_id,
                    func.count(PracticeExamQuestion.id),
                    func.sum(
                        case(
                            (
                                and_(
                                    StudentPracticeAnswer.is_correct.is_(True),
                                ),
                                1,
                            ),
                            (
                                and_(
                                    StudentPracticeAnswer.is_correct.is_(None),
                                    PracticeExamQuestion.correct_choice.isnot(None),
                                    StudentPracticeAnswer.selected_choice == PracticeExamQuestion.correct_choice,
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                )
                .join(
                    StudentPracticeAttempt,
                    and_(
                        StudentPracticeAttempt.practice_exam_id == PracticeExamQuestion.practice_exam_id,
                        StudentPracticeAttempt.status == "COMPLETED",
                    ),
                )
                .outerjoin(
                    StudentPracticeAnswer,
                    and_(
                        StudentPracticeAnswer.attempt_id == StudentPracticeAttempt.id,
                        StudentPracticeAnswer.question_number == PracticeExamQuestion.question_number,
                    ),
                )
                .join(Subject, Subject.id == PracticeExamQuestion.subject_id)
                .filter(
                    PracticeExamQuestion.practice_exam_id.in_(practice_exam_ids),
                    Subject.name == subject_filter,
                )
                .group_by(PracticeExamQuestion.practice_exam_id)
                .all()
            )
            for pid, total_q, correct_q in rows:
                if total_q and total_q > 0:
                    practice_avgs[pid][subject_filter] = round(((correct_q or 0) / total_q) * 100.0, 1)

    return session_avgs, practice_avgs


def _load_student_assessments(
    db: Session,
    student_id: uuid.UUID,
) -> Tuple[List[StudentExamResult], List[StudentPracticeAttempt], List[HistoricalExamResult]]:
    external_results = (
        db.query(StudentExamResult)
        .options(
            joinedload(StudentExamResult.exam_session).joinedload(ExamSession.exam),
            selectinload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult.subject),
            selectinload(StudentExamResult.group_results),
        )
        .filter(StudentExamResult.student_id == student_id)
        .all()
    )
    practice_attempts = (
        db.query(StudentPracticeAttempt)
        .options(
            joinedload(StudentPracticeAttempt.practice_exam)
            .selectinload(PracticeExam.questions)
            .joinedload(PracticeExamQuestion.subject),
            joinedload(StudentPracticeAttempt.practice_exam)
            .selectinload(PracticeExam.questions)
            .joinedload(PracticeExamQuestion.reporting_group),
            selectinload(StudentPracticeAttempt.answers),
        )
        .filter(
            StudentPracticeAttempt.student_id == student_id,
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .all()
    )
    historical_results = (
        db.query(HistoricalExamResult)
        .options(selectinload(HistoricalExamResult.subject_results))
        .filter(HistoricalExamResult.student_id == student_id)
        .all()
    )
    return external_results, practice_attempts, historical_results


def get_student_progress_timeline(
    db: Session,
    student_id: uuid.UUID,
    subject: Optional[str] = None,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Return ordered chronological progress series and summary KPIs for a student."""
    analytics = get_student_progress_analytics(
        db,
        student_id=student_id,
        subject=subject,
        locale=locale,
    )
    return {
        "timeline": analytics["timeline"],
        "kpis": analytics["kpis"],
        "available_subjects": analytics["available_subjects"],
        "selected_subject": analytics["selected_subject"],
    }


def get_student_topic_breakdown(
    db: Session,
    student_id: uuid.UUID,
    subject: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return topic/chapter/section mastery breakdown sorted weakest-first."""
    analytics = get_student_progress_analytics(
        db,
        student_id=student_id,
        subject=subject,
    )
    return analytics["topics"]


def get_student_progress_analytics(
    db: Session,
    student_id: uuid.UUID,
    subject: Optional[str] = None,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Compute complete progress timeline, KPIs, and topic mastery breakdown for one student."""
    thresholds = get_analytics_thresholds(db)
    subject_filter = _normalize_subject_filter(subject)
    ext_results, prac_attempts, hist_results = _load_student_assessments(db, student_id)
    session_ids = {r.exam_session_id for r in ext_results if r.exam_session_id}
    practice_ids = {a.practice_exam_id for a in prac_attempts if a.practice_exam_id}
    sess_avgs, prac_avgs = _compute_batch_peer_averages(
        db,
        session_ids=session_ids,
        practice_exam_ids=practice_ids,
        subject_filter=subject_filter,
    )
    return _compute_student_timeline_and_topics(
        external_results=ext_results,
        practice_attempts=prac_attempts,
        historical_results=hist_results,
        session_peer_avgs=sess_avgs,
        practice_peer_avgs=prac_avgs,
        subject_filter=subject_filter,
        locale=locale,
        weak_threshold=thresholds["weak_threshold"],
        mastered_threshold=thresholds["mastered_threshold"],
    )


def get_tutor_cohort_analytics(
    db: Session,
    subject: Optional[str] = None,
    locale: str = "fa",
    *,
    force_refresh: bool = False,
    accessible_student_ids: Optional[Set[uuid.UUID]] = None,
) -> Dict[str, Any]:
    """
    Compute cohort-wide trends, at-risk/declining students, and weakest topics across students.
    Uses SQL GROUP BY & flat tuple projections (zero massive ORM hydration) + configurable TTL cache.
    """
    subject_filter = _normalize_subject_filter(subject)
    thresholds = get_analytics_thresholds(db)
    weak_t = thresholds["weak_threshold"]
    mastered_t = thresholds["mastered_threshold"]
    drop_t = thresholds["drop_threshold"]
    ttl_seconds = thresholds["cache_ttl_seconds"]

    bind_key = id(db.get_bind()) if db.get_bind() is not None else 0
    scope_cache_key = (
        "all"
        if accessible_student_ids is None
        else tuple(sorted(str(sid) for sid in accessible_student_ids))
    )
    cache_key = (
        bind_key,
        scope_cache_key,
        subject_filter or "all",
        locale,
        weak_t,
        mastered_t,
        drop_t,
    )
    if not force_refresh and ttl_seconds > 0:
        now_mono = time.monotonic()
        with _COHORT_CACHE_LOCK:
            cached = _COHORT_CACHE.get(cache_key)
            if cached and (now_mono - cached[0]) < ttl_seconds:
                return dict(cached[1])

    student_query = db.query(User.id, User.full_name, User.username, User.grade).filter(
        User.role == UserRole.STUDENT, User.is_active.is_(True)
    )
    if accessible_student_ids is not None:
        if not accessible_student_ids:
            student_rows = []
        else:
            student_rows = (
                student_query.filter(User.id.in_(list(accessible_student_ids)))
                .order_by(User.full_name.asc())
                .all()
            )
    else:
        student_rows = student_query.order_by(User.full_name.asc()).all()
    if not student_rows:
        empty_payload = {
            "selected_subject": subject_filter or "all",
            "available_subjects": [],
            "thresholds": thresholds,
            "summary": {
                "students_evaluated": 0,
                "total_students": 0,
                "at_risk_count": 0,
                "cohort_avg_percent": None,
                "weak_topics_count": 0,
            },
            "at_risk_students": [],
            "weakest_topics": [],
            "students_overview": [],
            "cached": False,
        }
        return empty_payload

    student_ids = [r[0] for r in student_rows]
    available_subjects: Set[str] = set()
    # student_id -> list of (date, sort_dt, title, score_pct)
    student_scores: Dict[uuid.UUID, List[Tuple[date, str, str, float]]] = defaultdict(list)

    # topic_key (topic_name, subject_name) -> agg dict
    cohort_topic_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _add_topic_sample(
        topic_name: str,
        subject_name: str,
        st_id: uuid.UUID,
        *,
        pct: Optional[float] = None,
        correct_add: int = 0,
        total_add: int = 0,
    ) -> None:
        key = (topic_name, subject_name)
        if key not in cohort_topic_agg:
            cohort_topic_agg[key] = {
                "topic_name": topic_name,
                "subject": subject_name,
                "student_ids": set(),
                "score_samples": [],
                "correct_count": 0,
                "total_count": 0,
                "attempts_count": 0,
            }
        agg = cohort_topic_agg[key]
        agg["student_ids"].add(str(st_id))
        agg["attempts_count"] += 1
        if pct is not None:
            agg["score_samples"].append(pct)
        if total_add > 0:
            agg["correct_count"] += correct_add
            agg["total_count"] += total_add

    # 1. External Exam Subject Results (flat tuple query)
    ext_sub_rows = (
        db.query(
            StudentExamResult.id,
            StudentExamResult.student_id,
            ExamSession.date,
            ExamSession.title,
            Exam.title,
            Subject.name,
            StudentExamSubjectResult.correct_answers,
            StudentExamSubjectResult.incorrect_answers,
            StudentExamSubjectResult.percentage,
        )
        .join(ExamSession, ExamSession.id == StudentExamResult.exam_session_id)
        .join(Exam, Exam.id == ExamSession.exam_id)
        .join(
            StudentExamSubjectResult,
            StudentExamSubjectResult.student_exam_result_id == StudentExamResult.id,
        )
        .join(Subject, Subject.id == StudentExamSubjectResult.subject_id)
        .filter(StudentExamResult.student_id.in_(student_ids))
        .all()
    )
    ext_result_scores: Dict[uuid.UUID, Tuple[uuid.UUID, date, str, List[float]]] = {}
    ext_ids_with_subject_rows: Set[uuid.UUID] = set()
    for rid, st_id, sess_date, sess_title, exam_title, sub_name, c_ans, i_ans, pct_val in ext_sub_rows:
        ext_ids_with_subject_rows.add(rid)
        available_subjects.add(sub_name)
        pct = _clamp_percent(pct_val)
        if subject_filter is None or sub_name == subject_filter:
            title = sess_title or exam_title or "Exam"
            if rid not in ext_result_scores:
                ext_result_scores[rid] = (st_id, sess_date, title, [])
            ext_result_scores[rid][3].append(pct)
            q_tot = (c_ans or 0) + (i_ans or 0)
            _add_topic_sample(
                sub_name,
                sub_name,
                st_id,
                pct=pct,
                correct_add=(c_ans or 0) if q_tot > 0 else 0,
                total_add=q_tot,
            )

    # External Exam Group Results (only for results without subject_results)
    ext_grp_rows = (
        db.query(
            StudentExamResult.id,
            StudentExamResult.student_id,
            ExamSession.date,
            ExamSession.title,
            Exam.title,
            StudentExamGroupResult.group_title,
            StudentExamGroupResult.included_subject_names,
            StudentExamGroupResult.percentage,
        )
        .join(ExamSession, ExamSession.id == StudentExamResult.exam_session_id)
        .join(Exam, Exam.id == ExamSession.exam_id)
        .join(
            StudentExamGroupResult,
            StudentExamGroupResult.student_exam_result_id == StudentExamResult.id,
        )
        .filter(StudentExamResult.student_id.in_(student_ids))
        .all()
    )
    for rid, st_id, sess_date, sess_title, exam_title, grp_title, inc_names, pct_val in ext_grp_rows:
        if rid in ext_ids_with_subject_rows:
            continue
        included = [s.strip() for s in (inc_names or "").split(",") if s.strip()]
        parent_subject = included[0] if len(included) == 1 else (grp_title or "General")
        available_subjects.add(parent_subject)
        for inc in included:
            available_subjects.add(inc)
        pct = _clamp_percent(pct_val)
        matches = (
            subject_filter is None
            or grp_title == subject_filter
            or parent_subject == subject_filter
            or subject_filter in included
        )
        if matches:
            title = sess_title or exam_title or "Exam"
            if rid not in ext_result_scores:
                ext_result_scores[rid] = (st_id, sess_date, title, [])
            ext_result_scores[rid][3].append(pct)
            _add_topic_sample(grp_title or parent_subject, parent_subject, st_id, pct=pct)

    for st_id, sdate, title, pcts in ext_result_scores.values():
        if pcts:
            student_scores[st_id].append(
                (sdate, datetime.combine(sdate, datetime.min.time()).isoformat(), title, round(sum(pcts) / len(pcts), 1))
            )

    # 2. Practice Exams (SQL-aggregated! Zero ORM loading of individual answers/questions!)
    if subject_filter is None:
        prac_rows = (
            db.query(
                StudentPracticeAttempt.student_id,
                PracticeExam.title,
                StudentPracticeAttempt.overall_percentage,
                StudentPracticeAttempt.completed_at,
                StudentPracticeAttempt.started_at,
                StudentPracticeAttempt.created_at,
            )
            .join(PracticeExam, PracticeExam.id == StudentPracticeAttempt.practice_exam_id)
            .filter(
                StudentPracticeAttempt.student_id.in_(student_ids),
                StudentPracticeAttempt.status == "COMPLETED",
            )
            .all()
        )
        for st_id, ptitle, ov_pct, comp_at, start_at, cre_at in prac_rows:
            dt_val = comp_at or start_at or cre_at
            student_scores[st_id].append(
                (dt_val.date(), dt_val.isoformat(), ptitle, _clamp_percent(ov_pct))
            )
    else:
        prac_sub_rows = (
            db.query(
                StudentPracticeAttempt.student_id,
                StudentPracticeAttempt.id,
                PracticeExam.title,
                StudentPracticeAttempt.completed_at,
                StudentPracticeAttempt.started_at,
                StudentPracticeAttempt.created_at,
                func.count(PracticeExamQuestion.id),
                func.sum(
                    case(
                        (StudentPracticeAnswer.is_correct.is_(True), 1),
                        (
                            and_(
                                StudentPracticeAnswer.is_correct.is_(None),
                                PracticeExamQuestion.correct_choice.isnot(None),
                                StudentPracticeAnswer.selected_choice == PracticeExamQuestion.correct_choice,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
            )
            .join(PracticeExam, PracticeExam.id == StudentPracticeAttempt.practice_exam_id)
            .join(PracticeExamQuestion, PracticeExamQuestion.practice_exam_id == PracticeExam.id)
            .join(Subject, Subject.id == PracticeExamQuestion.subject_id)
            .outerjoin(
                PracticeExamReportingGroup,
                PracticeExamReportingGroup.id == PracticeExamQuestion.reporting_group_id,
            )
            .outerjoin(
                StudentPracticeAnswer,
                and_(
                    StudentPracticeAnswer.attempt_id == StudentPracticeAttempt.id,
                    StudentPracticeAnswer.question_number == PracticeExamQuestion.question_number,
                ),
            )
            .filter(
                StudentPracticeAttempt.student_id.in_(student_ids),
                StudentPracticeAttempt.status == "COMPLETED",
                (Subject.name == subject_filter) | (PracticeExamReportingGroup.title == subject_filter),
            )
            .group_by(
                StudentPracticeAttempt.student_id,
                StudentPracticeAttempt.id,
                PracticeExam.title,
                StudentPracticeAttempt.completed_at,
                StudentPracticeAttempt.started_at,
                StudentPracticeAttempt.created_at,
            )
            .all()
        )
        for st_id, _aid, ptitle, comp_at, start_at, cre_at, tot_q, corr_q in prac_sub_rows:
            if tot_q and tot_q > 0:
                dt_val = comp_at or start_at or cre_at
                pct = round(((corr_q or 0) / tot_q) * 100.0, 1)
                student_scores[st_id].append((dt_val.date(), dt_val.isoformat(), ptitle, pct))

    # Practice Topic Aggregation in ONE SQL GROUP BY query across all completed attempts
    prac_topic_query = (
        db.query(
            Subject.name,
            PracticeExamReportingGroup.title,
            func.count(PracticeExamQuestion.id),
            func.sum(
                case(
                    (StudentPracticeAnswer.is_correct.is_(True), 1),
                    (
                        and_(
                            StudentPracticeAnswer.is_correct.is_(None),
                            PracticeExamQuestion.correct_choice.isnot(None),
                            StudentPracticeAnswer.selected_choice == PracticeExamQuestion.correct_choice,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
            func.count(func.distinct(StudentPracticeAttempt.student_id)),
            func.count(func.distinct(StudentPracticeAttempt.id)),
        )
        .join(PracticeExamQuestion, PracticeExamQuestion.practice_exam_id == StudentPracticeAttempt.practice_exam_id)
        .join(Subject, Subject.id == PracticeExamQuestion.subject_id)
        .outerjoin(
            PracticeExamReportingGroup,
            PracticeExamReportingGroup.id == PracticeExamQuestion.reporting_group_id,
        )
        .outerjoin(
            StudentPracticeAnswer,
            and_(
                StudentPracticeAnswer.attempt_id == StudentPracticeAttempt.id,
                StudentPracticeAnswer.question_number == PracticeExamQuestion.question_number,
            ),
        )
        .filter(
            StudentPracticeAttempt.student_id.in_(student_ids),
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .group_by(Subject.name, PracticeExamReportingGroup.title)
    )
    for sub_name, grp_title, tot_q, corr_q, dist_students, dist_attempts in prac_topic_query.all():
        available_subjects.add(sub_name)
        topic_name = grp_title if grp_title else sub_name
        if subject_filter is not None and sub_name != subject_filter and topic_name != subject_filter:
            continue
        key = (topic_name, sub_name)
        if key not in cohort_topic_agg:
            cohort_topic_agg[key] = {
                "topic_name": topic_name,
                "subject": sub_name,
                "student_ids": set(),
                "score_samples": [],
                "correct_count": 0,
                "total_count": 0,
                "attempts_count": 0,
                "distinct_students_override": 0,
            }
        agg = cohort_topic_agg[key]
        agg["correct_count"] += int(corr_q or 0)
        agg["total_count"] += int(tot_q or 0)
        agg["attempts_count"] += int(dist_attempts or 0)
        agg["distinct_students_override"] = max(agg.get("distinct_students_override", 0), int(dist_students or 0))

    # 3. Historical Exams (flat tuple query)
    hist_rows = (
        db.query(
            HistoricalExamResult.id,
            HistoricalExamResult.student_id,
            HistoricalExamResult.exam_name,
            HistoricalExamResult.exam_date,
            HistoricalExamSubjectResult.subject_name,
            HistoricalExamSubjectResult.percentage,
        )
        .join(
            HistoricalExamSubjectResult,
            HistoricalExamSubjectResult.historical_exam_result_id == HistoricalExamResult.id,
        )
        .filter(HistoricalExamResult.student_id.in_(student_ids))
        .all()
    )
    hist_scores: Dict[uuid.UUID, Tuple[uuid.UUID, date, str, List[float]]] = {}
    for hid, st_id, hname, hdate, sub_name, pct_val in hist_rows:
        available_subjects.add(sub_name)
        pct = _clamp_percent(pct_val)
        if subject_filter is None or sub_name == subject_filter:
            if hid not in hist_scores:
                hist_scores[hid] = (st_id, hdate, hname, [])
            hist_scores[hid][3].append(pct)
            _add_topic_sample(sub_name, sub_name, st_id, pct=pct)

    for st_id, hdate, hname, pcts in hist_scores.values():
        if pcts:
            student_scores[st_id].append(
                (hdate, datetime.combine(hdate, datetime.min.time()).isoformat(), hname, round(sum(pcts) / len(pcts), 1))
            )

    # Assemble per-student overview & at-risk list
    at_risk_students: List[Dict[str, Any]] = []
    students_overview: List[Dict[str, Any]] = []
    cohort_avg_inputs: List[float] = []

    for st_id, full_name, username, grade in student_rows:
        pts = student_scores.get(st_id, [])
        pts.sort(key=lambda x: (x[0], x[1], x[2]))
        scores = [x[3] for x in pts]

        if scores:
            cur_avg = round(sum(scores) / len(scores), 1)
            cohort_avg_inputs.append(cur_avg)
            latest = scores[-1]
            prior_avg = round(sum(scores[:-1]) / len(scores[:-1]), 1) if len(scores) >= 2 else None
            delta = round(latest - scores[-2], 1) if len(scores) >= 2 else None
            drop_from_prior = round(prior_avg - latest, 1) if prior_avg is not None else 0.0

            reasons: List[str] = []
            if prior_avg is not None and drop_from_prior >= drop_t:
                reasons.append("score_drop_10pct")
            if latest < weak_t:
                reasons.append("below_60_threshold")

            if delta is None:
                trend_st = "insufficient_data"
            elif delta >= 2.0:
                trend_st = "improving"
            elif delta <= -2.0:
                trend_st = "declining"
            else:
                trend_st = "steady"

            row = {
                "student_id": str(st_id),
                "full_name": full_name,
                "username": username,
                "grade": grade,
                "attempts_count": len(scores),
                "current_avg_percent": cur_avg,
                "latest_percent": latest,
                "prior_avg_percent": prior_avg,
                "delta_percent": delta,
                "trend_status": trend_st,
                "is_at_risk": len(reasons) > 0,
                "risk_reasons": reasons,
            }
            students_overview.append(row)
            if reasons:
                at_risk_students.append(row)
        else:
            students_overview.append({
                "student_id": str(st_id),
                "full_name": full_name,
                "username": username,
                "grade": grade,
                "attempts_count": 0,
                "current_avg_percent": None,
                "latest_percent": None,
                "prior_avg_percent": None,
                "delta_percent": None,
                "trend_status": "insufficient_data",
                "is_at_risk": False,
                "risk_reasons": [],
            })

    weakest_topics: List[Dict[str, Any]] = []
    for agg in cohort_topic_agg.values():
        if agg["total_count"] > 0 and (not agg["score_samples"] or agg["correct_count"] > 0):
            acc = round((agg["correct_count"] / agg["total_count"]) * 100.0, 1)
        elif agg["score_samples"]:
            acc = round(sum(agg["score_samples"]) / len(agg["score_samples"]), 1)
        else:
            acc = 0.0

        students_cnt = max(len(agg["student_ids"]), agg.get("distinct_students_override", 0))
        weakest_topics.append({
            "topic_name": agg["topic_name"],
            "subject": agg["subject"],
            "accuracy_percent": acc,
            "students_count": students_cnt,
            "attempts_count": agg["attempts_count"],
            "correct_count": agg["correct_count"],
            "total_count": agg["total_count"],
            "status": _mastery_status(
                acc,
                weak_threshold=weak_t,
                mastered_threshold=mastered_t,
            ),
        })

    weakest_topics.sort(key=lambda t: (t["accuracy_percent"], -t["students_count"], t["topic_name"]))
    at_risk_students.sort(
        key=lambda r: (
            r["latest_percent"] if r["latest_percent"] is not None else 999.0,
            r["delta_percent"] if r["delta_percent"] is not None else 999.0,
        )
    )
    students_overview.sort(
        key=lambda r: (
            0 if r["is_at_risk"] else 1,
            -(r["attempts_count"] or 0),
            r["full_name"],
        )
    )

    cohort_avg = round(sum(cohort_avg_inputs) / len(cohort_avg_inputs), 1) if cohort_avg_inputs else None
    payload = {
        "selected_subject": subject_filter or "all",
        "available_subjects": sorted(available_subjects),
        "thresholds": thresholds,
        "summary": {
            "students_evaluated": len(cohort_avg_inputs),
            "total_students": len(student_rows),
            "at_risk_count": len(at_risk_students),
            "cohort_avg_percent": cohort_avg,
            "weak_topics_count": sum(1 for t in weakest_topics if t["status"] == "needs_focus"),
        },
        "at_risk_students": at_risk_students,
        "weakest_topics": weakest_topics,
        "students_overview": students_overview,
        "cached": False,
    }

    if ttl_seconds > 0:
        cached_copy = dict(payload)
        cached_copy["cached"] = True
        with _COHORT_CACHE_LOCK:
            _COHORT_CACHE[cache_key] = (time.monotonic(), cached_copy)

    return payload
