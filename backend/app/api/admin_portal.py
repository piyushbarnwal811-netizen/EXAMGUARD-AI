from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response as FastApiResponse, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.geofence import get_client_ip
from app.core.security import (
    hash_secret,
    require_admin,
    require_tenant_institute_id,
    validate_exam_schedule_bounds,
)


def _generate_pin(length: int = 6) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))
from app.db.models import (
    Batch,
    Course,
    Exam,
    ExamAssignment,
    ExamLog,
    ExamSession,
    Institute,
    InstituteMembership,
    InstituteSubscription,
    Invoice,
    ParentStudentLink,
    Question,
    Response,
    Student,
    Subject,
    SubscriptionPlan,
    SupportTicket,
    TeacherAssignment,
    User,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.credit_service import serialize_institute_credit_usage
from app.services.notification_service import create_notification

router = APIRouter(prefix="/admin", tags=["admin-portal"])
settings = get_settings()


async def _resolve_institute_id(db: AsyncSession, admin: dict[str, Any]) -> int:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is not None:
        return tenant_id
    inst = (
        await db.execute(select(Institute).where(func.lower(Institute.code) != "super-admin").limit(1))
    ).scalar_one_or_none()
    if inst:
        return inst.id
    fallback = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
    if not fallback:
        raise HTTPException(status_code=400, detail="No institute record available.")
    return fallback.id


class IndividualStudentCreate(BaseModel):
    roll_no: str = Field(..., min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=120)
    email: EmailStr
    phone: str | None = Field(default=None, max_length=30)
    course_id: int | None = None
    batch_id: int | None = None


class IndividualStudentUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=30)
    course_id: int | None = None
    batch_id: int | None = None
    status: str | None = Field(default=None, pattern=r"^(ACTIVE|INACTIVE|SUSPENDED)$")


class StaffUpdateRequest(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=30)
    role: str | None = Field(default=None, pattern=r"^(TEACHER|INVIGILATOR|INSTITUTE_ADMIN|PARENT)$")
    is_active: bool | None = None


class TeacherAssignmentCreate(BaseModel):
    user_id: int
    course_id: int | None = None
    subject_id: int | None = None
    batch_id: int | None = None


class ParentLinkCreate(BaseModel):
    parent_name: str = Field(..., min_length=2, max_length=120)
    parent_email: EmailStr
    parent_password: str = Field(..., min_length=6, max_length=128)
    student_id: int
    relationship_label: str = Field(default="PARENT", max_length=30)


