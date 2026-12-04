from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.invigilator_ws import hub
from app.core.geofence import get_client_ip
from app.core.security import (
    ADMIN_ROLES,
    require_invigilator,
    require_tenant_institute_id,
    require_user_id,
)
from app.db.models import Exam, ExamAssignment, ExamLog, ExamSession, Institute, Student
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.notification_service import create_notification

router = APIRouter(prefix="/invigilator", tags=["invigilator"])


class ViolationActionRequest(BaseModel):
    review_status: str = Field(..., pattern=r"^(VERIFIED|DISMISSED|PENDING)$")
    invigilator_notes: str | None = Field(default=None, max_length=2000)
    escalate_to_admin: bool = False


class SessionControlRequest(BaseModel):
    action: str = Field(..., pattern=r"^(PAUSE|RESUME|WARN|TERMINATE)$")
    reason: str | None = Field(default=None, max_length=500)


async def _assigned_exam_ids(
    db: AsyncSession, subject: dict[str, Any]
) -> tuple[int, list[int], bool]:
    inst_id = require_tenant_institute_id(subject)
    if inst_id is None:
        inst = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
        inst_id = inst.id if inst else 1
    role = str(subject.get("role") or "")
    if role in ADMIN_ROLES:
        all_ids = (
            await db.execute(select(Exam.id).where(Exam.institute_id == inst_id))
        ).scalars().all()
        return inst_id, list(all_ids), True

    user_id = require_user_id(subject)
    assigned = (
        await db.execute(
            select(ExamAssignment.exam_id)
            .where(
                ExamAssignment.institute_id == inst_id,
                ExamAssignment.invigilator_user_id == user_id,
            )
        )
    ).scalars().all()
    return inst_id, list(dict.fromkeys(assigned)), False


