import io
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response as FastApiResponse
from fastapi.concurrency import run_in_threadpool
import pandas as pd
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.security import (
    create_access_token,
    enforce_exam_device_and_browser_policy,
    enforce_exam_schedule_window,
    get_exam_schedule_state,
    get_subject_institute_id,
    require_admin,
    require_student,
    require_teacher,
    require_tenant_institute_id,
    validate_exam_schedule_bounds,
)
from app.db.models import (
    Exam,
    ExamAssignment,
    ExamLog,
    ExamSession,
    Institute,
    InstituteSettings,
    Question,
    Response,
    Student,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.credit_service import consume_institute_credit_atomic
from app.schemas.exam import (
    AnswerSubmit,
    BatchAnswerSubmit,
    BulkQuestionImportResult,
    GenerateAiMcqsRequest,
    PublishCoachingExamRequest,
    PublishCoachingExamResponse,
    QuestionAdminOut,
    QuestionCreate,
    QuestionOut,
    ResponseOut,
)
from app.services.question_shuffler import generate_student_paper

router = APIRouter(prefix="/exam", tags=["exam"])
logger = logging.getLogger(__name__)
settings = get_settings()


async def _latest_session(
    db: AsyncSession,
    student_id: int,
    subject: dict[str, object],
) -> ExamSession | None:
    session_id = subject.get("session_id")
    if session_id:
        result = await db.execute(
            select(ExamSession).where(
                ExamSession.id == int(session_id),
                ExamSession.student_id == student_id,
            )
        )
        session = result.scalar_one_or_none()
        if session:
            return session

    result = await db.execute(
        select(ExamSession)
        .where(
            ExamSession.student_id == student_id,
            ExamSession.end_time.is_(None),
        )
        .order_by(ExamSession.start_time.desc())
        .limit(1)
    )
    session = result.scalar_one_or_none()
    if session:
        return session

    result = await db.execute(
        select(ExamSession)
        .where(ExamSession.student_id == student_id)
        .order_by(ExamSession.start_time.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def resolve_questions_for_scope(
    db: AsyncSession,
    institute_id: int | None,
    exam_id: int | None = None,
) -> list[Question]:
    """
    Resolves the exact active Question list for an exam/institute without ever
    bleeding unscoped/global questions (`institute_id IS NULL`) or another exam's
    archived/snapshotted questions into a coaching institute's private bank.
    """
    if exam_id is not None:
        res = await db.execute(
            select(Question)
            .where(Question.exam_id == int(exam_id), Question.is_archived.is_(False))
            .order_by(Question.id)
        )
        questions = res.scalars().all()
        if questions:
            return questions

    if institute_id is not None:
        res = await db.execute(
            select(Question)
            .where(
                Question.institute_id == int(institute_id),
                Question.exam_id.is_(None),
                Question.is_archived.is_(False),
            )
            .order_by(Question.id)
        )
        return res.scalars().all()

    # Only truly unscoped standalone demo sessions (neither institute nor exam) may see global demo questions
    res = await db.execute(
        select(Question)
        .where(
            Question.institute_id.is_(None),
            Question.exam_id.is_(None),
            Question.is_archived.is_(False),
        )
        .order_by(Question.id)
    )
    return res.scalars().all()


def _extract_max_attempt_questions(exam_obj: Exam | None) -> int | None:
    if not exam_obj or not exam_obj.proctor_config_json:
        return None
    try:
        cfg = json.loads(exam_obj.proctor_config_json)
        val = cfg.get("max_attempt_questions")
        if val is not None and int(val) > 0:
            return int(val)
    except Exception:
        pass
    return None


def effective_paper_target(paper_questions: list[Question], max_attempt: int | None) -> tuple[int, float]:
    """
    Returns (target_question_count, target_max_marks).
    If teacher configured max_attempt (e.g. solve 50 out of 100 questions),
    target_question_count = min(len, 50) and target_max_marks scales accordingly.
    """
    total_cnt = len(paper_questions)
    if not total_cnt:
        return 0, 0.0
    if max_attempt and max_attempt > 0 and max_attempt < total_cnt:
        avg_mark = sum(float(q.marks) for q in paper_questions) / total_cnt
        return max_attempt, round(avg_mark * max_attempt, 2)
    return total_cnt, round(sum(float(q.marks) for q in paper_questions), 2)


def _option_text_map(q: Question) -> dict[str, str]:
    return {
        "A": str(q.option_a or ""),
        "B": str(q.option_b or ""),
        "C": str(q.option_c or ""),
        "D": str(q.option_d or ""),
    }


async def compute_session_mcq_result(
    db: AsyncSession,
    sess: ExamSession,
    ex: Exam | None = None,
    prefetched_resp_rows: list[tuple[Response, Question]] | None = None,
) -> dict[str, Any]:
    """Computes authoritative MCQ score breakdown for a completed exam session."""
    if ex is None and sess.exam_id:
        ex = await db.get(Exam, int(sess.exam_id))

    paper_questions = await resolve_questions_for_scope(db, sess.institute_id, sess.exam_id)
    max_att = _extract_max_attempt_questions(ex)
    target_q_cnt, target_max_m = effective_paper_target(paper_questions, max_att)

    if prefetched_resp_rows is None:
        prefetched_resp_rows = (
            await db.execute(
                select(Response, Question)
                .join(Question, Question.id == Response.question_id)
                .where(Response.student_id == sess.student_id)
            )
        ).all()

    paper_ids = {q.id for q in paper_questions}
    # Always recover any archived questions that this candidate already answered in this session
    session_answered_qs = [
        q for r, q in prefetched_resp_rows
        if r.session_id == sess.id and q.id not in paper_ids
    ]
    if session_answered_qs:
        seen_extra: set[int] = set()
        for eq in session_answered_qs:
            if eq.id not in seen_extra:
                seen_extra.add(eq.id)
                paper_questions.append(eq)
                paper_ids.add(eq.id)

    dedup: dict[int, tuple[Response, Question]] = {}
    for r, q in prefetched_resp_rows:
        if not (r.session_id == sess.id or r.session_id is None):
            continue
        if paper_ids and q.id not in paper_ids:
            continue
        if q.id not in dedup or r.session_id == sess.id:
            dedup[q.id] = (r, q)

    sess_resps = list(dedup.values())

    correct_cnt = 0
    wrong_cnt = 0
    earned = 0.0
    for r, q in sess_resps:
        is_right = (r.selected_option or "").strip().upper() == (q.correct_option or "").strip().upper()
        if is_right:
            correct_cnt += 1
        else:
            wrong_cnt += 1
        if r.marks_awarded is not None:
            earned += float(r.marks_awarded)
        else:
            earned += float(q.marks) if is_right else -float(q.negative_marks or 0.0)

    question_breakdown: list[dict[str, Any]] = []
    source_questions = paper_questions if paper_questions else [q for _, q in sess_resps]
    for q_idx, q in enumerate(source_questions, start=1):
        opt_map = _option_text_map(q)
        cor = (q.correct_option or "").strip().upper()
        pair = dedup.get(q.id)
        if pair:
            r, _ = pair
            sel = (r.selected_option or "").strip().upper()
            is_right = sel == cor
            question_breakdown.append(
                {
                    "q_no": q_idx,
                    "question_id": q.id,
                    "question": (q.question_text or "")[:240],
                    "your_option": sel,
                    "your_text": opt_map.get(sel, ""),
                    "correct_option": cor,
                    "correct_text": opt_map.get(cor, ""),
                    "is_correct": is_right,
                    "status": "CORRECT" if is_right else "WRONG",
                }
            )
        else:
            question_breakdown.append(
                {
                    "q_no": q_idx,
                    "question_id": q.id,
                    "question": (q.question_text or "")[:240],
                    "your_option": None,
                    "your_text": "",
                    "correct_option": cor,
                    "correct_text": opt_map.get(cor, ""),
                    "is_correct": False,
                    "status": "SKIPPED",
                }
            )

    total_q = target_q_cnt if target_q_cnt > 0 else len(sess_resps)
    unanswered_cnt = max(0, total_q - len(sess_resps))
    max_m = target_max_m if target_max_m > 0 else sum(float(q.marks) for _, q in sess_resps)
    pct = round((earned / max_m) * 100.0, 1) if max_m > 0 else 0.0
    passing_marks = float(ex.passing_marks) if ex and ex.passing_marks is not None else 0.0
    passed = (earned >= passing_marks) if passing_marks > 0 else (pct >= 33.0 if max_m > 0 else True)

    return {
        "session_id": sess.id,
        "exam_id": ex.id if ex else None,
        "exam_title": ex.title if ex else (sess.location or "Examination"),
        "results_published": True,
        "status": sess.status,
        "answered_count": len(sess_resps),
        "correct_count": correct_cnt,
        "wrong_count": wrong_cnt,
        "unanswered_count": unanswered_cnt,
        "total_questions": total_q,
        "score": round(float(earned), 2),
        "max_marks": round(float(max_m), 2),
        "percentage": pct,
        "passing_marks": passing_marks,
        "passed": passed,
        "trust_score": round(float(sess.trust_score), 1),
        "submitted_at": sess.end_time.isoformat() if sess.end_time else None,
        "question_breakdown": question_breakdown,
    }


def _assert_session_unlocked(session: ExamSession) -> None:
    if session.status == "TERMINATED" or (session.trust_score is not None and float(session.trust_score) <= 30.0):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="SESSION_TERMINATED: Your exam session has been terminated due to integrity violations.",
        )
    if session.is_frozen or session.status == "FROZEN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"SESSION_FROZEN: {session.freeze_reason or 'Your exam session is currently frozen by the invigilator.'}",
        )


@router.get("/questions", response_model=list[QuestionOut])
async def get_questions(
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> list[QuestionOut]:
    student_id = int(subject.get("student_id", 1))
    session = await _latest_session(db, student_id, subject)
    if session is not None:
        _assert_session_unlocked(session)

    exam_id = subject.get("exam_id")
    inst_id = get_subject_institute_id(subject)

    if exam_id:
        exam_obj = await db.get(Exam, int(exam_id))
        if exam_obj:
            enforce_exam_schedule_window(exam_obj)
            if exam_obj.proctor_config_json:
                try:
                    enforce_exam_device_and_browser_policy(request, json.loads(exam_obj.proctor_config_json))
                except ValueError:
                    pass

    questions = await resolve_questions_for_scope(db, inst_id, int(exam_id) if exam_id else None)

    student_id = int(subject.get("student_id", 1))

    # Deterministic shuffling per student
    shuffled = generate_student_paper(questions, student_seed=student_id)
    return [
        QuestionOut(
            id=item["id"],
            question=item["question"],
            options=item["options"],
            option_ids=item["shuffledOrder"],
        )
        for item in shuffled
    ]


@router.get("/session-status")
async def get_exam_session_status(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Returns authoritative server-side remaining time, deadline and submission status."""
    student_id = int(subject["student_id"])
    now = datetime.now(timezone.utc)
    session = await _latest_session(db, student_id, subject)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active exam session found for candidate.",
        )

    duration_mins = int(subject.get("duration_minutes") or 60)
    session_start = session.start_time
    if session_start.tzinfo is None:
        session_start = session_start.replace(tzinfo=timezone.utc)
    else:
        session_start = session_start.astimezone(timezone.utc)

    elapsed_seconds = max(0, int((now - session_start).total_seconds()))
    total_seconds = duration_mins * 60
    remaining_seconds = max(0, total_seconds - elapsed_seconds)
    is_submitted = (session.end_time is not None) or (remaining_seconds == 0)

    # Enforce auto-submit timestamp if timer ran out
    if remaining_seconds == 0 and session.end_time is None:
        session.end_time = now
        if session.status not in {"FROZEN", "TERMINATED"}:
            session.status = "SUBMITTED"
        await db.commit()

    exam_obj = await db.get(Exam, int(session.exam_id)) if session.exam_id else None
    if exam_obj and exam_obj.ends_at:
        ea = exam_obj.ends_at if exam_obj.ends_at.tzinfo else exam_obj.ends_at.replace(tzinfo=timezone.utc)
        window_remaining = max(0, int((ea - now).total_seconds()))
        remaining_seconds = min(remaining_seconds, window_remaining)
        if remaining_seconds == 0 and session.end_time is None:
            session.end_time = now
            if session.status not in {"FROZEN", "TERMINATED"}:
                session.status = "SUBMITTED"
            is_submitted = True
            await db.commit()

    max_attempt_questions = _extract_max_attempt_questions(exam_obj)
    is_terminated = (session.status == "TERMINATED") or (
        session.trust_score is not None and float(session.trust_score) <= 30.0
    )
    is_frozen = (not is_terminated) and bool(session.is_frozen or session.status == "FROZEN")
    instant_result = (
        await compute_session_mcq_result(db, session, exam_obj)
        if (is_submitted and not is_terminated)
        else None
    )

    return {
        "session_id": session.id,
        "exam_slug": exam_obj.slug if exam_obj else None,
        "student_id": student_id,
        "roll_no": str(subject.get("roll_no") or ""),
        "candidate_name": str(subject.get("candidate_name") or ""),
        "start_time": session_start.isoformat(),
        "duration_minutes": duration_mins,
        "server_time": now.isoformat(),
        "elapsed_seconds": elapsed_seconds,
        "remaining_seconds": 0 if (is_submitted or is_terminated) else remaining_seconds,
        "is_submitted": is_submitted,
        "is_terminated": is_terminated,
        "is_frozen": is_frozen,
        "freeze_reason": session.freeze_reason,
        "status": session.status,
        "trust_score": round(float(session.trust_score), 1),
        "submitted_at": session.end_time.isoformat() if session.end_time else None,
        "max_attempt_questions": max_attempt_questions,
        "result": instant_result,
    }


@router.get("/my-answers")
async def get_my_answers(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Retrieves all candidate responses for the active session from database for reliable reload recovery."""
    student_id = int(subject["student_id"])
    session = await _latest_session(db, student_id, subject)
    stmt = select(Response).where(Response.student_id == student_id)
    if session is not None:
        stmt = stmt.where(or_(Response.session_id == session.id, Response.session_id.is_(None)))
    result = await db.execute(stmt)
    responses = result.scalars().all()
    answers_map = {str(r.question_id): r.selected_option for r in responses}
    return {
        "student_id": student_id,
        "session_id": session.id if session else None,
        "total_answered": len(answers_map),
        "answers": answers_map,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/answers", response_model=ResponseOut)
async def submit_answer(
    payload: AnswerSubmit,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> ResponseOut:
    student_id = int(subject["student_id"])

    # 1. Validate session ownership and active status
    session = await _latest_session(db, student_id, subject)
    if session is None or session.student_id != student_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active exam session not found or unauthorized.",
        )
    _assert_session_unlocked(session)

    # 2. Block answer tampering if session is already finalized/submitted
    if session.end_time is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has already been submitted. Answer modifications are rejected.",
        )

    # 3. Enforce server-side examination deadline
    duration_mins = int(subject.get("duration_minutes") or 60)
    grace_seconds = getattr(settings, "AUTO_SUBMIT_GRACE_SECONDS", 60)
    submitted_at = datetime.now(timezone.utc)
    session_start = session.start_time
    if session_start.tzinfo is None:
        session_start = session_start.replace(tzinfo=timezone.utc)
    else:
        session_start = session_start.astimezone(timezone.utc)

    elapsed_seconds = (submitted_at - session_start).total_seconds()
    max_seconds = (duration_mins * 60) + grace_seconds

    if elapsed_seconds > max_seconds:
        session.end_time = submitted_at
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam time limit has expired. Responses are locked.",
        )

    question = await db.get(Question, payload.question_id)
    if question is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Question not found.",
        )

    result = await db.execute(
        select(Response).where(
            Response.student_id == student_id,
            Response.question_id == payload.question_id,
        )
    )
    response = result.scalar_one_or_none()

    if response:
        response.selected_option = payload.selected_option
        response.timestamp = submitted_at
        if response.session_id is None:
            response.session_id = session.id
        if response.institute_id is None:
            response.institute_id = session.institute_id
        if response.exam_id is None:
            response.exam_id = session.exam_id
        await db.commit()
    else:
        exam_obj = await db.get(Exam, int(session.exam_id)) if session.exam_id else None
        max_attempt = _extract_max_attempt_questions(exam_obj)
        if max_attempt and max_attempt > 0:
            answered_cnt = (
                await db.execute(
                    select(func.count(Response.id)).where(
                        Response.student_id == student_id,
                        or_(Response.session_id == session.id, Response.session_id.is_(None)),
                    )
                )
            ).scalar_one()
            if int(answered_cnt or 0) >= max_attempt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Attempt limit reached: you may only solve {max_attempt} questions in this exam. Clear another answer first to answer this question.",
                )

        db.add(
            Response(
                institute_id=session.institute_id or get_subject_institute_id(subject),
                exam_id=session.exam_id or subject.get("exam_id"),
                session_id=session.id,
                student_id=student_id,
                question_id=payload.question_id,
                selected_option=payload.selected_option,
                timestamp=submitted_at,
            )
        )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            existing = (
                await db.execute(
                    select(Response).where(
                        Response.student_id == student_id,
                        Response.question_id == payload.question_id,
                    )
                )
            ).scalar_one_or_none()
            if existing:
                existing.selected_option = payload.selected_option
                existing.timestamp = submitted_at
                existing.session_id = session.id
                if session.institute_id is not None:
                    existing.institute_id = session.institute_id
                if session.exam_id is not None:
                    existing.exam_id = session.exam_id
                await db.commit()

    return ResponseOut(
        question_id=payload.question_id,
        selected_option=payload.selected_option,
        submitted_at=submitted_at,
        saved=True,
    )