class ExamManagePayload(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    exam_mode: str = Field(default="MCQ", pattern=r"^(MCQ|CODING|MIXED)$")
    exam_type: str = Field(default="SCHEDULED", pattern=r"^(SCHEDULED|PRACTICE|MOCK)$")
    course_id: int | None = None
    subject_id: int | None = None
    batch_id: int | None = None
    teacher_user_id: int | None = None
    duration_minutes: int = Field(default=60, ge=1, le=600)
    passing_marks: float = Field(default=0.0, ge=0.0)
    negative_marking: float = Field(default=0.0, ge=0.0)
    max_attempts: int = Field(default=1, ge=1, le=50)
    max_attempt_questions: int | None = Field(default=None, ge=1, le=5000)
    randomize_questions: bool = False
    randomize_options: bool = False
    proctor_config: dict[str, bool] = Field(
        default_factory=lambda: {
            "webcam": True,
            "fullscreen": True,
            "tab_switch": True,
            "multi_face": True,
            "phone_detection": True,
            "gaze_tracking": True,
            "strict_safe_browser": False,
            "block_mobile": False,
        }
    )
    instructions: str | None = None
    enrollment_mode: str = Field(default="OPEN_LINK", pattern=r"^(OPEN_LINK|ASSIGNED_ONLY)$")
    status: str = Field(default="SCHEDULED", pattern=r"^(DRAFT|SCHEDULED|LIVE|ENDED|CANCELLED)$")
    results_published: bool = True
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    batch_ids: list[int] = Field(default_factory=list)
    student_ids: list[int] = Field(default_factory=list)
    invigilator_user_ids: list[int] = Field(default_factory=list)


class ExamStatusUpdate(BaseModel):
    status: str = Field(..., pattern=r"^(DRAFT|SCHEDULED|LIVE|ENDED|CANCELLED)$")
    results_published: bool | None = None


class ExamAssignPayload(BaseModel):
    batch_ids: list[int] = Field(default_factory=list)
    student_ids: list[int] = Field(default_factory=list)
    invigilator_user_ids: list[int] = Field(default_factory=list)


class SupportTicketCreate(BaseModel):
    category: str = Field(default="SUPPORT", pattern=r"^(SUPPORT|BUG|FEATURE|COMPLAINT)$")
    priority: str = Field(default="MEDIUM", pattern=r"^(LOW|MEDIUM|HIGH|CRITICAL)$")
    subject: str = Field(..., min_length=3, max_length=200)
    description: str = Field(..., min_length=5, max_length=4000)


@router.get("/dashboard")
async def get_institute_dashboard(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    inst = await db.get(Institute, inst_id)

    total_students = (
        await db.execute(
            select(func.count(Student.id)).where(
                Student.institute_id == inst_id, Student.deleted_at.is_(None)
            )
        )
    ).scalar_one()
    total_teachers = (
        await db.execute(
            select(func.count(InstituteMembership.id)).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.role == "TEACHER",
                InstituteMembership.is_active.is_(True),
            )
        )
    ).scalar_one()
    total_invigilators = (
        await db.execute(
            select(func.count(InstituteMembership.id)).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.role == "INVIGILATOR",
                InstituteMembership.is_active.is_(True),
            )
        )
    ).scalar_one()

    exams = (
        await db.execute(
            select(Exam).where(Exam.institute_id == inst_id).order_by(Exam.id.desc())
        )
    ).scalars().all()
    sessions = (
        await db.execute(
            select(ExamSession, Student)
            .join(Student, Student.id == ExamSession.student_id)
            .where(ExamSession.institute_id == inst_id)
        )
    ).all()
    violations_count = (
        await db.execute(select(func.count(ExamLog.id)).where(ExamLog.institute_id == inst_id))
    ).scalar_one()

    from app.api.exam import _extract_max_attempt_questions, effective_paper_target, resolve_questions_for_scope

    # Compute student scores per session against the FULL exam paper (or max_attempt_questions target)
    stu_ids = list({s.student_id for s, _ in sessions})
    res_map: dict[int, list[tuple[Response, Question]]] = {}
    if stu_ids:
        all_resp = (
            await db.execute(
                select(Response, Question)
                .join(Question, Question.id == Response.question_id)
                .where(Response.student_id.in_(stu_ids))
            )
        ).all()
        for r, q in all_resp:
            res_map.setdefault(r.student_id, []).append((r, q))

    inst_default_paper = await resolve_questions_for_scope(db, inst_id, None)
    exam_paper_cache: dict[int, list[Question]] = {}
    exam_obj_map = {e.id: e for e in exams}

    student_scores: list[dict[str, Any]] = []
    exam_scores: dict[int, list[float]] = {}
    for sess, stu in sessions:
        if sess.exam_id:
            if sess.exam_id not in exam_paper_cache:
                exam_paper_cache[sess.exam_id] = await resolve_questions_for_scope(db, inst_id, sess.exam_id)
            paper = exam_paper_cache[sess.exam_id]
        else:
            paper = inst_default_paper
        paper_ids = {q.id for q in paper}

        raw_pairs = res_map.get(stu.id, [])
        pairs = [
            (r, q) for r, q in raw_pairs
            if (r.session_id == sess.id or r.session_id is None) and (not paper_ids or q.id in paper_ids)
        ]
        max_att = _extract_max_attempt_questions(exam_obj_map.get(sess.exam_id)) if sess.exam_id else None
        _, target_max_m = effective_paper_target(paper, max_att)
        max_m = target_max_m if target_max_m > 0 else sum(float(q.marks) for _, q in pairs)
        if pairs:
            earned = sum(
                (r.marks_awarded if r.marks_awarded is not None else (q.marks if r.selected_option == q.correct_option else -q.negative_marks))
                for r, q in pairs
            )
            pct = round((earned / max_m) * 100.0, 1) if max_m > 0 else 0.0
        else:
            pct = 0.0
        if sess.exam_id:
            exam_scores.setdefault(sess.exam_id, []).append(pct)
        student_scores.append(
            {
                "student_id": stu.id,
                "name": stu.name,
                "roll_no": stu.roll_no,
                "score_pct": pct,
                "trust_score": round(float(sess.trust_score), 1),
                "status": sess.status,
            }
        )

    all_pcts = [s["score_pct"] for s in student_scores if s["score_pct"] > 0]
    avg_score_pct = round(sum(all_pcts) / len(all_pcts), 1) if all_pcts else 0.0
    completed_cnt = sum(1 for sess, _ in sessions if sess.end_time is not None)
    completion_rate = round((completed_cnt / len(sessions)) * 100.0, 1) if sessions else 0.0

    top_performers = sorted(student_scores, key=lambda x: x["score_pct"], reverse=True)[:5]
    attention_needed = [s for s in student_scores if s["trust_score"] < 70.0 or s["score_pct"] < 40.0][:5]

    exam_perf_chart = [
        {
            "exam_title": ex.title,
            "avg_pct": round(sum(exam_scores[ex.id]) / len(exam_scores[ex.id]), 1) if exam_scores.get(ex.id) else 0.0,
            "attempts": len(exam_scores.get(ex.id, [])),
        }
        for ex in exams[:8]
    ]

    return {
        "institute": {
            "id": inst.id if inst else inst_id,
            "name": inst.name if inst else "Institute",
            "code": inst.code if inst else "",
            "max_students": inst.max_students if inst else 500,
            "max_teachers": inst.max_teachers if inst else 25,
            "max_exams": inst.max_exams if inst else 100,
        },
        "kpis": {
            "total_students": int(total_students or 0),
            "total_teachers": int(total_teachers or 0),
            "total_invigilators": int(total_invigilators or 0),
            "total_exams": len(exams),
            "active_exams": sum(1 for e in exams if e.status == "LIVE"),
            "upcoming_exams": sum(1 for e in exams if e.status in {"DRAFT", "SCHEDULED"}),
            "completed_exams": sum(1 for e in exams if e.status == "ENDED"),
            "total_attempts": len(sessions),
            "average_score_pct": avg_score_pct,
            "completion_rate_pct": completion_rate,
            "flagged_violations": int(violations_count or 0),
        },
        "charts": {
            "exam_performance": exam_perf_chart,
        },
        "top_performers": top_performers,
        "attention_needed": attention_needed,
        "credit_usage": (
            {
                **serialize_institute_credit_usage(inst),
                "shared_student_email": (
                    __import__("app.api.auth", fromlist=["institute_shared_student_email"])
                    .institute_shared_student_email(inst)
                ),
            }
            if inst
            else None
        ),
    }