@router.get("/dashboard")
async def get_invigilator_dashboard(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> dict[str, Any]:
    inst_id, exam_ids, _ = await _assigned_exam_ids(db, subject)
    if not exam_ids:
        return {
            "kpis": {
                "assigned_exams": 0,
                "active_live_sessions": 0,
                "flagged_sessions": 0,
                "pending_violations": 0,
                "escalated_incidents": 0,
            },
            "recent_alerts": [],
        }

    live_sessions = (
        await db.execute(
            select(func.count(ExamSession.id)).where(
                ExamSession.institute_id == inst_id,
                ExamSession.exam_id.in_(exam_ids),
                ExamSession.end_time.is_(None),
            )
        )
    ).scalar_one()
    flagged_sessions = (
        await db.execute(
            select(func.count(ExamSession.id)).where(
                ExamSession.institute_id == inst_id,
                ExamSession.exam_id.in_(exam_ids),
                ExamSession.trust_score < 70.0,
            )
        )
    ).scalar_one()
    pending_violations = (
        await db.execute(
            select(func.count(ExamLog.id)).where(
                ExamLog.institute_id == inst_id,
                ExamLog.exam_id.in_(exam_ids),
                ExamLog.review_status == "PENDING",
            )
        )
    ).scalar_one()
    escalated_count = (
        await db.execute(
            select(func.count(ExamLog.id)).where(
                ExamLog.institute_id == inst_id,
                ExamLog.exam_id.in_(exam_ids),
                ExamLog.escalated_to_admin.is_(True),
            )
        )
    ).scalar_one()

    recent_logs = (
        await db.execute(
            select(ExamLog, Student.roll_no, Student.name)
            .join(Student, Student.id == ExamLog.student_id)
            .where(ExamLog.institute_id == inst_id, ExamLog.exam_id.in_(exam_ids))
            .order_by(ExamLog.timestamp.desc())
            .limit(15)
        )
    ).all()

    return {
        "kpis": {
            "assigned_exams": len(exam_ids),
            "active_live_sessions": int(live_sessions or 0),
            "flagged_sessions": int(flagged_sessions or 0),
            "pending_violations": int(pending_violations or 0),
            "escalated_incidents": int(escalated_count or 0),
        },
        "recent_alerts": [
            {
                "id": log.id,
                "exam_id": log.exam_id,
                "session_id": log.session_id,
                "roll_no": roll_no,
                "student_name": stu_name,
                "event_type": log.event_type,
                "review_status": log.review_status,
                "escalated_to_admin": bool(log.escalated_to_admin),
                "details": log.details,
                "timestamp": log.timestamp.isoformat() if log.timestamp else None,
            }
            for log, roll_no, stu_name in recent_logs
        ],
    }


@router.get("/exams")
async def list_assigned_exams(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> list[dict[str, Any]]:
    inst_id, exam_ids, _ = await _assigned_exam_ids(db, subject)
    if not exam_ids:
        return []
    exams = (
        await db.execute(
            select(Exam)
            .where(Exam.institute_id == inst_id, Exam.id.in_(exam_ids))
            .order_by(Exam.id.desc())
        )
    ).scalars().all()
    return [
        {
            "id": ex.id,
            "slug": ex.slug,
            "title": ex.title,
            "exam_mode": ex.exam_mode,
            "status": ex.status,
            "duration_minutes": ex.duration_minutes,
            "starts_at": ex.starts_at.isoformat() if ex.starts_at else None,
            "ends_at": ex.ends_at.isoformat() if ex.ends_at else None,
        }
        for ex in exams
    ]


@router.get("/exams/{exam_id}/live-sessions")
async def list_exam_live_sessions(
    exam_id: int,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> list[dict[str, Any]]:
    inst_id, exam_ids, is_admin = await _assigned_exam_ids(db, subject)
    if not is_admin and exam_id not in exam_ids:
        raise HTTPException(status_code=403, detail="You are not assigned to monitor this examination.")

    rows = (
        await db.execute(
            select(ExamSession, Student)
            .join(Student, Student.id == ExamSession.student_id)
            .where(ExamSession.institute_id == inst_id, ExamSession.exam_id == exam_id)
            .order_by(ExamSession.start_time.desc())
        )
    ).all()
    online_ids = {c.get("student_id") for c in hub.list_candidates(str(exam_id), institute_id=inst_id)}
    return [
        {
            "session_id": s.id,
            "student_id": st.id,
            "roll_no": st.roll_no,
            "student_name": st.name,
            "status": s.status,
            "trust_score": round(float(s.trust_score), 1),
            "is_frozen": bool(s.is_frozen),
            "freeze_reason": s.freeze_reason,
            "online_ws": st.roll_no in online_ids or str(st.id) in online_ids,
            "start_time": s.start_time.isoformat() if s.start_time else None,
            "end_time": s.end_time.isoformat() if s.end_time else None,
        }
        for s, st in rows
    ]


@router.get("/violations")
async def list_invigilator_violations(
    exam_id: int | None = Query(default=None),
    review_status: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> list[dict[str, Any]]:
    inst_id, exam_ids, is_admin = await _assigned_exam_ids(db, subject)
    if not exam_ids:
        return []
    if exam_id is not None and not is_admin and exam_id not in exam_ids:
        raise HTTPException(status_code=403, detail="Not assigned to this examination.")

    stmt = (
        select(ExamLog, Student.roll_no, Student.name)
        .join(Student, Student.id == ExamLog.student_id)
        .where(
            ExamLog.institute_id == inst_id,
            ExamLog.exam_id.in_([exam_id] if exam_id is not None else exam_ids),
        )
        .order_by(ExamLog.timestamp.desc())
        .limit(150)
    )
    if review_status:
        stmt = stmt.where(ExamLog.review_status == review_status.strip().upper())

    rows = (await db.execute(stmt)).all()
    return [
        {
            "id": log.id,
            "exam_id": log.exam_id,
            "session_id": log.session_id,
            "student_id": log.student_id,
            "roll_no": roll_no,
            "student_name": stu_name,
            "event_type": log.event_type,
            "review_status": log.review_status,
            "invigilator_notes": log.invigilator_notes,
            "escalated_to_admin": bool(log.escalated_to_admin),
            "details": log.details,
            "timestamp": log.timestamp.isoformat() if log.timestamp else None,
        }
        for log, roll_no, stu_name in rows
    ]


@router.post("/violations/{log_id}/action")
async def review_or_escalate_violation(
    log_id: int,
    payload: ViolationActionRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> dict[str, Any]:
    inst_id, exam_ids, is_admin = await _assigned_exam_ids(db, subject)
    log = await db.get(ExamLog, log_id)
    if not log or log.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Violation record not found.")
    if not is_admin and log.exam_id not in exam_ids:
        raise HTTPException(status_code=403, detail="Not assigned to this examination.")

    log.review_status = payload.review_status
    log.reviewed_by_user_id = subject.get("user_id")
    log.reviewed_at = datetime.now(timezone.utc)
    if payload.invigilator_notes is not None:
        log.invigilator_notes = payload.invigilator_notes.strip()
    if payload.escalate_to_admin:
        log.escalated_to_admin = True
        await create_notification(
            db,
            institute_id=inst_id,
            target_role="INSTITUTE_ADMIN",
            title=f"Escalated Violation #{log.id}: {log.event_type}",
            message=log.invigilator_notes or "Invigilator escalated a suspicious exam incident.",
            category="PROCTORING",
        )

    await record_audit_log(
        db,
        action=f"INVIGILATOR_VIOLATION_{payload.review_status}",
        resource_type="exam_log",
        resource_id=log.id,
        actor_user_id=subject.get("user_id"),
        actor_identifier=str(subject.get("sub") or "invigilator"),
        actor_role=str(subject.get("role") or "invigilator"),
        institute_id=inst_id,
        ip_address=get_client_ip(request),
        details={"escalated": payload.escalate_to_admin, "notes": log.invigilator_notes},
        commit=True,
    )
    return {"id": log.id, "review_status": log.review_status, "escalated_to_admin": bool(log.escalated_to_admin)}


@router.post("/sessions/{session_id}/control")
async def control_candidate_session(
    session_id: int,
    payload: SessionControlRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> dict[str, Any]:
    inst_id, exam_ids, is_admin = await _assigned_exam_ids(db, subject)
    sess = await db.get(ExamSession, session_id)
    if not sess or sess.institute_id != inst_id:
        raise HTTPException(status_code=404, detail="Session not found.")
    if not is_admin and sess.exam_id not in exam_ids:
        raise HTTPException(status_code=403, detail="Not assigned to this examination.")

    stu = await db.get(Student, sess.student_id)
    reason = (payload.reason or f"Invigilator action: {payload.action}").strip()
    ws_command = None
    if payload.action == "PAUSE":
        sess.is_frozen = True
        sess.freeze_reason = reason
        ws_command = "FREEZE_SCREEN"
    elif payload.action == "RESUME":
        sess.is_frozen = False
        sess.freeze_reason = None
        ws_command = "UNFREEZE_SCREEN"
    elif payload.action == "TERMINATE":
        sess.is_frozen = True
        sess.freeze_reason = reason
        sess.status = "TERMINATED"
        sess.end_time = datetime.now(timezone.utc)
        ws_command = "FORCE_TERMINATE"
    elif payload.action == "WARN":
        ws_command = "WARN_CANDIDATE"
        await create_notification(
            db,
            institute_id=inst_id,
            student_id=sess.student_id,
            title="Invigilator Warning",
            message=reason,
            category="PROCTORING",
        )

    if ws_command and sess.exam_id and stu:
        await hub.send_to_candidate(
            str(sess.exam_id),
            stu.roll_no or str(stu.id),
            {"type": ws_command, "reason": reason, "session_id": sess.id},
        )

    await record_audit_log(
        db,
        action=f"INVIGILATOR_SESSION_{payload.action}",
        resource_type="exam_session",
        resource_id=sess.id,
        actor_user_id=subject.get("user_id"),
        actor_identifier=str(subject.get("sub") or "invigilator"),
        actor_role=str(subject.get("role") or "invigilator"),
        institute_id=inst_id,
        ip_address=get_client_ip(request),
        details={"reason": reason},
        commit=True,
    )
    return {"session_id": sess.id, "status": sess.status, "is_frozen": bool(sess.is_frozen)}


@router.get("/reports")
async def list_invigilator_reports(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_invigilator),
) -> dict[str, Any]:
    inst_id, exam_ids, _ = await _assigned_exam_ids(db, subject)
    if not exam_ids:
        return {"summary_by_exam": [], "escalated_incidents": []}

    exams = (
        await db.execute(select(Exam).where(Exam.institute_id == inst_id, Exam.id.in_(exam_ids)))
    ).scalars().all()
    summaries = []
    for ex in exams:
        total_logs = (
            await db.execute(select(func.count(ExamLog.id)).where(ExamLog.exam_id == ex.id))
        ).scalar_one()
        escalated = (
            await db.execute(
                select(func.count(ExamLog.id)).where(
                    ExamLog.exam_id == ex.id, ExamLog.escalated_to_admin.is_(True)
                )
            )
        ).scalar_one()
        terminated = (
            await db.execute(
                select(func.count(ExamSession.id)).where(
                    ExamSession.exam_id == ex.id, ExamSession.status == "TERMINATED"
                )
            )
        ).scalar_one()
        summaries.append(
            {
                "exam_id": ex.id,
                "exam_title": ex.title,
                "total_violations": int(total_logs or 0),
                "escalated_count": int(escalated or 0),
                "terminated_sessions": int(terminated or 0),
            }
        )

    esc_logs = (
        await db.execute(
            select(ExamLog, Student.roll_no, Student.name)
            .join(Student, Student.id == ExamLog.student_id)
            .where(
                ExamLog.institute_id == inst_id,
                ExamLog.exam_id.in_(exam_ids),
                ExamLog.escalated_to_admin.is_(True),
            )
            .order_by(ExamLog.timestamp.desc())
        )
    ).all()
    return {
        "summary_by_exam": summaries,
        "escalated_incidents": [
            {
                "id": l.id,
                "exam_id": l.exam_id,
                "roll_no": roll_no,
                "student_name": stu_name,
                "event_type": l.event_type,
                "notes": l.invigilator_notes,
                "review_status": l.review_status,
                "timestamp": l.timestamp.isoformat() if l.timestamp else None,
            }
            for l, roll_no, stu_name in esc_logs
        ],
    }
