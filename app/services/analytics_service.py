import uuid
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.i18n import format_jalali
from app.models.exam import (
    ExamSession,
    HistoricalExamResult,
    StudentExamResult,
)
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.user import User, UserRole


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


def _mastery_status(accuracy_percent: float) -> str:
    if accuracy_percent >= 80.0:
        return "mastered"
    if accuracy_percent >= 60.0:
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

        all_sub_scores: List[float] = []
        matched_sub_scores: List[float] = []
        matched_subject_names: List[str] = []

        if res.subject_results:
            for sr in res.subject_results:
                sub_name = sr.subject.name if sr.subject else "General"
                available_subjects.add(sub_name)
                pct = _clamp_percent(sr.percentage)
                all_sub_scores.append(pct)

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
                all_sub_scores.append(pct)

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
        all_scores: List[float] = []
        matched_scores: List[float] = []
        matched_names: List[str] = []

        for hs in sub_results:
            sub_name = hs.subject_name
            available_subjects.add(sub_name)
            pct = _clamp_percent(hs.percentage)
            all_scores.append(pct)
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
            # Prefer exact question accuracy when available without conflicting non-count samples
            if not bucket["score_samples"] or len(bucket["score_samples"]) <= len(bucket["attempt_keys"]) and bucket["correct_count"] > 0:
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
            "status": _mastery_status(acc),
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
    }


def _compute_batch_peer_averages(
    db: Session,
    *,
    session_ids: Set[uuid.UUID],
    practice_exam_ids: Set[uuid.UUID],
) -> Tuple[Dict[uuid.UUID, Dict[Optional[str], float]], Dict[uuid.UUID, Dict[Optional[str], float]]]:
    """Batch-fetch peer class averages per exam session and practice exam to avoid N+1 queries."""
    session_avgs: Dict[uuid.UUID, Dict[Optional[str], float]] = {}
    if session_ids:
        all_ext = (
            db.query(StudentExamResult)
            .options(
                selectinload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult_subject_attr()),
                selectinload(StudentExamResult.group_results),
            )
            .filter(StudentExamResult.exam_session_id.in_(session_ids))
            .all()
        )
        per_sess_scores: Dict[uuid.UUID, Dict[Optional[str], List[float]]] = defaultdict(lambda: defaultdict(list))
        for res in all_ext:
            overall_parts: List[float] = []
            if res.subject_results:
                for sr in res.subject_results:
                    pct = _clamp_percent(sr.percentage)
                    overall_parts.append(pct)
                    if sr.subject:
                        per_sess_scores[res.exam_session_id][sr.subject.name].append(pct)
            elif res.group_results:
                for gr in res.group_results:
                    pct = _clamp_percent(gr.percentage)
                    overall_parts.append(pct)
                    per_sess_scores[res.exam_session_id][gr.group_title].append(pct)
                    for inc in (gr.included_subject_names or "").split(","):
                        if inc.strip():
                            per_sess_scores[res.exam_session_id][inc.strip()].append(pct)
            if overall_parts:
                per_sess_scores[res.exam_session_id][None].append(sum(overall_parts) / len(overall_parts))

        for sid, sub_dict in per_sess_scores.items():
            session_avgs[sid] = {
                k: round(sum(vals) / len(vals), 1)
                for k, vals in sub_dict.items()
                if vals
            }

    practice_avgs: Dict[uuid.UUID, Dict[Optional[str], float]] = {}
    if practice_exam_ids:
        all_prac = (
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
                StudentPracticeAttempt.practice_exam_id.in_(practice_exam_ids),
                StudentPracticeAttempt.status == "COMPLETED",
            )
            .all()
        )
        per_pe_scores: Dict[uuid.UUID, Dict[Optional[str], List[float]]] = defaultdict(lambda: defaultdict(list))
        for att in all_prac:
            pexam = att.practice_exam
            if not pexam:
                continue
            per_pe_scores[pexam.id][None].append(_clamp_percent(att.overall_percentage))
            ans_lookup = {a.question_number: a for a in (att.answers or [])}
            sub_tally: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
            for q in pexam.questions or []:
                sub_name = q.subject.name if q.subject else None
                if not sub_name:
                    continue
                ans = ans_lookup.get(q.question_number)
                ok = bool(
                    ans is not None
                    and (
                        ans.is_correct is True
                        or (q.correct_choice is not None and ans.selected_choice == q.correct_choice)
                    )
                )
                sub_tally[sub_name][1] += 1
                if ok:
                    sub_tally[sub_name][0] += 1
            for sname, (c_cnt, t_cnt) in sub_tally.items():
                if t_cnt > 0:
                    per_pe_scores[pexam.id][sname].append((c_cnt / t_cnt) * 100.0)

        for pid, sub_dict in per_pe_scores.items():
            practice_avgs[pid] = {
                k: round(sum(vals) / len(vals), 1)
                for k, vals in sub_dict.items()
                if vals
            }

    return session_avgs, practice_avgs