@router.get("/usage")
async def get_own_institute_credit_usage(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    from app.api.auth import institute_shared_student_email

    inst_id = await _resolve_institute_id(db, admin)
    inst = await db.get(Institute, inst_id)
    if not inst:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institute not found.")
    data = serialize_institute_credit_usage(inst)
    data["shared_student_email"] = institute_shared_student_email(inst)
    return data


@router.post("/students", status_code=status.HTTP_201_CREATED)
async def create_individual_student(
    payload: IndividualStudentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    inst = await db.get(Institute, inst_id)
    current_count = (
        await db.execute(
            select(func.count(Student.id)).where(
                Student.institute_id == inst_id, Student.deleted_at.is_(None)
            )
        )
    ).scalar_one()
    if inst and current_count >= inst.max_students:
        raise HTTPException(
            status_code=403,
            detail=f"Institute student limit ({inst.max_students}) reached. Upgrade plan for additional seats.",
        )

    raw_pin = _generate_pin()
    student = Student(
        institute_id=inst_id,
        roll_no=payload.roll_no.strip().upper(),
        name=payload.name.strip(),
        email=str(payload.email).strip().lower(),
        phone=payload.phone.strip() if payload.phone else None,
        course_id=payload.course_id,
        batch_id=payload.batch_id,
        secret_pin=hash_secret(raw_pin),
        is_pin_used=False,
        status="ACTIVE",
    )
    db.add(student)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Roll number or email already exists.") from exc

    await record_audit_log(
        db,
        action="STUDENT_CREATED",
        resource_type="student",
        resource_id=student.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "admin"),
        actor_role=str(admin.get("role") or "admin"),
        institute_id=inst_id,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {
        "id": student.id,
        "roll_no": student.roll_no,
        "name": student.name,
        "email": student.email,
        "phone": student.phone,
        "course_id": student.course_id,
        "batch_id": student.batch_id,
        "generated_pin": raw_pin,
    }


@router.get("/students/{student_id}")
async def get_student_profile(
    student_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    student = await db.get(Student, student_id)
    if not student or student.institute_id != inst_id or student.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Student not found in your institute.")

    sessions = (
        await db.execute(
            select(ExamSession, Exam.title)
            .outerjoin(Exam, Exam.id == ExamSession.exam_id)
            .where(ExamSession.student_id == student.id)
            .order_by(ExamSession.start_time.desc())
        )
    ).all()
    logs_count = (
        await db.execute(select(func.count(ExamLog.id)).where(ExamLog.student_id == student.id))
    ).scalar_one()
    return {
        "id": student.id,
        "roll_no": student.roll_no,
        "name": student.name,
        "email": student.email,
        "phone": student.phone,
        "course_id": student.course_id,
        "batch_id": student.batch_id,
        "status": student.status,
        "is_pin_used": bool(student.is_pin_used),
        "violations_count": int(logs_count or 0),
        "sessions": [
            {
                "session_id": s.id,
                "exam_title": ex_title or s.location or "Assessment",
                "status": s.status,
                "trust_score": s.trust_score,
                "start_time": s.start_time.isoformat() if s.start_time else None,
                "end_time": s.end_time.isoformat() if s.end_time else None,
            }
            for s, ex_title in sessions
        ],
    }


@router.patch("/students/{student_id}")
async def update_individual_student(
    student_id: int,
    payload: IndividualStudentUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    student = await db.get(Student, student_id)
    if not student or student.institute_id != inst_id or student.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Student not found in your institute.")

    if payload.name is not None:
        student.name = payload.name.strip()
    if payload.email is not None:
        student.email = str(payload.email).strip().lower()
    if payload.phone is not None:
        student.phone = payload.phone.strip()
    if payload.course_id is not None:
        student.course_id = payload.course_id
    if payload.batch_id is not None:
        student.batch_id = payload.batch_id
    if payload.status is not None:
        student.status = payload.status
    await db.commit()
    return {"id": student.id, "name": student.name, "batch_id": student.batch_id, "status": student.status}


@router.post("/students/{student_id}/reset-pin")
async def reset_student_pin(
    student_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    student = await db.get(Student, student_id)
    if not student or student.institute_id != inst_id or student.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Student not found in your institute.")
    new_pin = _generate_pin()
    student.secret_pin = hash_secret(new_pin)
    student.is_pin_used = False
    await db.commit()
    return {"id": student.id, "roll_no": student.roll_no, "new_pin": new_pin}


@router.patch("/staff/{user_id}")
async def update_staff_member(
    user_id: int,
    payload: StaffUpdateRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if not mem:
        raise HTTPException(status_code=404, detail="Staff member not found in your institute.")
    user = await db.get(User, user_id)
    if payload.full_name is not None and user:
        user.full_name = payload.full_name.strip()
    if payload.phone is not None and user:
        user.phone = payload.phone.strip()
    if payload.role is not None:
        mem.role = payload.role
    if payload.is_active is not None:
        mem.is_active = payload.is_active
    await db.commit()
    return {"user_id": user_id, "role": mem.role, "is_active": bool(mem.is_active)}


@router.get("/staff/{user_id}/activity")
async def get_staff_activity(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if not mem:
        raise HTTPException(status_code=404, detail="Staff member not found.")
    user = await db.get(User, user_id)
    exams_created = (
        await db.execute(
            select(func.count(Exam.id)).where(
                Exam.institute_id == inst_id,
                Exam.created_by_user_id == user_id,
            )
        )
    ).scalar_one()
    questions_created = (
        await db.execute(
            select(func.count(Question.id)).where(
                Question.institute_id == inst_id,
                Question.created_by_user_id == user_id,
            )
        )
    ).scalar_one()
    assignments = (
        await db.execute(
            select(TeacherAssignment).where(
                TeacherAssignment.institute_id == inst_id,
                TeacherAssignment.user_id == user_id,
            )
        )
    ).scalars().all()
    return {
        "user_id": user_id,
        "full_name": user.full_name if user else "",
        "role": mem.role,
        "last_login_at": user.last_login_at.isoformat() if user and user.last_login_at else None,
        "exams_created": int(exams_created or 0),
        "questions_created": int(questions_created or 0),
        "assignments_count": len(assignments),
    }


@router.get("/teacher-assignments")
async def list_teacher_assignments(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> list[dict[str, Any]]:
    inst_id = await _resolve_institute_id(db, admin)
    rows = (
        await db.execute(
            select(TeacherAssignment, User.full_name)
            .join(User, User.id == TeacherAssignment.user_id)
            .where(TeacherAssignment.institute_id == inst_id)
            .order_by(TeacherAssignment.id.desc())
        )
    ).all()
    return [
        {
            "id": ta.id,
            "user_id": ta.user_id,
            "teacher_name": t_name,
            "course_id": ta.course_id,
            "subject_id": ta.subject_id,
            "batch_id": ta.batch_id,
        }
        for ta, t_name in rows
    ]


@router.post("/teacher-assignments", status_code=status.HTTP_201_CREATED)
async def create_teacher_assignment(
    payload: TeacherAssignmentCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.user_id == payload.user_id,
            )
        )
    ).scalar_one_or_none()
    if not mem:
        raise HTTPException(status_code=404, detail="Teacher does not belong to your institute.")

    ta = TeacherAssignment(
        institute_id=inst_id,
        user_id=payload.user_id,
        course_id=payload.course_id,
        subject_id=payload.subject_id,
        batch_id=payload.batch_id,
    )
    db.add(ta)
    await create_notification(
        db,
        institute_id=inst_id,
        user_id=payload.user_id,
        title="New Class Assignment",
        message="You have been assigned to a new course/subject/batch.",
        category="ASSIGNMENT",
    )
    await db.commit()
    await db.refresh(ta)
    return {"id": ta.id, "user_id": ta.user_id, "batch_id": ta.batch_id}


@router.delete("/teacher-assignments/{assignment_id}")
async def delete_teacher_assignment(
    assignment_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    ta = await db.get(TeacherAssignment, assignment_id)
    if not ta or ta.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Assignment not found.")
    await db.delete(ta)
    await db.commit()
    return {"deleted": True, "id": assignment_id}


@router.get("/parent-links")
async def list_parent_links(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> list[dict[str, Any]]:
    inst_id = await _resolve_institute_id(db, admin)
    rows = (
        await db.execute(
            select(ParentStudentLink, User, Student)
            .join(User, User.id == ParentStudentLink.parent_user_id)
            .join(Student, Student.id == ParentStudentLink.student_id)
            .where(ParentStudentLink.institute_id == inst_id)
        )
    ).all()
    return [
        {
            "id": link.id,
            "parent_user_id": usr.id,
            "parent_name": usr.full_name,
            "parent_email": usr.email,
            "student_id": stu.id,
            "student_name": stu.name,
            "student_roll_no": stu.roll_no,
            "relationship": link.relationship_label,
        }
        for link, usr, stu in rows
    ]


@router.post("/parent-links", status_code=status.HTTP_201_CREATED)
async def create_parent_link(
    payload: ParentLinkCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    student = await db.get(Student, payload.student_id)
    if not student or student.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Student not found in your institute.")

    clean_email = str(payload.parent_email).strip().lower()
    usr = (await db.execute(select(User).where(func.lower(User.email) == clean_email))).scalar_one_or_none()
    if not usr:
        usr = User(
            email=clean_email,
            username=clean_email,
            full_name=payload.parent_name.strip(),
            password_hash=hash_secret(payload.parent_password),
            global_role="USER",
            is_active=True,
        )
        db.add(usr)
        await db.flush()

    mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == inst_id,
                InstituteMembership.user_id == usr.id,
            )
        )
    ).scalar_one_or_none()
    if not mem:
        db.add(InstituteMembership(institute_id=inst_id, user_id=usr.id, role="PARENT", is_active=True))

    link = ParentStudentLink(
        institute_id=inst_id,
        parent_user_id=usr.id,
        student_id=student.id,
        relationship_label=payload.relationship_label.strip().upper(),
        is_verified=True,
    )
    db.add(link)
    try:
        await db.commit()
        await db.refresh(link)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Parent is already linked to this student.") from exc
    return {"id": link.id, "parent_email": usr.email, "student_id": student.id}


@router.get("/exams")
async def list_institute_exams(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> list[dict[str, Any]]:
    inst_id = await _resolve_institute_id(db, admin)
    exams = (
        await db.execute(
            select(Exam).where(Exam.institute_id == inst_id).order_by(Exam.id.desc())
        )
    ).scalars().all()
    assign_rows = (
        await db.execute(select(ExamAssignment).where(ExamAssignment.institute_id == inst_id))
    ).scalars().all()
    invig_by_exam: dict[int, list[int]] = {}
    batch_by_exam: dict[int, list[int]] = {}
    for a in assign_rows:
        if a.invigilator_user_id:
            invig_by_exam.setdefault(a.exam_id, []).append(a.invigilator_user_id)
        if a.batch_id:
            batch_by_exam.setdefault(a.exam_id, []).append(a.batch_id)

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
            "teacher_user_id": ex.teacher_user_id,
            "duration_minutes": ex.duration_minutes,
            "passing_marks": ex.passing_marks,
            "negative_marking": ex.negative_marking,
            "max_attempts": ex.max_attempts,
            "randomize_questions": bool(ex.randomize_questions),
            "randomize_options": bool(ex.randomize_options),
            "proctor_config": json.loads(ex.proctor_config_json) if ex.proctor_config_json else {},
            "enrollment_mode": ex.enrollment_mode,
            "status": ex.status,
            "results_published": bool(ex.results_published),
            "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
            "ends_at": ex.ends_at.isoformat() if ex.ends_at else None,
            "assigned_batches": batch_by_exam.get(ex.id, []),
            "assigned_invigilators": invig_by_exam.get(ex.id, []),
        }
        for ex in exams
    ]


@router.post("/exams", status_code=status.HTTP_201_CREATED)
async def create_institute_exam(
    payload: ExamManagePayload,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    inst = await db.get(Institute, inst_id)
    exams_cnt = (
        await db.execute(select(func.count(Exam.id)).where(Exam.institute_id == inst_id))
    ).scalar_one()
    if inst and exams_cnt >= inst.max_exams:
        raise HTTPException(
            status_code=403,
            detail=f"Institute exam limit ({inst.max_exams}) reached. Upgrade plan to create more exams.",
        )

    slug_base = "".join(c.lower() if c.isalnum() else "-" for c in payload.title.strip()).strip("-")[:50] or "exam"
    slug = f"{slug_base}-{inst_id}-{secrets.token_hex(3)}"
    proctor_cfg = dict(payload.proctor_config)
    if payload.max_attempt_questions is not None:
        proctor_cfg["max_attempt_questions"] = payload.max_attempt_questions

    sa, ea = validate_exam_schedule_bounds(payload.starts_at, payload.ends_at)
    effective_status = (
        "SCHEDULED"
        if (sa and sa > datetime.now(timezone.utc) and payload.status == "LIVE")
        else payload.status
    )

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
        teacher_user_id=payload.teacher_user_id,
        created_by_user_id=admin.get("user_id"),
        duration_minutes=payload.duration_minutes,
        passing_marks=payload.passing_marks,
        negative_marking=payload.negative_marking,
        max_attempts=payload.max_attempts,
        randomize_questions=payload.randomize_questions,
        randomize_options=payload.randomize_options,
        proctor_config_json=json.dumps(proctor_cfg),
        instructions=payload.instructions,
        enrollment_mode=payload.enrollment_mode,
        status=effective_status,
        results_published=payload.results_published,
        starts_at=sa,
        ends_at=ea,
    )
    db.add(exam)
    await db.flush()

    for b_id in payload.batch_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam.id, batch_id=b_id))
    for s_id in payload.student_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam.id, student_id=s_id))
    for inv_id in payload.invigilator_user_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam.id, invigilator_user_id=inv_id))
        await create_notification(
            db,
            institute_id=inst_id,
            user_id=inv_id,
            title=f"Invigilation Duty: {exam.title}",
            message=f"You have been assigned as invigilator for '{exam.title}'.",
            category="EXAM",
        )

    if payload.status in {"SCHEDULED", "LIVE"}:
        await create_notification(
            db,
            institute_id=inst_id,
            target_role="STUDENT",
            title=f"Examination {payload.status}: {exam.title}",
            message=f"{exam.exam_mode} exam ({exam.duration_minutes} mins) is now {payload.status}.",
            category="EXAM",
        )

    await db.commit()
    return {"id": exam.id, "slug": exam.slug, "title": exam.title, "status": exam.status}


