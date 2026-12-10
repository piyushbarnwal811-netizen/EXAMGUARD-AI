from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import require_parent, require_tenant_institute_id, require_user_id
from app.db.models import (
    Announcement,
    Exam,
    ExamSession,
    InstituteSettings,
    ParentStudentLink,
    Question,
    Response,
    Student,
)
from app.db.session import get_db

router = APIRouter(prefix="/parent", tags=["parent"])


async def _ensure_parent_portal_enabled(db: AsyncSession, institute_id: int) -> None:
    iset = (
        await db.execute(select(InstituteSettings).where(InstituteSettings.institute_id == institute_id))
    ).scalar_one_or_none()
    if not iset or not iset.enable_parent_portal:
        raise HTTPException(
            status_code=403,
            detail="Parent Portal is disabled for this institute.",
        )


@router.get("/dashboard")
async def get_parent_dashboard(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_parent),
) -> dict[str, Any]:
    inst_id = require_tenant_institute_id(subject)
    assert inst_id is not None
    await _ensure_parent_portal_enabled(db, inst_id)
    user_id = require_user_id(subject)

    links = (
        await db.execute(
            select(ParentStudentLink, Student)
            .join(Student, Student.id == ParentStudentLink.student_id)
            .where(
                ParentStudentLink.institute_id == inst_id,
                ParentStudentLink.parent_user_id == user_id,
                ParentStudentLink.is_verified.is_(True),
            )
        )
    ).all()
    children = [
        {
            "student_id": st.id,
            "name": st.name,
            "roll_no": st.roll_no,
            "email": st.email,
            "relationship": link.relationship_label,
            "status": st.status,
        }
        for link, st in links
    ]
    announcements = (
        await db.execute(
            select(Announcement)
            .where(
                Announcement.institute_id == inst_id,
                Announcement.is_active.is_(True),
                Announcement.target_role.in_(["ALL", "PARENT"]),
            )
            .order_by(Announcement.created_at.desc())
            .limit(10)
        )
    ).scalars().all()
    return {
        "children": children,
        "announcements": [
            {
                "id": a.id,
                "title": a.title,
                "message": a.message,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in announcements
        ],
    }


@router.get("/children/{student_id}/progress")
async def get_linked_child_progress(
    student_id: int,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_parent),
) -> dict[str, Any]:
    inst_id = require_tenant_institute_id(subject)
    assert inst_id is not None
    await _ensure_parent_portal_enabled(db, inst_id)
    user_id = require_user_id(subject)

    link = (
        await db.execute(
            select(ParentStudentLink).where(
                ParentStudentLink.institute_id == inst_id,
                ParentStudentLink.parent_user_id == user_id,
                ParentStudentLink.student_id == student_id,
                ParentStudentLink.is_verified.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(
            status_code=403,
            detail="Access denied: you can only view verified linked student records.",
        )

    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found.")

    upcoming_exams = (
        await db.execute(
            select(Exam)
            .where(Exam.institute_id == inst_id, Exam.status.in_(["SCHEDULED", "LIVE"]))
            .order_by(Exam.starts_at.asc())
        )
    ).scalars().all()

    sessions = (
        await db.execute(
            select(ExamSession, Exam)
            .outerjoin(Exam, Exam.id == ExamSession.exam_id)
            .where(ExamSession.student_id == student_id, ExamSession.institute_id == inst_id)
            .order_by(ExamSession.start_time.desc())
        )
    ).all()

    published_results = []
    for sess, ex in sessions:
        if ex and not ex.results_published:
            continue
        from app.api.exam import _extract_max_attempt_questions, effective_paper_target, resolve_questions_for_scope

        paper_questions = await resolve_questions_for_scope(db, sess.institute_id, sess.exam_id)
        max_att = _extract_max_attempt_questions(ex)
        res_rows = (
            await db.execute(
                select(Response, Question)
                .join(Question, Question.id == Response.question_id)
                .where(
                    Response.student_id == student_id,
                    (Response.session_id == sess.id) | (Response.session_id.is_(None)),
                )
            )
        ).all()
        paper_ids = {q.id for q in paper_questions}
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
        published_results.append(
            {
                "session_id": sess.id,
                "exam_title": ex.title if ex else (sess.location or "Assessment"),
                "status": sess.status,
                "score": round(float(score), 2),
                "max_marks": round(float(max_marks), 2),
                "submitted_at": sess.end_time.isoformat() if sess.end_time else None,
            }
        )

    return {
        "student": {
            "id": student.id,
            "name": student.name,
            "roll_no": student.roll_no,
            "status": student.status,
        },
        "upcoming_exams": [
            {
                "id": ex.id,
                "title": ex.title,
                "status": ex.status,
                "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
            }
            for ex in upcoming_exams
        ],
        "published_results": published_results,
    }