def StudentExamSubjectResult_subject_attr():
    from app.models.exam import StudentExamSubjectResult
    return StudentExamSubjectResult.subject


def _load_student_assessments(
    db: Session,
    student_id: uuid.UUID,
) -> Tuple[List[StudentExamResult], List[StudentPracticeAttempt], List[HistoricalExamResult]]:
    external_results = (
        db.query(StudentExamResult)
        .options(
            joinedload(StudentExamResult.exam_session).joinedload(ExamSession.exam),
            selectinload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult_subject_attr()),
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
    subject_filter = _normalize_subject_filter(subject)
    ext_results, prac_attempts, hist_results = _load_student_assessments(db, student_id)
    session_ids = {r.exam_session_id for r in ext_results if r.exam_session_id}
    practice_ids = {a.practice_exam_id for a in prac_attempts if a.practice_exam_id}
    sess_avgs, prac_avgs = _compute_batch_peer_averages(
        db,
        session_ids=session_ids,
        practice_exam_ids=practice_ids,
    )
    return _compute_student_timeline_and_topics(
        external_results=ext_results,
        practice_attempts=prac_attempts,
        historical_results=hist_results,
        session_peer_avgs=sess_avgs,
        practice_peer_avgs=prac_avgs,
        subject_filter=subject_filter,
        locale=locale,
    )


def get_tutor_cohort_analytics(
    db: Session,
    subject: Optional[str] = None,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Compute cohort-wide trends, at-risk/declining students, and weakest topics across students."""
    subject_filter = _normalize_subject_filter(subject)
    students = (
        db.query(User)
        .filter(User.role == UserRole.STUDENT, User.is_active.is_(True))
        .order_by(User.full_name.asc())
        .all()
    )
    if not students:
        return {
            "selected_subject": subject_filter or "all",
            "available_subjects": [],
            "summary": {
                "students_evaluated": 0,
                "at_risk_count": 0,
                "cohort_avg_percent": None,
                "weak_topics_count": 0,
            },
            "at_risk_students": [],
            "weakest_topics": [],
            "students_overview": [],
        }

    student_ids = [s.id for s in students]
    all_ext = (
        db.query(StudentExamResult)
        .options(
            joinedload(StudentExamResult.exam_session).joinedload(ExamSession.exam),
            selectinload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult_subject_attr()),
            selectinload(StudentExamResult.group_results),
        )
        .filter(StudentExamResult.student_id.in_(student_ids))
        .all()
    )
    all_prac = (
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
            StudentPracticeAttempt.student_id.in_(student_ids),
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .all()
    )
    all_hist = (
        db.query(HistoricalExamResult)
        .options(selectinload(HistoricalExamResult.subject_results))
        .filter(HistoricalExamResult.student_id.in_(student_ids))
        .all()
    )

    ext_by_st: Dict[uuid.UUID, List[StudentExamResult]] = defaultdict(list)
    for r in all_ext:
        ext_by_st[r.student_id].append(r)

    prac_by_st: Dict[uuid.UUID, List[StudentPracticeAttempt]] = defaultdict(list)
    for a in all_prac:
        prac_by_st[a.student_id].append(a)

    hist_by_st: Dict[uuid.UUID, List[HistoricalExamResult]] = defaultdict(list)
    for h in all_hist:
        hist_by_st[h.student_id].append(h)

    available_subjects: Set[str] = set()
    at_risk_students: List[Dict[str, Any]] = []
    students_overview: List[Dict[str, Any]] = []
    cohort_avg_inputs: List[float] = []

    cohort_topic_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for st in students:
        res = _compute_student_timeline_and_topics(
            external_results=ext_by_st.get(st.id, []),
            practice_attempts=prac_by_st.get(st.id, []),
            historical_results=hist_by_st.get(st.id, []),
            session_peer_avgs={},
            practice_peer_avgs={},
            subject_filter=subject_filter,
            locale=locale,
        )
        available_subjects.update(res["available_subjects"])

        timeline = res["timeline"]
        kpis = res["kpis"]
        scores = [pt["score_percent"] for pt in timeline]

        if scores:
            cohort_avg_inputs.append(kpis["current_avg_percent"])
            latest = scores[-1]
            prior_avg = (
                round(sum(scores[:-1]) / len(scores[:-1]), 1)
                if len(scores) >= 2
                else None
            )
            drop_from_prior = round(prior_avg - latest, 1) if prior_avg is not None else 0.0
            reasons: List[str] = []
            if prior_avg is not None and drop_from_prior >= 10.0:
                reasons.append("score_drop_10pct")
            if latest < 60.0:
                reasons.append("below_60_threshold")

            row = {
                "student_id": str(st.id),
                "full_name": st.full_name,
                "username": st.username,
                "grade": st.grade,
                "attempts_count": len(scores),
                "current_avg_percent": kpis["current_avg_percent"],
                "latest_percent": latest,
                "prior_avg_percent": prior_avg,
                "delta_percent": kpis["delta_percent"],
                "trend_status": kpis["trend_status"],
                "weakest_topic": res["weakest_topic"],
                "is_at_risk": len(reasons) > 0,
                "risk_reasons": reasons,
            }
            students_overview.append(row)
            if reasons:
                at_risk_students.append(row)
        else:
            students_overview.append({
                "student_id": str(st.id),
                "full_name": st.full_name,
                "username": st.username,
                "grade": st.grade,
                "attempts_count": 0,
                "current_avg_percent": None,
                "latest_percent": None,
                "prior_avg_percent": None,
                "delta_percent": None,
                "trend_status": "insufficient_data",
                "weakest_topic": None,
                "is_at_risk": False,
                "risk_reasons": [],
            })

        # Accumulate topic statistics across cohort
        for t in res["topics"]:
            tkey = (t["topic_name"], t["subject"])
            if tkey not in cohort_topic_agg:
                cohort_topic_agg[tkey] = {
                    "topic_name": t["topic_name"],
                    "subject": t["subject"],
                    "student_ids": set(),
                    "accuracy_values": [],
                    "correct_count": 0,
                    "total_count": 0,
                    "attempts_count": 0,
                }
            agg = cohort_topic_agg[tkey]
            agg["student_ids"].add(str(st.id))
            agg["accuracy_values"].append(t["accuracy_percent"])
            agg["correct_count"] += t["correct_count"]
            agg["total_count"] += t["total_count"]
            agg["attempts_count"] += t["attempts_count"]

    weakest_topics: List[Dict[str, Any]] = []
    for agg in cohort_topic_agg.values():
        if agg["total_count"] > 0 and agg["correct_count"] >= 0 and len(agg["accuracy_values"]) > 0:
            # Blend cleanly if counts exist for all entries vs mixed entries
            acc = (
                round((agg["correct_count"] / agg["total_count"]) * 100.0, 1)
                if agg["correct_count"] > 0
                else round(sum(agg["accuracy_values"]) / len(agg["accuracy_values"]), 1)
            )
        else:
            acc = round(sum(agg["accuracy_values"]) / len(agg["accuracy_values"]), 1) if agg["accuracy_values"] else 0.0
        weakest_topics.append({
            "topic_name": agg["topic_name"],
            "subject": agg["subject"],
            "accuracy_percent": acc,
            "students_count": len(agg["student_ids"]),
            "attempts_count": agg["attempts_count"],
            "correct_count": agg["correct_count"],
            "total_count": agg["total_count"],
            "status": _mastery_status(acc),
        })

    weakest_topics.sort(
        key=lambda t: (t["accuracy_percent"], -t["students_count"], t["topic_name"])
    )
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

    cohort_avg = (
        round(sum(cohort_avg_inputs) / len(cohort_avg_inputs), 1)
        if cohort_avg_inputs
        else None
    )
    return {
        "selected_subject": subject_filter or "all",
        "available_subjects": sorted(available_subjects),
        "summary": {
            "students_evaluated": len(cohort_avg_inputs),
            "total_students": len(students),
            "at_risk_count": len(at_risk_students),
            "cohort_avg_percent": cohort_avg,
            "weak_topics_count": sum(1 for t in weakest_topics if t["status"] == "needs_focus"),
        },
        "at_risk_students": at_risk_students,
        "weakest_topics": weakest_topics,
        "students_overview": students_overview,
    }
