from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response as FastApiResponse, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    ADMIN_ROLES,
    require_teacher,
    require_tenant_institute_id,
    require_user_id,
    validate_exam_schedule_bounds,
)
from app.db.models import (
    Batch,
    Course,
    Exam,
    ExamAssignment,
    ExamSession,
    Institute,
    InstituteSettings,
    Question,
    Response,
    Student,
    Subject,
    TeacherAssignment,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.notification_service import create_notification

router = APIRouter(prefix="/teacher", tags=["teacher"])


class TeacherQuestionPayload(BaseModel):
    question_text: str = Field(..., min_length=2)
    option_a: str = Field(..., min_length=1, max_length=255)
    option_b: str = Field(..., min_length=1, max_length=255)
    option_c: str = Field(..., min_length=1, max_length=255)
    option_d: str = Field(..., min_length=1, max_length=255)
    correct_option: str = Field(..., pattern=r"^[A-Da-d]$")
    subject_name: str | None = Field(default=None, max_length=120)
    topic: str | None = Field(default=None, max_length=150)
    difficulty: str = Field(default="Medium", max_length=20)
    marks: float = Field(default=1.0, ge=0.0)
    negative_marks: float = Field(default=0.0, ge=0.0)
    explanation: str | None = None
    exam_id: int | None = None
    tags: list[str] = Field(default_factory=list)


class TeacherExamCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    exam_mode: str = Field(default="MCQ", pattern=r"^(MCQ|CODING|MIXED)$")
    exam_type: str = Field(default="SCHEDULED", pattern=r"^(SCHEDULED|PRACTICE|MOCK)$")
    course_id: int | None = None
    subject_id: int | None = None
    batch_id: int | None = None
    duration_minutes: int = Field(default=60, ge=1, le=600)
    passing_marks: float = Field(default=0.0, ge=0.0)
    negative_marking: float = Field(default=0.0, ge=0.0)
    randomize_questions: bool = False
    randomize_options: bool = False
    proctor_config: dict[str, bool] = Field(
        default_factory=lambda: {
            "webcam": True,
            "fullscreen": True,
            "tab_switch": True,
            "strict_safe_browser": False,
            "block_mobile": False,
        }
    )
    instructions: str | None = None
    status: str = Field(default="DRAFT", pattern=r"^(DRAFT|SCHEDULED|LIVE|ENDED)$")
    starts_at: datetime | None = None
    ends_at: datetime | None = None


class ManualEvaluateRequest(BaseModel):
    marks_delta: float | None = None
    override_marks_by_response_id: dict[int, float] = Field(default_factory=dict)
    feedback: str = Field(..., min_length=1, max_length=2000)


async def _teacher_scope(
    db: AsyncSession, subject: dict[str, Any]
) -> tuple[int, int | None, set[int], set[int], set[int], bool]:
    """
    Returns (institute_id, user_id, course_ids, subject_ids, batch_ids, is_inst_admin).
    For strict role='teacher', restricts strictly to TeacherAssignment rows.
    """
    inst_id = require_tenant_institute_id(subject)
    if inst_id is None:
        inst = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
        inst_id = inst.id if inst else 1
    role = str(subject.get("role") or "")
    if role in ADMIN_ROLES:
        return inst_id, subject.get("user_id"), set(), set(), set(), True

    user_id = require_user_id(subject)
    assigns = (
        await db.execute(
            select(TeacherAssignment).where(
                TeacherAssignment.institute_id == inst_id,
                TeacherAssignment.user_id == user_id,
            )
        )
    ).scalars().all()
    course_ids = {a.course_id for a in assigns if a.course_id is not None}
    subject_ids = {a.subject_id for a in assigns if a.subject_id is not None}
    batch_ids = {a.batch_id for a in assigns if a.batch_id is not None}
    return inst_id, user_id, course_ids, subject_ids, batch_ids, False


def _filter_assigned_student_clause(course_ids: set[int], batch_ids: set[int], is_admin: bool):
    if is_admin:
        return True
    if batch_ids:
        return Student.batch_id.in_(batch_ids)
    if course_ids:
        return Student.course_id.in_(course_ids)
    return Student.id == -1


@router.get("/dashboard")
async def get_teacher_dashboard(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)

    stu_stmt = select(func.count(Student.id)).where(
        Student.institute_id == inst_id,
        Student.deleted_at.is_(None),
        _filter_assigned_student_clause(course_ids, batch_ids, is_admin),
    )
    total_students = (await db.execute(stu_stmt)).scalar_one()

    exam_stmt = select(Exam).where(Exam.institute_id == inst_id)
    if not is_admin:
        clauses = [Exam.teacher_user_id == user_id, Exam.created_by_user_id == user_id]
        if batch_ids:
            clauses.append(Exam.batch_id.in_(batch_ids))
        if subject_ids:
            clauses.append(Exam.subject_id.in_(subject_ids))
        exam_stmt = exam_stmt.where(or_(*clauses))
    exams = (await db.execute(exam_stmt.order_by(Exam.id.desc()))).scalars().all()
    exam_ids = [e.id for e in exams]

    q_count_stmt = select(func.count(Question.id)).where(Question.institute_id == inst_id)
    if not is_admin and user_id is not None:
        q_count_stmt = q_count_stmt.where(Question.created_by_user_id == user_id)
    questions_count = (await db.execute(q_count_stmt)).scalar_one()

    pending_eval = 0
    avg_score = None
    if exam_ids:
        sessions = (
            await db.execute(
                select(ExamSession).where(ExamSession.exam_id.in_(exam_ids))
            )
        ).scalars().all()
        pending_eval = sum(1 for s in sessions if s.end_time is not None and s.status == "SUBMITTED")
        stu_ids = [s.student_id for s in sessions]
        if stu_ids:
            res_rows = (
                await db.execute(
                    select(Response, Question.correct_option)
                    .join(Question, Question.id == Response.question_id)
                    .where(Response.student_id.in_(stu_ids))
                )
            ).all()
            if res_rows:
                correct = sum(1 for r, corr in res_rows if r.selected_option == corr)
                avg_score = round((correct / len(res_rows)) * 100.0, 1)

    return {
        "kpis": {
            "assigned_courses": len(course_ids),
            "assigned_subjects": len(subject_ids),
            "assigned_batches": len(batch_ids),
            "assigned_students": int(total_students or 0),
            "total_exams": len(exams),
            "active_exams": sum(1 for e in exams if e.status == "LIVE"),
            "questions_created": int(questions_count or 0),
            "pending_evaluations": pending_eval,
            "class_average_pct": avg_score,
        },
        "recent_exams": [
            {
                "id": e.id,
                "title": e.title,
                "status": e.status,
                "exam_mode": e.exam_mode,
                "exam_type": e.exam_type,
                "results_published": bool(e.results_published),
            }
            for e in exams[:8]
        ],
    }


@router.get("/my-classes")
async def get_teacher_classes(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)

    courses = (
        await db.execute(
            select(Course).where(
                Course.institute_id == inst_id,
                True if is_admin else Course.id.in_(course_ids or {-1}),
            )
        )
    ).scalars().all()
    subjects = (
        await db.execute(
            select(Subject).where(
                Subject.institute_id == inst_id,
                True if is_admin else Subject.id.in_(subject_ids or {-1}),
            )
        )
    ).scalars().all()
    batches = (
        await db.execute(
            select(Batch).where(
                Batch.institute_id == inst_id,
                True if is_admin else Batch.id.in_(batch_ids or {-1}),
            )
        )
    ).scalars().all()
    students = (
        await db.execute(
            select(Student)
            .where(
                Student.institute_id == inst_id,
                Student.deleted_at.is_(None),
                _filter_assigned_student_clause(course_ids, batch_ids, is_admin),
            )
            .order_by(Student.name.asc())
        )
    ).scalars().all()

    return {
        "courses": [{"id": c.id, "name": c.name, "code": c.code} for c in courses],
        "subjects": [{"id": s.id, "name": s.name, "code": s.code} for s in subjects],
        "batches": [{"id": b.id, "name": b.name, "timings": b.timings} for b in batches],
        "students": [
            {
                "id": st.id,
                "roll_no": st.roll_no,
                "name": st.name,
                "email": st.email,
                "batch_id": st.batch_id,
                "course_id": st.course_id,
                "status": st.status,
            }
            for st in students
        ],
    }


@router.get("/questions")
async def list_teacher_questions(
    search: str | None = Query(default=None),
    subject_name: str | None = Query(default=None),
    difficulty: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> list[dict[str, Any]]:
    inst_id, user_id, _, _, _, is_admin = await _teacher_scope(db, subject)
    stmt = select(Question).where(Question.institute_id == inst_id).order_by(Question.id.desc())
    if not is_admin and user_id is not None:
        stmt = stmt.where(Question.created_by_user_id == user_id)
    if subject_name:
        stmt = stmt.where(Question.subject_name == subject_name.strip())
    if difficulty:
        stmt = stmt.where(Question.difficulty == difficulty.strip())
    rows = (await db.execute(stmt)).scalars().all()
    if search:
        t = search.strip().lower()
        rows = [q for q in rows if t in q.question_text.lower() or (q.topic and t in q.topic.lower())]
    return [
        {
            "id": q.id,
            "exam_id": q.exam_id,
            "question_text": q.question_text,
            "option_a": q.option_a,
            "option_b": q.option_b,
            "option_c": q.option_c,
            "option_d": q.option_d,
            "correct_option": q.correct_option,
            "subject_name": q.subject_name,
            "topic": q.topic,
            "difficulty": q.difficulty,
            "marks": q.marks,
            "negative_marks": q.negative_marks,
            "explanation": q.explanation,
            "source": q.source,
            "review_status": q.review_status,
        }
        for q in rows
    ]


@router.post("/questions", status_code=status.HTTP_201_CREATED)
async def create_teacher_question(
    payload: TeacherQuestionPayload,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, _, _, _, _ = await _teacher_scope(db, subject)
    q = Question(
        institute_id=inst_id,
        exam_id=payload.exam_id,
        created_by_user_id=user_id,
        question_text=payload.question_text.strip(),
        option_a=payload.option_a.strip(),
        option_b=payload.option_b.strip(),
        option_c=payload.option_c.strip(),
        option_d=payload.option_d.strip(),
        correct_option=payload.correct_option.strip().upper(),
        subject_name=payload.subject_name.strip() if payload.subject_name else None,
        topic=payload.topic.strip() if payload.topic else None,
        difficulty=payload.difficulty.strip(),
        marks=payload.marks,
        negative_marks=payload.negative_marks,
        explanation=payload.explanation,
        tags_json=json.dumps(payload.tags) if payload.tags else None,
        source="MANUAL",
        review_status="APPROVED",
    )
    db.add(q)
    await db.commit()
    await db.refresh(q)
    return {"id": q.id, "question_text": q.question_text}


@router.put("/questions/{question_id}")
async def update_teacher_question(
    question_id: int,
    payload: TeacherQuestionPayload,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, _, _, _, is_admin = await _teacher_scope(db, subject)
    q = await db.get(Question, question_id)
    if not q or q.institute_id != inst_id or (not is_admin and q.created_by_user_id != user_id):
        raise HTTPException(status_code=403, detail="Not permitted to edit this question.")
    q.question_text = payload.question_text.strip()
    q.option_a = payload.option_a.strip()
    q.option_b = payload.option_b.strip()
    q.option_c = payload.option_c.strip()
    q.option_d = payload.option_d.strip()
    q.correct_option = payload.correct_option.strip().upper()
    q.subject_name = payload.subject_name
    q.topic = payload.topic
    q.difficulty = payload.difficulty
    q.marks = payload.marks
    q.negative_marks = payload.negative_marks
    q.explanation = payload.explanation
    await db.commit()
    return {"id": q.id, "updated": True}


@router.delete("/questions/{question_id}")
async def delete_teacher_question(
    question_id: int,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, _, _, _, is_admin = await _teacher_scope(db, subject)
    q = await db.get(Question, question_id)
    if not q or q.institute_id != inst_id or (not is_admin and q.created_by_user_id != user_id):
        raise HTTPException(status_code=403, detail="Not permitted to delete this question.")
    used = (await db.execute(select(Response.id).where(Response.question_id == q.id).limit(1))).first()
    if used:
        raise HTTPException(status_code=409, detail="Question is linked to submitted responses and cannot be deleted.")
    await db.delete(q)
    await db.commit()
    return {"deleted": True, "id": question_id}


@router.get("/exams")
async def list_teacher_exams(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> list[dict[str, Any]]:
    inst_id, user_id, _, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)
    stmt = select(Exam).where(Exam.institute_id == inst_id).order_by(Exam.id.desc())
    if not is_admin:
        clauses = [Exam.teacher_user_id == user_id, Exam.created_by_user_id == user_id]
        if batch_ids:
            clauses.append(Exam.batch_id.in_(batch_ids))
        if subject_ids:
            clauses.append(Exam.subject_id.in_(subject_ids))
        stmt = stmt.where(or_(*clauses))
    exams = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": ex.id,
            "slug": ex.slug,
            "title": ex.title,
            "exam_mode": ex.exam_mode,
            "exam_type": ex.exam_type,
            "course_id": ex.course_id,
            "subject_id": ex.subject_id,
            "batch_id": ex.batch_id,
            "duration_minutes": ex.duration_minutes,
            "passing_marks": ex.passing_marks,
            "negative_marking": ex.negative_marking,
            "proctor_config": json.loads(ex.proctor_config_json) if ex.proctor_config_json else {},
            "status": ex.status,
            "results_published": bool(ex.results_published),
            "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
            "ends_at": ex.ends_at.isoformat() if ex.ends_at else None,
        }
        for ex in exams
    ]


@router.post("/exams", status_code=status.HTTP_201_CREATED)
async def create_teacher_exam(
    payload: TeacherExamCreate,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)
    if not is_admin:
        if payload.batch_id is not None and batch_ids and payload.batch_id not in batch_ids:
            raise HTTPException(status_code=403, detail="You are not assigned to this batch.")
        if payload.course_id is not None and course_ids and payload.course_id not in course_ids:
            raise HTTPException(status_code=403, detail="You are not assigned to this course.")
        if payload.subject_id is not None and subject_ids and payload.subject_id not in subject_ids:
            raise HTTPException(status_code=403, detail="You are not assigned to this subject.")

    sa, ea = validate_exam_schedule_bounds(payload.starts_at, payload.ends_at)
    effective_status = (
        "SCHEDULED"
        if (sa and sa > datetime.now(timezone.utc) and payload.status == "LIVE")
        else payload.status
    )
    inst = await db.get(Institute, inst_id)
    slug_base = "".join(c.lower() if c.isalnum() else "-" for c in payload.title.strip()).strip("-")[:60] or "exam"
    slug = f"{slug_base}-{inst_id}-{int(datetime.now(timezone.utc).timestamp())}"
    exam = Exam(
        institute_id=inst_id,
        slug=slug,
        title=payload.title.strip(),
        coaching_name=inst.name if inst else "ExamGuard Institute",
        exam_mode=payload.exam_mode,
        exam_type=payload.exam_type,
        course_id=payload.course_id,
        subject_id=payload.subject_id,
        batch_id=payload.batch_id,
        teacher_user_id=user_id,
        created_by_user_id=user_id,
        duration_minutes=payload.duration_minutes,
        passing_marks=payload.passing_marks,
        negative_marking=payload.negative_marking,
        randomize_questions=payload.randomize_questions,
        randomize_options=payload.randomize_options,
        proctor_config_json=json.dumps(payload.proctor_config),
        instructions=payload.instructions,
        status=effective_status,
        starts_at=sa,
        ends_at=ea,
    )
    db.add(exam)
    await db.flush()
    if payload.batch_id is not None:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam.id, batch_id=payload.batch_id))
    await create_notification(
        db,
        institute_id=inst_id,
        target_role="STUDENT",
        title=f"Exam Scheduled: {exam.title}",
        message=f"Teacher created {exam.exam_mode} assessment '{exam.title}' ({exam.duration_minutes} min).",
        category="EXAM",
    )
    await db.commit()
    return {"id": exam.id, "slug": exam.slug, "title": exam.title, "status": exam.status}


@router.patch("/exams/{exam_id}/publish-results")
async def teacher_publish_exam_results(
    exam_id: int,
    publish: bool = True,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, _, _, _, is_admin = await _teacher_scope(db, subject)
    if not is_admin:
        iset = (
            await db.execute(select(InstituteSettings).where(InstituteSettings.institute_id == inst_id))
        ).scalar_one_or_none()
        if not iset or not iset.allow_teacher_result_publish:
            raise HTTPException(
                status_code=403,
                detail="Institute Admin has restricted result publication permissions.",
            )
    exam = await db.get(Exam, exam_id)
    if not exam or exam.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Exam not found.")
    if not is_admin and exam.teacher_user_id != user_id and exam.created_by_user_id != user_id:
        raise HTTPException(status_code=403, detail="Not permitted to publish results for this exam.")
    exam.results_published = publish
    await db.commit()
    return {"id": exam.id, "results_published": bool(exam.results_published)}


@router.get("/submissions")
async def list_teacher_submissions(
    exam_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> list[dict[str, Any]]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)
    exam_stmt = select(Exam.id, Exam.title).where(Exam.institute_id == inst_id)
    if not is_admin:
        clauses = [Exam.teacher_user_id == user_id, Exam.created_by_user_id == user_id]
        if batch_ids:
            clauses.append(Exam.batch_id.in_(batch_ids))
        if subject_ids:
            clauses.append(Exam.subject_id.in_(subject_ids))
        exam_stmt = exam_stmt.where(or_(*clauses))
    if exam_id is not None:
        exam_stmt = exam_stmt.where(Exam.id == exam_id)
    allowed_exams = dict((await db.execute(exam_stmt)).all())
    if not allowed_exams:
        return []

    sess_rows = (
        await db.execute(
            select(ExamSession, Student)
            .join(Student, Student.id == ExamSession.student_id)
            .where(
                ExamSession.institute_id == inst_id,
                ExamSession.exam_id.in_(list(allowed_exams.keys())),
                _filter_assigned_student_clause(course_ids, batch_ids, is_admin),
            )
            .order_by(ExamSession.start_time.desc())
        )
    ).all()

    from app.api.exam import _extract_max_attempt_questions, effective_paper_target, resolve_questions_for_scope

    out = []
    for sess, stu in sess_rows:
        paper_questions = await resolve_questions_for_scope(db, sess.institute_id, sess.exam_id)
        ex_obj = await db.get(Exam, int(sess.exam_id)) if sess.exam_id else None
        max_att = _extract_max_attempt_questions(ex_obj)
        paper_ids = {q.id for q in paper_questions}
        res_rows = (
            await db.execute(
                select(Response, Question)
                .join(Question, Question.id == Response.question_id)
                .where(
                    Response.student_id == stu.id,
                    (Response.session_id == sess.id) | (Response.session_id.is_(None)),
                )
            )
        ).all()
        if paper_ids:
            res_rows = [(r, q) for r, q in res_rows if q.id in paper_ids or r.session_id == sess.id]
        score = sum(
            (r.marks_awarded if r.marks_awarded is not None else (q.marks if r.selected_option == q.correct_option else -q.negative_marks))
            for r, q in res_rows
        )
        _, target_max_m = effective_paper_target(paper_questions, max_att)
        max_marks = (
            target_max_m
            if target_max_m > 0
            else sum(float(q.marks) for _, q in res_rows)
        )
        out.append(
            {
                "session_id": sess.id,
                "exam_id": sess.exam_id,
                "exam_title": allowed_exams.get(sess.exam_id, "Exam"),
                "student_id": stu.id,
                "roll_no": stu.roll_no,
                "student_name": stu.name,
                "status": sess.status,
                "score": round(float(score), 2),
                "max_marks": round(float(max_marks), 2),
                "trust_score": round(float(sess.trust_score), 1),
                "submitted_at": sess.end_time.isoformat() if sess.end_time else None,
            }
        )
    return out


@router.post("/submissions/{session_id}/evaluate")
async def evaluate_submission(
    session_id: int,
    payload: ManualEvaluateRequest,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)
    sess = await db.get(ExamSession, session_id)
    if not sess or sess.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Submission session not found.")
    stu = await db.get(Student, sess.student_id)
    if not is_admin and stu:
        if batch_ids:
            if stu.batch_id not in batch_ids:
                raise HTTPException(status_code=403, detail="Student not in your assigned batches.")
        elif course_ids:
            if stu.course_id not in course_ids:
                raise HTTPException(status_code=403, detail="Student not in your assigned courses.")
        else:
            raise HTTPException(status_code=403, detail="No batch or course assigned to you.")

    for resp_id, new_marks in payload.override_marks_by_response_id.items():
        resp = await db.get(Response, resp_id)
        if resp and resp.student_id == sess.student_id:
            resp.marks_awarded = float(new_marks)

    sess.status = "EVALUATED"
    await create_notification(
        db,
        institute_id=inst_id,
        student_id=sess.student_id,
        title="Submission Evaluated",
        message=f"Teacher feedback: {payload.feedback}",
        category="RESULT",
    )
    await record_audit_log(
        db,
        action="TEACHER_MANUAL_EVALUATION",
        resource_type="exam_session",
        resource_id=sess.id,
        actor_user_id=user_id,
        actor_identifier=str(subject.get("sub") or "teacher"),
        actor_role="TEACHER",
        institute_id=inst_id,
        details={"feedback": payload.feedback, "marks_delta": payload.marks_delta},
        commit=True,
    )
    return {"session_id": sess.id, "status": sess.status}


@router.get("/analytics")
async def get_teacher_analytics(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
) -> dict[str, Any]:
    inst_id, user_id, course_ids, subject_ids, batch_ids, is_admin = await _teacher_scope(db, subject)
    stu_rows = (
        await db.execute(
            select(Student)
            .where(
                Student.institute_id == inst_id,
                Student.deleted_at.is_(None),
                _filter_assigned_student_clause(course_ids, batch_ids, is_admin),
            )
        )
    ).scalars().all()
    stu_ids = [s.id for s in stu_rows]
    topic_stats: dict[str, dict[str, int]] = {}
    if stu_ids:
        res_rows = (
            await db.execute(
                select(Response, Question)
                .join(Question, Question.id == Response.question_id)
                .where(Response.student_id.in_(stu_ids))
            )
        ).all()
        for resp, q in res_rows:
            tname = q.topic or q.subject_name or "General"
            bucket = topic_stats.setdefault(tname, {"attempts": 0, "correct": 0})
            bucket["attempts"] += 1
            if resp.selected_option == q.correct_option:
                bucket["correct"] += 1

    weak_topics = [
        {
            "topic": topic,
            "attempts": st["attempts"],
            "accuracy_pct": round((st["correct"] / st["attempts"]) * 100.0, 1) if st["attempts"] else 0.0,
        }
        for topic, st in topic_stats.items()
    ]
    weak_topics.sort(key=lambda x: x["accuracy_pct"])
    return {"total_assigned_students": len(stu_rows), "topic_performance": weak_topics}


@router.get("/analytics/export")
async def export_teacher_analytics(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_teacher),
):
    data = await get_teacher_analytics(db=db, subject=subject)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Topic", "Attempts", "Accuracy (%)"])
    for row in data["topic_performance"]:
        writer.writerow([row["topic"], row["attempts"], row["accuracy_pct"]])
    return FastApiResponse(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="teacher_topic_analytics.csv"'},
    )