@router.post("/answers/batch")
async def submit_answers_batch(
    payload: BatchAnswerSubmit,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Atomically upserts all candidate answers in one request before final exam submission."""
    student_id = int(subject["student_id"])
    session = await _latest_session(db, student_id, subject)
    if session is None or session.student_id != student_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active exam session not found or unauthorized.",
        )
    _assert_session_unlocked(session)
    if session.end_time is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam has already been submitted. Answer modifications are rejected.",
        )

    duration_mins = int(subject.get("duration_minutes") or 60)
    grace_seconds = getattr(settings, "AUTO_SUBMIT_GRACE_SECONDS", 60)
    submitted_at = datetime.now(timezone.utc)
    session_start = session.start_time
    session_start = (
        session_start.replace(tzinfo=timezone.utc)
        if session_start.tzinfo is None
        else session_start.astimezone(timezone.utc)
    )
    if (submitted_at - session_start).total_seconds() > (duration_mins * 60) + grace_seconds:
        session.end_time = submitted_at
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Exam time limit has expired. Responses are locked.",
        )

    # Deduplicate incoming list cleanly (last selection wins)
    dedup: dict[int, str] = {}
    for item in payload.answers:
        dedup[int(item.question_id)] = item.selected_option.strip().upper()
    if not dedup:
        return {"saved_count": 0, "total_answered": 0}

    valid_q_ids = set(
        (
            await db.execute(select(Question.id).where(Question.id.in_(list(dedup.keys()))))
        ).scalars().all()
    )
    existing_rows = (
        await db.execute(select(Response).where(Response.student_id == student_id))
    ).scalars().all()
    existing_by_qid = {r.question_id: r for r in existing_rows}

    exam_obj = await db.get(Exam, int(session.exam_id)) if session.exam_id else None
    max_attempt = _extract_max_attempt_questions(exam_obj)
    session_existing_qids = {
        r.question_id for r in existing_rows
        if r.session_id == session.id or r.session_id is None
    }

    saved_count = 0
    for qid, opt in dedup.items():
        if qid not in valid_q_ids:
            continue
        existing = existing_by_qid.get(qid)
        if existing:
            if existing.question_id not in session_existing_qids and max_attempt and len(session_existing_qids) >= max_attempt:
                continue
            existing.selected_option = opt
            existing.timestamp = submitted_at
            existing.session_id = session.id
            if session.institute_id is not None:
                existing.institute_id = session.institute_id
            if session.exam_id is not None:
                existing.exam_id = session.exam_id
            session_existing_qids.add(qid)
            saved_count += 1
        else:
            if max_attempt and len(session_existing_qids) >= max_attempt:
                continue
            db.add(
                Response(
                    institute_id=session.institute_id or get_subject_institute_id(subject),
                    exam_id=session.exam_id or subject.get("exam_id"),
                    session_id=session.id,
                    student_id=student_id,
                    question_id=qid,
                    selected_option=opt,
                    timestamp=submitted_at,
                )
            )
            session_existing_qids.add(qid)
            saved_count += 1

    await db.commit()
    return {"saved_count": saved_count, "total_answered": len(session_existing_qids)}


@router.delete("/answers/{question_id}")
async def clear_answer(
    question_id: int,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Allows a candidate to unselect/clear a single question response before submission."""
    student_id = int(subject["student_id"])
    session = await _latest_session(db, student_id, subject)
    if session is None or session.student_id != student_id:
        raise HTTPException(status_code=403, detail="Active exam session not found.")
    _assert_session_unlocked(session)
    if session.end_time is not None:
        raise HTTPException(status_code=403, detail="Exam has already been submitted.")

    await db.execute(
        delete(Response).where(
            Response.student_id == student_id,
            Response.question_id == question_id,
        )
    )
    await db.commit()
    return {"cleared": True, "question_id": question_id}


@router.post("/timestamp")
async def save_timestamp(
    event: str,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    student_id = int(subject["student_id"])
    timestamp = datetime.now(timezone.utc)
    normalized_event = event.strip().upper().replace("-", "_").replace(" ", "_")
    session = await _latest_session(db, student_id, subject)

    if normalized_event in {"END", "EXAM_END", "SUBMIT"}:
        if session:
            _assert_session_unlocked(session)
            if session.end_time is not None:
                # Idempotent single finalization: already finalized — return instant result
                return {
                    "event": normalized_event,
                    "timestamp": session.end_time.isoformat(),
                    "status": "already_submitted",
                    "result": await compute_session_mcq_result(db, session),
                }
            session.end_time = timestamp
            if session.status not in {"FROZEN", "TERMINATED"}:
                session.status = "SUBMITTED"

    db.add(
        ExamLog(
            student_id=student_id,
            session_id=session.id if session else None,
            event_type=normalized_event,
            timestamp=timestamp,
            details=(
                f'{{"source":"exam_timestamp","session_id":'
                f'{session.id if session else "null"}}}'
            ),
        )
    )
    await db.commit()
    instant_result = None
    if normalized_event in {"END", "EXAM_END", "SUBMIT"} and session:
        instant_result = await compute_session_mcq_result(db, session)
    return {
        "event": normalized_event,
        "timestamp": timestamp.isoformat(),
        "status": "recorded",
        "result": instant_result,
    }


@router.get("/admin/questions", response_model=list[QuestionAdminOut])
async def list_admin_questions(
    search: str | None = Query(default=None),
    subject_name: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    exam_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> list[QuestionAdminOut]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = (
        select(Question)
        .where(Question.is_archived.is_(False))
        .order_by(Question.id.desc())
    )
    if exam_id is not None:
        stmt = stmt.where(Question.exam_id == int(exam_id))
    else:
        stmt = stmt.where(Question.exam_id.is_(None))
    if tenant_id is not None:
        stmt = stmt.where(Question.institute_id == tenant_id)
    if subject_name:
        stmt = stmt.where(Question.subject_name == subject_name.strip())
    if difficulty:
        stmt = stmt.where(Question.difficulty == difficulty.strip())
    if review_status:
        stmt = stmt.where(Question.review_status == review_status.strip().upper())
    result = await db.execute(stmt)
    questions = result.scalars().all()
    if search:
        term = search.strip().lower()
        questions = [
            q for q in questions
            if term in q.question_text.lower() or (q.topic and term in q.topic.lower())
        ]
    return [
        QuestionAdminOut(
            id=q.id,
            question=q.question_text,
            option_a=q.option_a,
            option_b=q.option_b,
            option_c=q.option_c,
            option_d=q.option_d,
            correct_option=q.correct_option,
            exam_id=q.exam_id,
            subject_name=q.subject_name,
            topic=q.topic,
            difficulty=q.difficulty,
            marks=q.marks,
            negative_marks=q.negative_marks,
            explanation=q.explanation,
            source=q.source,
            review_status=q.review_status,
        )
        for q in questions
    ]


@router.put("/admin/questions/{question_id}", response_model=QuestionAdminOut)
async def update_admin_question(
    question_id: int,
    payload: QuestionCreate,
    subject_name: str | None = Query(default=None),
    topic: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> QuestionAdminOut:
    tenant_id = require_tenant_institute_id(admin)
    q = await db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="Question not found")
    if tenant_id is not None and q.institute_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied: Question belongs to another institute.")
    q.question_text = payload.question_text
    q.option_a = payload.option_a
    q.option_b = payload.option_b
    q.option_c = payload.option_c
    q.option_d = payload.option_d
    q.correct_option = payload.correct_option
    if subject_name is not None:
        q.subject_name = subject_name.strip() or None
    if topic is not None:
        q.topic = topic.strip() or None
    if difficulty is not None:
        q.difficulty = difficulty.strip()
    if review_status is not None:
        q.review_status = review_status.strip().upper()
    await db.commit()
    await db.refresh(q)
    return QuestionAdminOut(
        id=q.id,
        question=q.question_text,
        option_a=q.option_a,
        option_b=q.option_b,
        option_c=q.option_c,
        option_d=q.option_d,
        correct_option=q.correct_option,
        exam_id=q.exam_id,
        subject_name=q.subject_name,
        topic=q.topic,
        difficulty=q.difficulty,
        marks=q.marks,
        negative_marks=q.negative_marks,
        explanation=q.explanation,
        source=q.source,
        review_status=q.review_status,
    )


@router.post("/admin/questions", response_model=QuestionAdminOut, status_code=status.HTTP_201_CREATED)
async def create_admin_question(
    payload: QuestionCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> QuestionAdminOut:
    tenant_id = require_tenant_institute_id(admin)
    question = Question(
        institute_id=tenant_id,
        created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
        question_text=payload.question_text,
        option_a=payload.option_a,
        option_b=payload.option_b,
        option_c=payload.option_c,
        option_d=payload.option_d,
        correct_option=payload.correct_option,
    )
    db.add(question)
    await db.commit()
    await db.refresh(question)
    return QuestionAdminOut(
        id=question.id,
        question=question.question_text,
        option_a=question.option_a,
        option_b=question.option_b,
        option_c=question.option_c,
        option_d=question.option_d,
        correct_option=question.correct_option,
    )


@router.delete("/admin/questions/all")
async def delete_all_admin_questions(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, str]:
    """
    Clears the editable draft Question Bank (`exam_id IS NULL`) while preserving historical exam results:
    questions already answered by students are safely soft-archived instead of cascade-deleting responses.
    """
    tenant_id = require_tenant_institute_id(admin)
    bank_stmt = select(Question.id).where(
        Question.exam_id.is_(None),
        Question.is_archived.is_(False),
    )
    if tenant_id is not None:
        bank_stmt = bank_stmt.where(Question.institute_id == tenant_id)
    bank_q_ids = [qid for qid in (await db.execute(bank_stmt)).scalars().all()]
    if bank_q_ids:
        used_q_ids = set(
            (
                await db.execute(
                    select(Response.question_id)
                    .where(Response.question_id.in_(bank_q_ids))
                    .distinct()
                )
            ).scalars().all()
        )
        unused_q_ids = [qid for qid in bank_q_ids if qid not in used_q_ids]
        if used_q_ids:
            await db.execute(
                update(Question)
                .where(Question.id.in_(list(used_q_ids)))
                .values(is_archived=True)
            )
        if unused_q_ids:
            await db.execute(delete(Question).where(Question.id.in_(unused_q_ids)))
    await db.commit()
    return {"status": "cleared", "message": "Question bank cleared safely (past exam answers preserved)."}


@router.delete("/admin/questions/{question_id}")
async def delete_admin_question(
    question_id: int,
    force: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> dict[str, str | int]:
    tenant_id = require_tenant_institute_id(admin)
    question = await db.get(Question, question_id)
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")
    if tenant_id is not None and question.institute_id != tenant_id:
        raise HTTPException(status_code=403, detail="Access denied: Question belongs to another institute.")
    used = (
        await db.execute(select(Response.id).where(Response.question_id == question_id).limit(1))
    ).first()
    if used:
        if not force:
            raise HTTPException(
                status_code=409,
                detail="Question has student responses. Pass force=true to archive without losing student scores.",
            )
        question.is_archived = True
        await db.commit()
        return {"status": "archived", "question_id": question_id}
    await db.delete(question)
    await db.commit()
    return {"status": "deleted", "question_id": question_id}


# ---------------------------------------------------------------------------
# BULK MCQ IMPORT & AUTOMATION SUITE
# ---------------------------------------------------------------------------

def _parse_sheet_to_questions(content: bytes, filename: str) -> tuple[list[dict], list[str]]:
    lower_fn = filename.lower()
    errors: list[str] = []
    try:
        if lower_fn.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(content))
        else:
            df = pd.read_excel(io.BytesIO(content))
    except Exception as e:
        return [], [f"Failed to read file: {e}"]

    df = df.dropna(how="all")
    if df.empty:
        return [], ["The uploaded file is empty."]

    header_map: dict[str, str] = {}
    for col in df.columns:
        norm = re.sub(r"[\s\-_.\t/()]+", "_", str(col).strip().lower()).strip("_")
        if norm in {"question", "question_text", "question_statement", "problem", "q", "statement"}:
            header_map["question"] = col
        elif norm in {"option_a", "optiona", "opt_a", "opta", "a", "option_1", "choice_a"}:
            header_map["option_a"] = col
        elif norm in {"option_b", "optionb", "opt_b", "optb", "b", "option_2", "choice_b"}:
            header_map["option_b"] = col
        elif norm in {"option_c", "optionc", "opt_c", "optc", "c", "option_3", "choice_c"}:
            header_map["option_c"] = col
        elif norm in {"option_d", "optiond", "opt_d", "optd", "d", "option_4", "choice_d"}:
            header_map["option_d"] = col
        elif norm in {"correct_option", "correct_answer", "answer", "ans", "correct", "key", "right_answer"}:
            header_map["correct_option"] = col

    missing = [req for req in ["question", "option_a", "option_b", "option_c", "option_d", "correct_option"] if req not in header_map]
    if missing:
        return [], [f"Missing required columns: {', '.join(missing)}. Please download and use the provided template."]

    def _clean_cell_str(value: Any) -> str:
        if pd.isna(value):
            return ""
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return re.sub(r"\s+", " ", str(value)).strip()

    parsed: list[dict] = []
    seen_in_sheet: set[tuple[str, str, str, str, str]] = set()
    for idx, row in df.iterrows():
        row_num = idx + 2
        q_text = _clean_cell_str(row[header_map["question"]])
        if not q_text:
            continue

        opt_a = _clean_cell_str(row[header_map["option_a"]])
        opt_b = _clean_cell_str(row[header_map["option_b"]])
        opt_c = _clean_cell_str(row[header_map["option_c"]])
        opt_d = _clean_cell_str(row[header_map["option_d"]])
        raw_ans = _clean_cell_str(row[header_map["correct_option"]])

        if not (opt_a and opt_b and opt_c and opt_d):
            errors.append(f"Row {row_num}: Options A, B, C, and D are all required.")
            continue

        ans_upper = raw_ans.upper()
        correct: str | None = None
        if ans_upper in {"A", "B", "C", "D"}:
            correct = ans_upper
        elif ans_upper in {"1", "OPT 1", "OPTION 1", "OPTION A"}:
            correct = "A"
        elif ans_upper in {"2", "OPT 2", "OPTION 2", "OPTION B"}:
            correct = "B"
        elif ans_upper in {"3", "OPT 3", "OPTION 3", "OPTION C"}:
            correct = "C"
        elif ans_upper in {"4", "OPT 4", "OPTION 4", "OPTION D"}:
            correct = "D"
        else:
            raw_clean = raw_ans.lower()
            if raw_clean == opt_a.lower():
                correct = "A"
            elif raw_clean == opt_b.lower():
                correct = "B"
            elif raw_clean == opt_c.lower():
                correct = "C"
            elif raw_clean == opt_d.lower():
                correct = "D"
            else:
                errors.append(f"Row {row_num}: Answer '{raw_ans}' does not match A, B, C, D or any option text.")
                continue

        dedup_key = (q_text.lower(), opt_a.lower(), opt_b.lower(), opt_c.lower(), opt_d.lower())
        if dedup_key in seen_in_sheet:
            continue
        seen_in_sheet.add(dedup_key)

        parsed.append({
            "question_text": q_text,
            "option_a": opt_a,
            "option_b": opt_b,
            "option_c": opt_c,
            "option_d": opt_d,
            "correct_option": correct,
        })

    return parsed, errors


def _question_dedup_key(q_text: str, opt_a: str, opt_b: str, opt_c: str, opt_d: str) -> tuple[str, str, str, str, str]:
    return (
        re.sub(r"\s+", " ", q_text or "").strip().lower(),
        re.sub(r"\s+", " ", opt_a or "").strip().lower(),
        re.sub(r"\s+", " ", opt_b or "").strip().lower(),
        re.sub(r"\s+", " ", opt_c or "").strip().lower(),
        re.sub(r"\s+", " ", opt_d or "").strip().lower(),
    )


async def _existing_bank_dedup_keys(
    db: AsyncSession,
    tenant_id: int | None,
) -> set[tuple[str, str, str, str, str]]:
    stmt = select(
        Question.question_text,
        Question.option_a,
        Question.option_b,
        Question.option_c,
        Question.option_d,
    ).where(
        Question.exam_id.is_(None),
        Question.is_archived.is_(False),
    )
    if tenant_id is not None:
        stmt = stmt.where(Question.institute_id == tenant_id)
    else:
        stmt = stmt.where(Question.institute_id.is_(None))
    rows = (await db.execute(stmt)).all()
    return {_question_dedup_key(*r) for r in rows}


@router.post("/admin/questions/upload-sheet", response_model=BulkQuestionImportResult)
async def upload_questions_sheet(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> BulkQuestionImportResult:
    """Imports objective MCQs in bulk from Excel (.xlsx, .xls) or CSV spreadsheet."""
    tenant_id = require_tenant_institute_id(admin)
    filename = file.filename or ""
    if not (filename.lower().endswith(".xlsx") or filename.lower().endswith(".xls") or filename.lower().endswith(".csv")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File must be an Excel spreadsheet (.xlsx, .xls) or CSV (.csv).",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(content) > settings.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Uploaded file exceeds 10 MB limit.")

    parsed_rows, errors = await run_in_threadpool(_parse_sheet_to_questions, content, filename)

    if not parsed_rows and errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "Could not parse questions", "errors": errors},
        )

    existing_keys = await _existing_bank_dedup_keys(db, tenant_id)
    new_questions: list[Question] = []
    skipped_dups = 0
    for r in parsed_rows:
        key = _question_dedup_key(r["question_text"], r["option_a"], r["option_b"], r["option_c"], r["option_d"])
        if key in existing_keys:
            skipped_dups += 1
            continue
        existing_keys.add(key)
        new_questions.append(
            Question(
                institute_id=tenant_id,
                created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
                question_text=r["question_text"],
                option_a=r["option_a"],
                option_b=r["option_b"],
                option_c=r["option_c"],
                option_d=r["option_d"],
                correct_option=r["correct_option"],
            )
        )

    if new_questions:
        db.add_all(new_questions)
        await db.commit()

    return BulkQuestionImportResult(
        status="success",
        imported_count=len(new_questions),
        skipped_count=len(errors) + skipped_dups,
        errors=errors[:20],
    )


@router.post("/admin/questions/bulk", response_model=BulkQuestionImportResult)
async def create_bulk_questions(
    payload: list[QuestionCreate],
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> BulkQuestionImportResult:
    """Inserts a list of parsed questions into the database in a single transaction (deduped against active bank)."""
    if not payload:
        raise HTTPException(status_code=400, detail="Question list cannot be empty.")

    tenant_id = require_tenant_institute_id(admin)
    existing_keys = await _existing_bank_dedup_keys(db, tenant_id)
    new_questions: list[Question] = []
    skipped_dups = 0
    for p in payload:
        key = _question_dedup_key(p.question_text, p.option_a, p.option_b, p.option_c, p.option_d)
        if key in existing_keys:
            skipped_dups += 1
            continue
        existing_keys.add(key)
        new_questions.append(
            Question(
                institute_id=tenant_id,
                created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
                question_text=p.question_text,
                option_a=p.option_a,
                option_b=p.option_b,
                option_c=p.option_c,
                option_d=p.option_d,
                correct_option=p.correct_option,
            )
        )

    if new_questions:
        db.add_all(new_questions)
        await db.commit()

    return BulkQuestionImportResult(
        status="success",
        imported_count=len(new_questions),
        skipped_count=skipped_dups,
    )


@router.get("/admin/questions/sample-template")
async def download_question_template(
    format: str = Query("xlsx"),
    _admin: dict[str, object] = Depends(require_admin),
):
    """Generates a downloadable Excel or CSV question template."""
    sample_data = [
        {
            "Question": "Which data structure follows the LIFO (Last-In-First-Out) principle?",
            "Option A": "Queue",
            "Option B": "Stack",
            "Option C": "Array",
            "Option D": "Linked List",
            "Correct Answer": "B",
        },
        {
            "Question": "What is the average time complexity of searching in a Binary Search Tree?",
            "Option A": "O(1)",
            "Option B": "O(n)",
            "Option C": "O(log n)",
            "Option D": "O(n^2)",
            "Correct Answer": "C",
        },
        {
            "Question": "Which protocol is used for secure communication over the web?",
            "Option A": "HTTP",
            "Option B": "FTP",
            "Option C": "HTTPS",
            "Option D": "SMTP",
            "Correct Answer": "C",
        },
        {
            "Question": "Which SQL keyword is used to sort the result-set in descending order?",
            "Option A": "SORT DESC",
            "Option B": "ORDER BY ... DESC",
            "Option C": "GROUP BY DESC",
            "Option D": "ALIGN DESC",
            "Correct Answer": "B",
        },
        {
            "Question": "Which of the following is volatile primary memory in a computer?",
            "Option A": "ROM",
            "Option B": "Hard Disk Drive",
            "Option C": "RAM",
            "Option D": "SSD",
            "Correct Answer": "C",
        },
    ]

    df = pd.DataFrame(sample_data)

    if format.lower() == "csv":
        csv_buffer = io.StringIO()
        df.to_csv(csv_buffer, index=False)
        return FastApiResponse(
            content=csv_buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="mcq_questions_template.csv"'},
        )
    else:
        out = io.BytesIO()
        with pd.ExcelWriter(out, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="MCQs")
        return FastApiResponse(
            content=out.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="mcq_questions_template.xlsx"'},
        )


def _generate_mcqs_via_gemini(api_key: str, model_name: str, prompt: str) -> str:
    try:
        import google.generativeai as genai_legacy
        genai_legacy.configure(api_key=api_key)
        model = genai_legacy.GenerativeModel(model_name)
        resp = model.generate_content(prompt)
        return getattr(resp, "text", "") or ""
    except ImportError:
        from google import genai
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(model=model_name, contents=prompt)
        return getattr(resp, "text", "") or ""


@router.post("/admin/questions/generate-ai-mcqs")
async def generate_ai_mcqs(
    payload: GenerateAiMcqsRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> dict:
    """Generates objective MCQs using Gemini AI (with transparent fallback flag)."""
    settings = get_settings()
    tenant_id = require_tenant_institute_id(admin)
    api_key = getattr(settings, "GEMINI_API_KEY", "") or os.environ.get("GEMINI_API_KEY", "")
    questions_list: list[dict] = []
    used_fallback = False

    if api_key and getattr(settings, "GEMINI_REMOTE_ENABLED", True):
        try:
            prompt = (
                f"Generate exactly {payload.count} multiple choice questions (MCQs) for the topic '{payload.topic}' with difficulty '{payload.difficulty}'.\n"
                "Return ONLY a raw JSON array of objects with keys:\n"
                '  "question_text": "question statement",\n'
                '  "option_a": "choice A",\n'
                '  "option_b": "choice B",\n'
                '  "option_c": "choice C",\n'
                '  "option_d": "choice D",\n'
                '  "correct_option": "A", "B", "C", or "D"\n'
                "No markdown, no backticks, only JSON array."
            )
            model_name = getattr(settings, "GEMINI_MODEL", "gemini-flash-latest")
            raw = await run_in_threadpool(_generate_mcqs_via_gemini, api_key, model_name, prompt)
            raw = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
            raw = re.sub(r"\s*```$", "", raw.strip()).strip()
            loaded = json.loads(raw)
            if isinstance(loaded, list):
                for item in loaded:
                    if "question_text" in item and "option_a" in item and "correct_option" in item:
                        correct = str(item["correct_option"]).strip().upper()
                        if correct in {"A", "B", "C", "D"}:
                            questions_list.append({
                                "question_text": str(item["question_text"]).strip(),
                                "option_a": str(item["option_a"]).strip(),
                                "option_b": str(item["option_b"]).strip(),
                                "option_c": str(item["option_c"]).strip(),
                                "option_d": str(item["option_d"]).strip(),
                                "correct_option": correct,
                            })
        except Exception as e:
            logger.warning(f"Gemini MCQ generation failed: {e}. Falling back to domain generator.")

    if not questions_list:
        used_fallback = True
        templates = [
            ("Which concept in {topic} is primarily used to optimize time performance?", "Caching / Memoization", "Infinite Recursion", "Linear Searching", "Random Delay", "A"),
            ("What is a core advantage of using {topic} in enterprise systems?", "Modularity and maintainability", "Guaranteed zero memory usage", "Elimination of all errors", "Automatic hardware acceleration", "A"),
            ("Which of the following is considered an anti-pattern when designing {topic}?", "Tight coupling of components", "High cohesion", "Graceful exception handling", "Comprehensive logging", "A"),
            ("What is the standard time complexity for searching optimal paths in {topic}?", "O(log n)", "O(n^3)", "O(2^n)", "O(1)", "A"),
            ("Which fundamental protocol or rule governs communication in {topic}?", "Encapsulation & Abstraction", "Uncontrolled Mutation", "Hardcoded Dependencies", "Global Shared State", "A"),
            ("How does asynchronous execution benefit applications working with {topic}?", "Prevents blocking the main thread", "Slows down CPU clock", "Bypasses all security firewalls", "Replaces memory with disk", "A"),
            ("In {topic}, what does idempotency mean?", "An operation can be applied multiple times without changing the result", "An operation runs in O(1) time always", "An operation only works on integers", "An operation cannot be reversed", "A"),
            ("Which testing technique is most effective for validating corner cases in {topic}?", "Boundary Value Analysis", "Manual guessing", "Skipping assertion checks", "Running code once", "A"),
        ]

        import random
        selected_templates = templates[:payload.count]
        for idx, (tmpl, opt1, opt2, opt3, opt4, _correct) in enumerate(selected_templates):
            q_text = tmpl.format(topic=payload.topic.title())
            opts = [opt1, opt2, opt3, opt4]
            random.seed(hash(payload.topic) + idx)
            random.shuffle(opts)
            correct_letter = ["A", "B", "C", "D"][opts.index(opt1)]
            questions_list.append({
                "question_text": q_text,
                "option_a": opts[0],
                "option_b": opts[1],
                "option_c": opts[2],
                "option_d": opts[3],
                "correct_option": correct_letter,
            })

    if payload.save_immediately and questions_list:
        db_items = [
            Question(
                institute_id=tenant_id,
                topic=payload.topic.strip(),
                difficulty=payload.difficulty,
                created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
                question_text=q["question_text"],
                option_a=q["option_a"],
                option_b=q["option_b"],
                option_c=q["option_c"],
                option_d=q["option_d"],
                correct_option=q["correct_option"],
            )
            for q in questions_list
        ]
        db.add_all(db_items)
        await db.commit()

    return {
        "status": "success",
        "topic": payload.topic,
        "count": len(questions_list),
        "saved_to_db": payload.save_immediately,
        "used_fallback": used_fallback,
        "questions": questions_list,
    }


# ---------------------------------------------------------------------------
# COACHING PUBLISH & PERSISTED BRANDED EXAMS
# ---------------------------------------------------------------------------
published_coaching_exams: dict[str, dict] = {}


def _slugify(text: str) -> str:
    s = text.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s or "exam"


@router.post("/admin/publish-coaching-exam", response_model=PublishCoachingExamResponse)
async def publish_coaching_exam(
    payload: PublishCoachingExamRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> PublishCoachingExamResponse:
    """Persists and publishes the objective MCQ test for a coaching institute."""
    import secrets
    import urllib.parse
    settings = get_settings()
    base_url = getattr(settings, "FRONTEND_URL", "https://examguard-ai.vercel.app").rstrip("/")
    tenant_id = require_tenant_institute_id(admin)

    # Lock coaching name for non-super-admin coaching accounts
    effective_coaching = (
        str(admin.get("institute_name") or payload.coaching_name).strip()
        if admin.get("role") in {"coaching_admin", "institute_admin"}
        else payload.coaching_name.strip()
    )

    if tenant_id is None and effective_coaching:
        inst_res = await db.execute(
            select(Institute).where(func.lower(Institute.name) == effective_coaching.lower()).limit(1)
        )
        matched_inst = inst_res.scalar_one_or_none()
        if matched_inst:
            tenant_id = matched_inst.id

    coaching_slug = _slugify(effective_coaching)
    exam_slug = _slugify(payload.exam_title)
    unique_suffix = secrets.token_hex(3)
    slug = f"{coaching_slug}-{exam_slug}-{unique_suffix}"
    instructions_text = payload.instructions or "Please keep your camera enabled and avoid switching tabs."

    proctor_cfg_dict = {
        "webcam": True,
        "fullscreen": True,
        "tab_switch": True,
        "multi_face": True,
        "phone_detection": True,
        "gaze_tracking": True,
        "strict_safe_browser": bool(payload.strict_safe_browser),
        "block_mobile": bool(payload.block_mobile),
        "max_attempt_questions": payload.max_attempt_questions,
    }

    sa, ea = validate_exam_schedule_bounds(payload.starts_at, payload.ends_at)
    now_utc = datetime.now(timezone.utc)
    initial_status = "SCHEDULED" if (sa and sa > now_utc) else "LIVE"

    persisted_exam = Exam(
        institute_id=tenant_id,
        slug=slug,
        title=payload.exam_title.strip(),
        coaching_name=effective_coaching,
        exam_mode="MCQ",
        duration_minutes=payload.duration_minutes,
        proctor_config_json=json.dumps(proctor_cfg_dict),
        instructions=instructions_text,
        status=initial_status,
        enrollment_mode="OPEN_LINK",
        starts_at=sa,
        ends_at=ea,
        created_by_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
    )
    db.add(persisted_exam)
    await db.flush()

    # Snapshot active draft bank questions onto this published exam so clearing/uploading for a later exam NEVER wipes this exam's paper or scores!
    if tenant_id is not None:
        bank_questions = (
            await db.execute(
                select(Question)
                .where(
                    Question.institute_id == int(tenant_id),
                    Question.exam_id.is_(None),
                    Question.is_archived.is_(False),
                )
                .order_by(Question.id)
            )
        ).scalars().all()
        if bank_questions:
            db.add_all(
                [
                    Question(
                        institute_id=int(tenant_id),
                        exam_id=persisted_exam.id,
                        subject_name=bq.subject_name,
                        topic=bq.topic,
                        difficulty=bq.difficulty,
                        question_type=bq.question_type,
                        marks=bq.marks,
                        negative_marks=bq.negative_marks,
                        explanation=bq.explanation,
                        tags_json=bq.tags_json,
                        source=bq.source,
                        review_status=bq.review_status,
                        created_by_user_id=bq.created_by_user_id,
                        question_text=bq.question_text,
                        option_a=bq.option_a,
                        option_b=bq.option_b,
                        option_c=bq.option_c,
                        option_d=bq.option_d,
                        correct_option=bq.correct_option,
                        is_archived=False,
                    )
                    for bq in bank_questions
                ]
            )
            await db.flush()

    await record_audit_log(
        db,
        action="COACHING_EXAM_PUBLISHED",
        resource_type="exam",
        resource_id=persisted_exam.id,
        actor_identifier=str(admin.get("sub") or "admin"),
        actor_role=str(admin.get("role") or "admin"),
        institute_id=tenant_id,
        details={
            "slug": slug,
            "duration_minutes": payload.duration_minutes,
            "starts_at": sa.isoformat() if sa else None,
            "ends_at": ea.isoformat() if ea else None,
        },
    )
    await db.commit()

    exam_data = {
        "id": persisted_exam.id,
        "slug": slug,
        "coaching_name": effective_coaching,
        "exam_title": payload.exam_title.strip(),
        "duration_minutes": payload.duration_minutes,
        "instructions": instructions_text,
        "starts_at": sa.isoformat() if sa else None,
        "ends_at": ea.isoformat() if ea else None,
        "published_at": persisted_exam.created_at.isoformat() if persisted_exam.created_at else now_utc.isoformat(),
    }
    published_coaching_exams[slug] = exam_data

    q_dict = {
        "coaching": effective_coaching,
        "exam": payload.exam_title.strip(),
        "duration": payload.duration_minutes,
        "exam_id": slug,
    }
    if sa:
        q_dict["starts_at"] = sa.isoformat()
    if ea:
        q_dict["ends_at"] = ea.isoformat()
    if payload.strict_safe_browser and payload.block_mobile:
        q_dict["strict_mode"] = "1"
    else:
        if payload.strict_safe_browser:
            q_dict["strict_seb"] = "1"
        if payload.block_mobile:
            q_dict["block_mobile"] = "1"
    if payload.max_attempt_questions:
        q_dict["max_attempt"] = str(payload.max_attempt_questions)

    query_params = urllib.parse.urlencode(q_dict)
    shareable_url = f"{base_url}/src/pages/mcq-exam.html?{query_params}"

    if payload.strict_safe_browser or payload.block_mobile:
        policy_parts = []
        if payload.strict_safe_browser:
            policy_parts.append("ExamGuard Browser Compulsory")
        if payload.block_mobile:
            policy_parts.append("Laptop/PC Only (Mobile Blocked)")
        device_line = f"🔒 *Security Mode:* Strict Mode Exam ({' + '.join(policy_parts)})"
        instr_line = (
            "⚠️ *Instructions:* Open link on a Windows Laptop/Desktop using ExamGuard Browser, enter your Name & Roll Number to start. Mobile phones and normal browsers are blocked."
            if payload.block_mobile
            else "⚠️ *Instructions:* Open link in ExamGuard Browser, enter your Name & Roll Number to start."
        )
    else:
        device_line = "📱 *Device:* 100% Mobile & PC Friendly"
        instr_line = "⚠️ *Instructions:* Open link, enter your Name & Roll Number to start. Screen lockdown and dynamic identity watermark are active."

    schedule_line = ""
    if sa or ea:
        s_txt = sa.strftime("%d %b %Y %H:%M UTC") if sa else "Now"
        e_txt = ea.strftime("%d %b %Y %H:%M UTC") if ea else "No Hard End"
        schedule_line = f"\n🗓️ *Exam Window:* {s_txt} → {e_txt}"

    whatsapp_text = (
        f"📝 *Online Proctored Exam Announcement*\n"
        f"🏛️ *Institute:* {effective_coaching}\n"
        f"📚 *Exam:* {payload.exam_title.strip()}\n"
        f"⏱️ *Duration:* {payload.duration_minutes} Minutes{schedule_line}\n"
        f"{device_line}\n\n"
        f"👉 *Start Exam Here:* {shareable_url}\n\n"
        f"{instr_line}"
    )
    whatsapp_share_url = f"https://api.whatsapp.com/send?text={urllib.parse.quote(whatsapp_text)}"

    return PublishCoachingExamResponse(
        status="published",
        exam_id=persisted_exam.id,
        slug=slug,
        coaching_name=effective_coaching,
        exam_title=payload.exam_title.strip(),
        duration_minutes=payload.duration_minutes,
        starts_at=sa,
        ends_at=ea,
        shareable_url=shareable_url,
        whatsapp_share_url=whatsapp_share_url,
    )


@router.get("/coaching-exam/{slug}")
async def get_published_coaching_exam(slug: str, db: AsyncSession = Depends(get_db)):
    """Retrieves persisted coaching exam metadata and server-enforced schedule window by slug."""
    res = await db.execute(select(Exam).where(Exam.slug == slug))
    exam_row = res.scalar_one_or_none()
    if exam_row:
        proctor_cfg = {}
        if exam_row.proctor_config_json:
            try:
                proctor_cfg = json.loads(exam_row.proctor_config_json)
            except Exception:
                proctor_cfg = {}
        return {
            "id": exam_row.id,
            "slug": exam_row.slug,
            "coaching_name": exam_row.coaching_name,
            "exam_title": exam_row.title,
            "duration_minutes": exam_row.duration_minutes,
            "instructions": exam_row.instructions,
            "status": exam_row.status,
            "starts_at": exam_row.starts_at.isoformat() if exam_row.starts_at else None,
            "ends_at": exam_row.ends_at.isoformat() if exam_row.ends_at else None,
            "schedule_state": get_exam_schedule_state(exam_row),
            "proctor_config": proctor_cfg,
            "published_at": exam_row.created_at.isoformat() if exam_row.created_at else None,
        }
    data = published_coaching_exams.get(slug)
    if not data:
        raise HTTPException(status_code=404, detail="Coaching exam link not found or expired.")
    return data


async def _resolve_target_coaching_exam_id(
    db: AsyncSession,
    tenant_id: int | None,
    exam_id: int | None,
    latest_only: bool,
) -> int | None:
    if exam_id is not None:
        return int(exam_id)
    if not latest_only:
        return None
    ex_stmt = select(Exam.id).order_by(Exam.id.desc()).limit(1)
    if tenant_id is not None:
        ex_stmt = ex_stmt.where(Exam.institute_id == tenant_id)
    return (await db.execute(ex_stmt)).scalar_one_or_none()


@router.get("/admin/coaching-exams")
async def list_coaching_exams_for_filter(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
) -> list[dict[str, Any]]:
    """Lists generated exams for this institute (newest first) with joined candidate counts."""
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Exam).order_by(Exam.id.desc()).limit(50)
    if tenant_id is not None:
        stmt = stmt.where(Exam.institute_id == tenant_id)
    exams = (await db.execute(stmt)).scalars().all()
    if not exams:
        return []

    ex_ids = [e.id for e in exams]
    cnt_rows = (
        await db.execute(
            select(ExamSession.exam_id, func.count(ExamSession.id))
            .where(ExamSession.exam_id.in_(ex_ids))
            .group_by(ExamSession.exam_id)
        )
    ).all()
    cnt_map = {eid: int(cnt) for eid, cnt in cnt_rows if eid is not None}

    return [
        {
            "id": e.id,
            "slug": e.slug,
            "title": e.title,
            "coaching_name": e.coaching_name,
            "duration_minutes": e.duration_minutes,
            "candidate_count": cnt_map.get(e.id, 0),
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in exams
    ]


async def _build_coaching_submission_rows(
    db: AsyncSession,
    tenant_id: int | None = None,
    my_institute_name: str | None = None,
    exam_id: int | None = None,
    latest_only: bool = False,
) -> list[dict]:
    """Builds candidate submission summaries anchored on ExamSession so every tenant attempt appears."""
    target_exam_id = await _resolve_target_coaching_exam_id(db, tenant_id, exam_id, latest_only)
    my_inst_lower = my_institute_name.strip().lower() if my_institute_name else None

    # 1. Fetch ExamSessions FIRST (never drop sessions due to Student.institute_id collision across coachings)
    sess_stmt = select(ExamSession).order_by(ExamSession.start_time.desc(), ExamSession.id.desc())
    if target_exam_id is not None:
        sess_stmt = sess_stmt.where(ExamSession.exam_id == target_exam_id)
    if tenant_id is not None:
        if my_inst_lower:
            sess_stmt = sess_stmt.where(
                or_(
                    ExamSession.institute_id == tenant_id,
                    ExamSession.institute_id.is_(None),
                )
            )
        else:
            sess_stmt = sess_stmt.where(ExamSession.institute_id == tenant_id)
    sessions = (await db.execute(sess_stmt)).scalars().all()

    sess_student_ids = {s.student_id for s in sessions}
    student_stmt = select(Student).order_by(Student.id.desc())
    if tenant_id is not None:
        if sess_student_ids:
            student_stmt = student_stmt.where(
                or_(
                    Student.id.in_(list(sess_student_ids)),
                    Student.institute_id == tenant_id,
                    Student.institute_id.is_(None),
                )
            )
        else:
            student_stmt = student_stmt.where(
                or_(Student.institute_id == tenant_id, Student.institute_id.is_(None))
            )
    students = (await db.execute(student_stmt)).scalars().all()
    if not students and not sessions:
        return []

    student_by_id = {s.id: s for s in students}
    student_ids = list(student_by_id.keys())

    inst_questions_cache: dict[tuple[int | None, int | None], list[Question]] = {}
    default_scope_questions = await resolve_questions_for_scope(db, tenant_id, target_exam_id)
    inst_questions_cache[(tenant_id, target_exam_id)] = default_scope_questions

    all_responses = (
        await db.execute(select(Response).where(Response.student_id.in_(student_ids)))
    ).scalars().all()
    responses_by_student: dict[int, list[Response]] = {}
    resp_q_ids: set[int] = set()
    for resp in all_responses:
        responses_by_student.setdefault(resp.student_id, []).append(resp)
        resp_q_ids.add(resp.question_id)

    all_resp_q_map: dict[int, str] = {}
    if resp_q_ids:
        rq_rows = (
            await db.execute(select(Question.id, Question.correct_option).where(Question.id.in_(list(resp_q_ids))))
        ).all()
        all_resp_q_map = {int(qid): str(corr) for qid, corr in rq_rows}

    phone_rows = (
        await db.execute(
            select(ExamLog.student_id, ExamLog.session_id, func.count(ExamLog.id))
            .where(
                ExamLog.student_id.in_(student_ids),
                ExamLog.event_type.in_(
                    ["MOBILE_PHONE_DETECTED", "MOBILE_DEVICE_DETECTED", "SECONDARY_PHONE_CHEATING"]
                ),
            )
            .group_by(ExamLog.student_id, ExamLog.session_id)
        )
    ).all()
    phone_count_by_session: dict[int, int] = {}
    phone_count_by_student: dict[int, int] = {}
    for sid, sess_id, cnt in phone_rows:
        phone_count_by_student[sid] = phone_count_by_student.get(sid, 0) + int(cnt)
        if sess_id is not None:
            phone_count_by_session[sess_id] = phone_count_by_session.get(sess_id, 0) + int(cnt)

    exam_max_attempt_cache: dict[int, int | None] = {}
    exam_title_cache: dict[int, str] = {}
    exam_inst_cache: dict[int, int | None] = {}
    session_exam_ids = list({sess.exam_id for sess in sessions if sess and sess.exam_id})
    if target_exam_id and target_exam_id not in session_exam_ids:
        session_exam_ids.append(target_exam_id)
    if session_exam_ids:
        ex_rows = (
            await db.execute(select(Exam).where(Exam.id.in_(session_exam_ids)))
        ).scalars().all()
        for ex in ex_rows:
            exam_max_attempt_cache[ex.id] = _extract_max_attempt_questions(ex)
            exam_title_cache[ex.id] = ex.title
            exam_inst_cache[ex.id] = ex.institute_id

    rows: list[dict] = []
    my_inst_lower = my_institute_name.strip().lower() if my_institute_name else None

    # When filtering by an exam (or latest generated exam), iterate ONLY sessions that joined THAT exam
    if target_exam_id is not None or sessions:
        pairs_to_render: list[tuple[Student, ExamSession | None]] = []
        seen_students_with_sessions: set[int] = set()
        for sess in sessions:
            stu = student_by_id.get(sess.student_id)
            if not stu:
                continue
            seen_students_with_sessions.add(stu.id)
            pairs_to_render.append((stu, sess))

        if target_exam_id is None:
            for s in students:
                if s.id not in seen_students_with_sessions:
                    pairs_to_render.append((s, None))
    else:
        pairs_to_render = [(s, None) for s in students]

    for s, session in pairs_to_render:
        sess_exam_id = session.exam_id if session else target_exam_id
        exam_inst_id = exam_inst_cache.get(sess_exam_id) if sess_exam_id else None
        record_inst_id = (session.institute_id if session else None) or s.institute_id or exam_inst_id
        coaching_label = (session.location if session and session.location else "").strip()

        if tenant_id is not None:
            if record_inst_id is not None:
                if int(record_inst_id) != int(tenant_id):
                    continue
            elif my_inst_lower:
                if not coaching_label or (
                    my_inst_lower not in coaching_label.lower()
                    and coaching_label.lower() not in my_inst_lower
                ):
                    continue
            else:
                continue

        sess_exam_id = session.exam_id if session else target_exam_id
        scope_key = (record_inst_id if record_inst_id is not None else tenant_id, sess_exam_id)
        if scope_key not in inst_questions_cache:
            inst_questions_cache[scope_key] = await resolve_questions_for_scope(db, scope_key[0], scope_key[1])
        scoped_questions = inst_questions_cache[scope_key]
        q_map = {q.id: q.correct_option for q in scoped_questions}
        max_attempt = exam_max_attempt_cache.get(sess_exam_id) if sess_exam_id else None
        total_questions, _ = effective_paper_target(scoped_questions, max_attempt)

        raw_responses = responses_by_student.get(s.id, [])
        if session is not None:
            session_responses = [
                r for r in raw_responses
                if (r.session_id == session.id and (r.question_id in all_resp_q_map or not q_map or r.question_id in q_map))
                or (target_exam_id is None and r.session_id is None and (not q_map or r.question_id in q_map))
            ]
        else:
            session_responses = [r for r in raw_responses if not q_map or r.question_id in q_map]
        merged_q_map = {**all_resp_q_map, **q_map}
        answered = len(session_responses)
        correct = sum(1 for r in session_responses if merged_q_map.get(r.question_id) == r.selected_option)
        phone_count = (
            phone_count_by_session.get(session.id, 0)
            if session is not None and session.id in phone_count_by_session
            else (0 if target_exam_id is not None else phone_count_by_student.get(s.id, 0))
        )
        is_completed = (session is not None and session.end_time is not None) or answered > 0

        rows.append({
            "student": s,
            "session": session,
            "exam_id": sess_exam_id,
            "exam_title": exam_title_cache.get(sess_exam_id) if sess_exam_id else None,
            "total_questions": total_questions,
            "answered_count": answered,
            "correct_count": correct,
            "score_percentage": round((correct / total_questions * 100), 1) if total_questions > 0 else 0,
            "is_completed": is_completed,
            "phone_violations": phone_count,
        })
    return rows


@router.get("/admin/coaching-submissions")
async def list_coaching_submissions(
    exam_id: int | None = Query(default=None),
    latest_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
):
    """Lists candidate submissions for objective/coaching assessments with strict tenant and exam isolation."""
    tenant_id = require_tenant_institute_id(admin)
    my_institute = str(admin.get("institute_name") or "").strip() or None
    rows = await _build_coaching_submission_rows(
        db,
        tenant_id=tenant_id,
        my_institute_name=my_institute,
        exam_id=exam_id,
        latest_only=latest_only,
    )
    records = []

    for row in rows:
        s = row["student"]
        session = row["session"]
        coaching_label = (session.location if session and session.location else "Direct Online Portal")

        started_at = (
            session.start_time.isoformat()
            if session and session.start_time
            else (s.created_at.isoformat() if s.created_at else None)
        )
        submitted_at = session.end_time.isoformat() if session and session.end_time else None

        records.append({
            "student_id": s.id,
            "session_id": session.id if session else None,
            "exam_id": row.get("exam_id"),
            "exam_title": row.get("exam_title") or coaching_label,
            "name": s.name,
            "roll_no": s.roll_no or "N/A",
            "email": s.email,
            "coaching_name": coaching_label,
            "total_questions": row["total_questions"],
            "answered_count": row["answered_count"],
            "correct_count": row["correct_count"],
            "score_percentage": row["score_percentage"],
            "status": "Completed" if row["is_completed"] else "In Progress",
            "phone_violations": row["phone_violations"],
            "started_at": started_at,
            "submitted_at": submitted_at,
        })

    return records


@router.get("/admin/export-coaching-results")
async def export_coaching_results(
    exam_id: int | None = Query(default=None),
    latest_only: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_teacher),
):
    """Exports tenant-scoped (and optional exam-scoped) candidate results as an in-memory Excel report."""
    tenant_id = require_tenant_institute_id(admin)
    my_institute = str(admin.get("institute_name") or "").strip() or None
    rows = await _build_coaching_submission_rows(
        db,
        tenant_id=tenant_id,
        my_institute_name=my_institute,
        exam_id=exam_id,
        latest_only=latest_only,
    )
    records = []

    for row in rows:
        s = row["student"]
        session = row["session"]
        coaching_label = session.location if session and session.location else "Coaching Portal"

        phone_count = row["phone_violations"]
        is_completed = row["is_completed"]

        started_at = (
            session.start_time.strftime("%Y-%m-%d %H:%M:%S")
            if session and session.start_time
            else (s.created_at.strftime("%Y-%m-%d %H:%M:%S") if s.created_at else "")
        )
        submitted_at = (
            session.end_time.strftime("%Y-%m-%d %H:%M:%S")
            if session and session.end_time
            else (started_at if is_completed else "")
        )

        records.append({
            "Roll Number": s.roll_no or "N/A",
            "Student Name": s.name,
            "Email / Contact": s.email,
            "Exam Title": row.get("exam_title") or coaching_label,
            "Coaching / Batch": coaching_label,
            "Total Questions": row["total_questions"],
            "Questions Answered": row["answered_count"],
            "Correct Answers (Score)": row["correct_count"],
            "Score Percentage (%)": row["score_percentage"],
            "Exam Status": "Completed" if is_completed else "In Progress",
            "Secondary Mobile Phone Detected": f"YES ({phone_count} alerts)" if phone_count > 0 else "NO (Clean)",
            "Exam Start Time": started_at,
            "Exam Submission Time": submitted_at,
        })

    _illegal_xml_re = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

    def _safe_cell(val: Any) -> Any:
        return _illegal_xml_re.sub("", val) if isinstance(val, str) else val

    columns = [
        "Roll Number",
        "Student Name",
        "Email / Contact",
        "Exam Title",
        "Coaching / Batch",
        "Total Questions",
        "Questions Answered",
        "Correct Answers (Score)",
        "Score Percentage (%)",
        "Exam Status",
        "Secondary Mobile Phone Detected",
        "Exam Start Time",
        "Exam Submission Time",
    ]
    safe_records = [{k: _safe_cell(v) for k, v in rec.items()} for rec in records]
    df = pd.DataFrame(safe_records, columns=columns)
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Candidate Results")
    out.seek(0)

    filename = f"ExamGuard_Candidate_Results_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.xlsx"
    return FastApiResponse(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


def _serialize_student_exam(
    ex: Exam,
    now_utc: datetime | None = None,
    completed_exam_ids: set[int] | None = None,
) -> dict[str, Any]:
    proctor_cfg = {}
    if ex.proctor_config_json:
        try:
            proctor_cfg = json.loads(ex.proctor_config_json)
        except Exception:
            proctor_cfg = {}
    sched = get_exam_schedule_state(ex, now_utc=now_utc)
    sched_state = sched.get("state") or "OPEN"
    is_time_over = (str(ex.status or "").upper() == "ENDED") or (sched_state == "ENDED")
    is_attempted = bool(completed_exam_ids and ex.id in completed_exam_ids)
    if is_attempted:
        display_status = "COMPLETED"
    elif is_time_over:
        display_status = "TIME_OVER"
    elif sched_state == "NOT_STARTED":
        display_status = "UPCOMING"
    else:
        display_status = "LIVE"
    return {
        "id": ex.id,
        "slug": ex.slug,
        "title": ex.title,
        "coaching_name": ex.coaching_name,
        "exam_mode": ex.exam_mode,
        "exam_type": ex.exam_type,
        "duration_minutes": ex.duration_minutes,
        "passing_marks": ex.passing_marks,
        "negative_marking": ex.negative_marking,
        "max_attempts": ex.max_attempts,
        "status": ex.status,
        "schedule_state": sched_state,
        "is_time_over": is_time_over,
        "attempted": is_attempted,
        "display_status": display_status,
        "results_published": True,
        "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
        "ends_at": ex.ends_at.isoformat() if ex.ends_at else None,
        "instructions": ex.instructions,
        "proctor_config": proctor_cfg,
    }


async def _student_can_access_exam(db: AsyncSession, student: Student, ex: Exam) -> bool:
    if ex.enrollment_mode != "ASSIGNED_ONLY":
        return True
    assigns = (
        await db.execute(select(ExamAssignment).where(ExamAssignment.exam_id == ex.id))
    ).scalars().all()
    for a in assigns:
        if a.student_id == student.id:
            return True
        if a.batch_id is not None and student.batch_id == a.batch_id:
            return True
    if ex.batch_id is not None and student.batch_id == ex.batch_id:
        return True
    if ex.course_id is not None and student.course_id == ex.course_id:
        return True
    return False


def _session_has_student_responses(
    sess: ExamSession,
    resp_rows: list[tuple[Response, Question]],
) -> bool:
    for r, q in resp_rows:
        if r.session_id is not None:
            if r.session_id == sess.id:
                return True
        elif sess.exam_id is None or q.exam_id is None or q.exam_id == sess.exam_id:
            return True
    return False


def _is_session_gradable(
    sess: ExamSession,
    ex: Exam | None,
    sess_has_responses: bool,
    now_utc: datetime,
) -> bool:
    if sess.end_time is not None:
        return True
    if not sess_has_responses:
        return False
    if ex is None or str(ex.status or "").upper() == "ENDED":
        return True
    if get_exam_schedule_state(ex, now_utc=now_utc).get("state") == "ENDED":
        return True
    if sess.start_time is not None:
        st = sess.start_time if sess.start_time.tzinfo else sess.start_time.replace(tzinfo=timezone.utc)
        duration_s = max(60, int(ex.duration_minutes or 60) * 60)
        if (now_utc - st).total_seconds() >= duration_s + 120:
            return True
    return False


@router.get("/student/portal-summary")
async def get_student_portal_summary(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    """Returns tenant-scoped profile, categorized exam tabs, and completed sessions for Student Portal."""
    from app.api.auth import institute_shared_student_email

    student_id = int(subject["student_id"])
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found.")

    inst_id = student.institute_id or get_subject_institute_id(subject)
    institute_name = str(subject.get("coaching_name") or "").strip() or None
    shared_student_email: str | None = None
    if inst_id is not None:
        inst = await db.get(Institute, int(inst_id))
        if inst:
            if not institute_name:
                institute_name = inst.name
            shared_student_email = institute_shared_student_email(inst)

    exam_stmt = select(Exam).where(Exam.status != "CANCELLED").order_by(Exam.id.desc())
    if inst_id is not None:
        exam_stmt = exam_stmt.where(Exam.institute_id == int(inst_id))
    all_exams = (await db.execute(exam_stmt)).scalars().all()
    exam_by_id: dict[int, Exam] = {int(ex.id): ex for ex in all_exams}

    accessible_exams = [ex for ex in all_exams if await _student_can_access_exam(db, student, ex)]

    all_sessions = (
        await db.execute(
            select(ExamSession)
            .where(ExamSession.student_id == student_id)
            .order_by(ExamSession.start_time.desc())
        )
    ).scalars().all()

    resp_rows = (
        await db.execute(
            select(Response, Question)
            .join(Question, Question.id == Response.question_id)
            .where(Response.student_id == student_id)
        )
    ).all()

    now_utc = datetime.now(timezone.utc)
    gradable_sessions: list[ExamSession] = []
    ongoing_sessions: list[ExamSession] = []
    for s in all_sessions:
        ex_obj = exam_by_id.get(int(s.exam_id)) if s.exam_id else None
        if s.exam_id and ex_obj is None:
            ex_obj = await db.get(Exam, int(s.exam_id))
            if ex_obj:
                exam_by_id[int(ex_obj.id)] = ex_obj
        has_resps = _session_has_student_responses(s, resp_rows)
        if _is_session_gradable(s, ex_obj, has_resps, now_utc):
            gradable_sessions.append(s)
        else:
            ongoing_sessions.append(s)

    ongoing_exam_ids = {s.exam_id for s in ongoing_sessions if s.exam_id is not None}
    completed_exam_ids = {s.exam_id for s in gradable_sessions if s.exam_id is not None}

    exams_upcoming: list[dict[str, Any]] = []
    exams_available: list[dict[str, Any]] = []
    exams_ongoing: list[dict[str, Any]] = []
    exams_completed: list[dict[str, Any]] = []

    for ex in accessible_exams:
        sched_state = get_exam_schedule_state(ex, now_utc=now_utc).get("state")
        serialized = _serialize_student_exam(ex, now_utc=now_utc, completed_exam_ids=completed_exam_ids)
        is_ended_or_over = (ex.status == "ENDED") or (sched_state == "ENDED")
        if (ex.id in ongoing_exam_ids) and not is_ended_or_over:
            exams_ongoing.append(serialized)
        if is_ended_or_over or (ex.id in completed_exam_ids):
            exams_completed.append(serialized)
        elif ex.status != "DRAFT" and sched_state == "NOT_STARTED":
            exams_upcoming.append(serialized)
        elif sched_state == "OPEN" and not (
            ex.id in completed_exam_ids and int(ex.max_attempts or 1) <= 1
        ):
            exams_available.append(serialized)

    completed_summary = []
    for s in gradable_sessions:
        ex_obj = exam_by_id.get(int(s.exam_id)) if s.exam_id else None
        res = await compute_session_mcq_result(
            db, s, ex_obj, prefetched_resp_rows=resp_rows
        )
        res["location"] = s.location
        res["score_percentage"] = res.get("percentage")
        completed_summary.append(res)

    return {
        "student": {
            "id": student.id,
            "name": student.name,
            "roll_no": student.roll_no,
            "email": student.email,
            "phone": student.phone,
            "course_id": student.course_id,
            "batch_id": student.batch_id,
            "shared_student_email": shared_student_email,
        },
        "institute_id": inst_id,
        "institute_name": institute_name,
        "shared_student_email": shared_student_email,
        "server_time": now_utc.isoformat(),
        "available_exams": exams_available,
        "exams_upcoming": exams_upcoming,
        "exams_available": exams_available,
        "exams_ongoing": exams_ongoing,
        "exams_past": exams_completed,
        "exams_completed": exams_completed,
        "completed_sessions": completed_summary,
    }


@router.post("/student/exams/{exam_id}/start")
async def start_student_exam_session(
    exam_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    student_id = int(subject["student_id"])
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found.")

    exam = await db.get(Exam, exam_id)
    if not exam or (student.institute_id is not None and exam.institute_id != student.institute_id):
        raise HTTPException(status_code=404, detail="Examination not found for your institute.")
    if not await _student_can_access_exam(db, student, exam):
        raise HTTPException(status_code=403, detail="You are not assigned to this examination.")

    proctor_cfg: dict[str, Any] = {}
    if exam.proctor_config_json:
        try:
            proctor_cfg = json.loads(exam.proctor_config_json)
        except Exception:
            proctor_cfg = {}
    enforce_exam_device_and_browser_policy(request, proctor_cfg)
    enforce_exam_schedule_window(exam)

    existing_exam_sessions = (
        await db.execute(
            select(ExamSession)
            .where(
                ExamSession.student_id == student.id,
                ExamSession.exam_id == exam.id,
            )
            .order_by(ExamSession.start_time.desc())
        )
    ).scalars().all()
    for ex_s in existing_exam_sessions:
        _assert_session_unlocked(ex_s)

    now_utc = datetime.now(timezone.utc)
    active_sess = next((s for s in existing_exam_sessions if s.end_time is None), None)
    if active_sess and active_sess.start_time is not None:
        st = (
            active_sess.start_time
            if active_sess.start_time.tzinfo
            else active_sess.start_time.replace(tzinfo=timezone.utc)
        )
        max_secs = max(60, int(exam.duration_minutes or 60) * 60) + int(
            getattr(settings, "AUTO_SUBMIT_GRACE_SECONDS", 60) or 60
        )
        if (now_utc - st).total_seconds() > max_secs:
            active_sess.end_time = now_utc
            await db.commit()
            active_sess = None

    if not active_sess:
        completed_cnt = (
            await db.execute(
                select(func.count(ExamSession.id)).where(
                    ExamSession.student_id == student.id,
                    ExamSession.exam_id == exam.id,
                    ExamSession.end_time.is_not(None),
                )
            )
        ).scalar_one()
        if int(completed_cnt or 0) >= exam.max_attempts:
            raise HTTPException(
                status_code=409,
                detail=f"Maximum attempts ({exam.max_attempts}) exhausted for this exam.",
            )
        credit_inst_id = exam.institute_id if exam.institute_id is not None else student.institute_id
        consumed = await consume_institute_credit_atomic(db, credit_inst_id)
        active_sess = ExamSession(
            institute_id=exam.institute_id,
            exam_id=exam.id,
            student_id=student.id,
            ip_address="portal-launch",
            location=exam.coaching_name,
            credit_consumed=consumed,
        )
        db.add(active_sess)
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await db.refresh(active_sess)

    token = create_access_token(
        {
            "sub": student.roll_no,
            "role": "student",
            "student_id": student.id,
            "institute_id": exam.institute_id,
            "exam_id": exam.id,
            "duration_minutes": exam.duration_minutes,
            "roll_no": student.roll_no,
            "session_id": active_sess.id,
            "candidate_name": student.name,
            "coaching_name": exam.coaching_name,
        }
    )
    proctor_cfg = {}
    if exam.proctor_config_json:
        try:
            proctor_cfg = json.loads(exam.proctor_config_json)
        except Exception:
            proctor_cfg = {}

    import urllib.parse

    launch_page = "exam.html" if exam.exam_mode == "CODING" else "mcq-exam.html"
    q_parts = {
        "exam_id": exam.slug,
        "exam": exam.title,
        "coaching": exam.coaching_name,
        "duration": str(exam.duration_minutes),
    }
    if proctor_cfg.get("strict_safe_browser") and proctor_cfg.get("block_mobile"):
        q_parts["strict_mode"] = "1"
    else:
        if proctor_cfg.get("strict_safe_browser"):
            q_parts["strict_seb"] = "1"
        if proctor_cfg.get("block_mobile"):
            q_parts["block_mobile"] = "1"
    return {
        "access_token": token,
        "session_id": active_sess.id,
        "exam_id": exam.id,
        "slug": exam.slug,
        "exam_mode": exam.exam_mode,
        "duration_minutes": exam.duration_minutes,
        "proctor_config": proctor_cfg,
        "launch_url": f"{launch_page}?{urllib.parse.urlencode(q_parts)}",
    }


@router.get("/student/results")
async def get_student_results(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> list[dict[str, Any]]:
    student_id = int(subject["student_id"])
    rows = (
        await db.execute(
            select(ExamSession, Exam)
            .outerjoin(Exam, Exam.id == ExamSession.exam_id)
            .where(ExamSession.student_id == student_id)
        )
    ).all()

    resp_rows = (
        await db.execute(
            select(Response, Question)
            .join(Question, Question.id == Response.question_id)
            .where(Response.student_id == student_id)
        )
    ).all()

    now_utc = datetime.now(timezone.utc)
    gradable_rows = [
        (sess, ex)
        for sess, ex in rows
        if _is_session_gradable(
            sess, ex, _session_has_student_responses(sess, resp_rows), now_utc
        )
    ]
    gradable_rows.sort(
        key=lambda pair: (
            (pair[0].end_time or pair[0].start_time).replace(tzinfo=timezone.utc)
            if (pair[0].end_time or pair[0].start_time)
            and (pair[0].end_time or pair[0].start_time).tzinfo is None
            else (pair[0].end_time or pair[0].start_time or now_utc)
        ),
        reverse=True,
    )

    out = []
    for sess, ex in gradable_rows:
        out.append(
            await compute_session_mcq_result(
                db, sess, ex, prefetched_resp_rows=resp_rows
            )
        )
    return out


@router.get("/student/performance")
async def get_student_performance(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    student_id = int(subject["student_id"])
    resp_rows = (
        await db.execute(
            select(Response, Question)
            .join(Question, Question.id == Response.question_id)
            .where(Response.student_id == student_id)
        )
    ).all()

    topic_map: dict[str, dict[str, int]] = {}
    correct_total = 0
    for resp, q in resp_rows:
        tname = q.topic or q.subject_name or "General"
        bucket = topic_map.setdefault(tname, {"attempts": 0, "correct": 0})
        bucket["attempts"] += 1
        if resp.selected_option == q.correct_option:
            bucket["correct"] += 1
            correct_total += 1

    topics = [
        {
            "topic": t,
            "attempts": st["attempts"],
            "correct": st["correct"],
            "accuracy_pct": round((st["correct"] / st["attempts"]) * 100.0, 1) if st["attempts"] else 0.0,
        }
        for t, st in topic_map.items()
    ]
    topics.sort(key=lambda x: x["accuracy_pct"])
    overall_acc = round((correct_total / len(resp_rows)) * 100.0, 1) if resp_rows else 0.0
    return {
        "total_answered": len(resp_rows),
        "total_correct": correct_total,
        "overall_accuracy_pct": overall_acc,
        "weak_topics": [t for t in topics if t["accuracy_pct"] < 60.0],
        "strong_topics": [t for t in topics if t["accuracy_pct"] >= 60.0],
        "topics": topics,
    }