@router.put("/exams/{exam_id}")
async def update_institute_exam(
    exam_id: int,
    payload: ExamManagePayload,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    exam = await db.get(Exam, exam_id)
    if not exam or exam.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Exam not found.")

    exam.title = payload.title.strip()
    exam.exam_mode = payload.exam_mode
    exam.exam_type = payload.exam_type
    exam.course_id = payload.course_id
    exam.subject_id = payload.subject_id
    exam.batch_id = payload.batch_id
    exam.teacher_user_id = payload.teacher_user_id
    exam.duration_minutes = payload.duration_minutes
    exam.passing_marks = payload.passing_marks
    exam.negative_marking = payload.negative_marking
    exam.max_attempts = payload.max_attempts
    exam.randomize_questions = payload.randomize_questions
    exam.randomize_options = payload.randomize_options
    exam.proctor_config_json = json.dumps(payload.proctor_config)
    exam.instructions = payload.instructions
    sa, ea = validate_exam_schedule_bounds(payload.starts_at, payload.ends_at)
    exam.enrollment_mode = payload.enrollment_mode
    exam.status = payload.status
    exam.results_published = payload.results_published
    exam.starts_at = sa
    exam.ends_at = ea
    await db.commit()
    return {"id": exam.id, "title": exam.title, "status": exam.status}


@router.patch("/exams/{exam_id}/status")
async def change_exam_status(
    exam_id: int,
    payload: ExamStatusUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    exam = await db.get(Exam, exam_id)
    if not exam or exam.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Exam not found.")
    exam.status = payload.status
    if payload.results_published is not None:
        exam.results_published = payload.results_published
    if payload.status == "ENDED" and exam.results_published:
        await create_notification(
            db,
            institute_id=inst_id,
            target_role="STUDENT",
            title=f"Results Available: {exam.title}",
            message=f"Results for '{exam.title}' are now published in My Results.",
            category="RESULT",
        )
    await db.commit()
    return {"id": exam.id, "status": exam.status, "results_published": bool(exam.results_published)}


@router.post("/exams/{exam_id}/assign")
async def assign_exam_targets(
    exam_id: int,
    payload: ExamAssignPayload,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    exam = await db.get(Exam, exam_id)
    if not exam or exam.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Exam not found.")

    existing = (
        await db.execute(select(ExamAssignment).where(ExamAssignment.exam_id == exam_id))
    ).scalars().all()
    for row in existing:
        await db.delete(row)

    for b_id in payload.batch_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam_id, batch_id=b_id))
    for s_id in payload.student_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam_id, student_id=s_id))
    for inv_id in payload.invigilator_user_ids:
        db.add(ExamAssignment(institute_id=inst_id, exam_id=exam_id, invigilator_user_id=inv_id))
        await create_notification(
            db,
            institute_id=inst_id,
            user_id=inv_id,
            title=f"Invigilation Assigned: {exam.title}",
            message=f"Assigned to monitor '{exam.title}'.",
            category="EXAM",
        )
    await db.commit()
    return {"exam_id": exam_id, "assigned": True}


@router.get("/exams/{exam_id}/analytics")
async def get_exam_analytics(
    exam_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    exam = await db.get(Exam, exam_id)
    if not exam or exam.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Exam not found.")

    sessions = (
        await db.execute(
            select(ExamSession, Student)
            .join(Student, Student.id == ExamSession.student_id)
            .where(ExamSession.institute_id == inst_id, ExamSession.exam_id == exam_id)
        )
    ).all()

    from app.api.exam import _extract_max_attempt_questions, effective_paper_target, resolve_questions_for_scope

    paper_questions = await resolve_questions_for_scope(db, inst_id, exam_id)
    paper_ids = {q.id for q in paper_questions}
    max_att = _extract_max_attempt_questions(exam)
    target_q_cnt, paper_max_marks = effective_paper_target(paper_questions, max_att)

    rank_list = []
    q_accuracy: dict[int, dict[str, Any]] = {}
    for sess, stu in sessions:
        pairs = (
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
            pairs = [(r, q) for r, q in pairs if q.id in paper_ids or r.session_id == sess.id]
        earned = 0.0
        answered_max = 0.0
        for r, q in pairs:
            answered_max += float(q.marks)
            bucket = q_accuracy.setdefault(
                q.id, {"question_id": q.id, "question_text": q.question_text[:80], "attempts": 0, "correct": 0}
            )
            bucket["attempts"] += 1
            if r.selected_option == q.correct_option:
                bucket["correct"] += 1
                earned += r.marks_awarded if r.marks_awarded is not None else q.marks
            else:
                earned += r.marks_awarded if r.marks_awarded is not None else -q.negative_marks
        max_m = paper_max_marks if paper_max_marks > 0 else answered_max
        pct = round((earned / max_m) * 100.0, 1) if max_m > 0 else 0.0
        rank_list.append(
            {
                "student_id": stu.id,
                "roll_no": stu.roll_no,
                "name": stu.name,
                "answered_count": len(pairs),
                "total_questions": target_q_cnt if target_q_cnt > 0 else len(pairs),
                "score": round(earned, 2),
                "max_marks": round(max_m, 2),
                "percentage": pct,
                "passed": earned >= exam.passing_marks,
                "trust_score": round(float(sess.trust_score), 1),
            }
        )

    rank_list.sort(key=lambda x: (-x["score"], -x["trust_score"]))
    for idx, row in enumerate(rank_list, start=1):
        row["rank"] = idx

    q_analysis = []
    for item in q_accuracy.values():
        item["accuracy_pct"] = round((item["correct"] / item["attempts"]) * 100.0, 1) if item["attempts"] else 0.0
        q_analysis.append(item)
    q_analysis.sort(key=lambda x: x["accuracy_pct"])

    return {
        "exam": {"id": exam.id, "title": exam.title, "passing_marks": exam.passing_marks},
        "total_candidates": len(rank_list),
        "rank_list": rank_list,
        "toppers": rank_list[:5],
        "question_analysis": q_analysis,
    }


@router.get("/exams/{exam_id}/report-card")
async def download_exam_report_card(
    exam_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
):
    data = await get_exam_analytics(exam_id=exam_id, db=db, admin=admin)
    rows_html = "".join(
        f"<tr><td>{r['rank']}</td><td>{html.escape(str(r['roll_no'] or ''))}</td>"
        f"<td>{html.escape(str(r['name']))}</td><td>{r['score']} / {r['max_marks']}</td>"
        f"<td>{r['percentage']}%</td><td>{r['trust_score']}%</td></tr>"
        for r in data["rank_list"]
    )
    page = f"""<!doctype html><html><head><meta charset='utf-8'><title>Exam Report Card</title>
    <style>body{{font-family:Arial,sans-serif;padding:24px;color:#0f172a}}table{{width:100%;border-collapse:collapse;margin-top:16px}}
    th,td{{border:1px solid #cbd5e1;padding:8px;text-align:left}}th{{background:#f1f5f9}}</style></head>
    <body><h1>{html.escape(data['exam']['title'])} — Official Result Sheet</h1>
    <p>Total Candidates: {data['total_candidates']}</p>
    <table><thead><tr><th>Rank</th><th>Roll No</th><th>Student Name</th><th>Score</th><th>Percentage</th><th>Trust Score</th></tr></thead>
    <tbody>{rows_html or '<tr><td colspan="6">No submissions recorded yet.</td></tr>'}</tbody></table>
    <script>window.onload=()=>{{if(location.search.includes('print=1'))window.print();}}</script></body></html>"""
    return FastApiResponse(content=page, media_type="text/html")


@router.get("/support-tickets")
async def list_institute_support_tickets(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> list[dict[str, Any]]:
    inst_id = await _resolve_institute_id(db, admin)
    rows = (
        await db.execute(
            select(SupportTicket)
            .where(SupportTicket.institute_id == inst_id)
            .order_by(SupportTicket.created_at.desc())
        )
    ).scalars().all()
    return [
        {
            "id": t.id,
            "category": t.category,
            "priority": t.priority,
            "subject": t.subject,
            "description": t.description,
            "status": t.status,
            "resolution_notes": t.resolution_notes,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        for t in rows
    ]


@router.post("/support-tickets", status_code=status.HTTP_201_CREATED)
async def create_institute_support_ticket(
    payload: SupportTicketCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    t = SupportTicket(
        institute_id=inst_id,
        created_by_user_id=admin.get("user_id"),
        category=payload.category,
        priority=payload.priority,
        subject=payload.subject.strip(),
        description=payload.description.strip(),
        status="OPEN",
    )
    db.add(t)
    await create_notification(
        db,
        target_role="SUPER_ADMIN",
        title=f"New Support Ticket ({payload.priority}): {t.subject}",
        message=payload.description[:250],
        category="SUPPORT",
    )
    await db.commit()
    await db.refresh(t)
    return {"id": t.id, "status": t.status, "subject": t.subject}


@router.get("/subscription")
async def get_institute_subscription_status(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    inst_id = await _resolve_institute_id(db, admin)
    inst = await db.get(Institute, inst_id)
    sub = (
        await db.execute(
            select(InstituteSubscription)
            .where(InstituteSubscription.institute_id == inst_id)
            .order_by(InstituteSubscription.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    plan = await db.get(SubscriptionPlan, sub.plan_id) if sub else None
    invoices = (
        await db.execute(
            select(Invoice).where(Invoice.institute_id == inst_id).order_by(Invoice.issued_at.desc()).limit(20)
        )
    ).scalars().all()
    available_plans = (
        await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.is_active.is_(True)))
    ).scalars().all()

    return {
        "razorpay_configured": bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET),
        "credit_usage": serialize_institute_credit_usage(inst) if inst else None,
        "limits": {
            "max_students": inst.max_students if inst else 500,
            "max_teachers": inst.max_teachers if inst else 25,
            "max_exams": inst.max_exams if inst else 100,
        },
        "current_subscription": {
            "plan_id": plan.id if plan else None,
            "plan_name": plan.name if plan else "Unassigned",
            "billing_cycle": sub.billing_cycle if sub else "MONTHLY",
            "status": sub.status if sub else "NONE",
            "expires_at": sub.expires_at.isoformat() if sub and sub.expires_at else None,
        },
        "available_plans": [
            {
                "id": p.id,
                "name": p.name,
                "code": p.code,
                "price_monthly": p.price_monthly,
                "price_quarterly": p.price_quarterly,
                "price_annual": p.price_annual,
                "max_students": p.max_students,
                "max_teachers": p.max_teachers,
                "max_exams": p.max_exams,
            }
            for p in available_plans
        ],
        "invoices": [
            {
                "id": inv.id,
                "invoice_number": inv.invoice_number,
                "amount_inr": inv.amount_inr,
                "status": inv.status,
                "issued_at": inv.issued_at.isoformat() if inv.issued_at else None,
            }
            for inv in invoices
        ],
    }
