import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.geofence import get_client_ip, is_ip_allowed
from app.core.security import get_optional_subject, require_student
from app.db.models import ExamLog, ExamSession
from app.db.session import get_db
from app.schemas.exam import TrackingEvent

router = APIRouter(prefix="/tracking", tags=["tracking"])
settings = get_settings()


async def _latest_session(db: AsyncSession, student_id: int) -> ExamSession | None:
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


async def _session_for_subject(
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

    return await _latest_session(db, student_id)


def _details_json(
    payload: TrackingEvent,
    client_ip: str,
    session_id: int | None,
) -> str:
    details = payload.model_dump(exclude_none=True, mode="json")
    details.pop("event_type", None)
    details["ip_address"] = client_ip
    details["session_id"] = session_id
    return json.dumps(details, separators=(",", ":"))


@router.get("/ip")
async def read_ip(request: Request) -> dict[str, str | bool]:
    client_ip = get_client_ip(request)
    return {
        "ip": client_ip,
        "allowed": is_ip_allowed(client_ip, settings.ALLOWED_IP_RANGES),
    }


@router.post("/events")
async def log_event(
    payload: TrackingEvent,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] = Depends(require_student),
) -> dict[str, Any]:
    client_ip = get_client_ip(request)
    student_id = int(subject["student_id"])
    timestamp = datetime.now(timezone.utc)
    session = await _session_for_subject(db, student_id, subject)

    db.add(
        ExamLog(
            student_id=student_id,
            session_id=session.id if session else None,
            event_type=payload.event_type,
            timestamp=timestamp,
            details=_details_json(payload, client_ip, session.id if session else None),
        )
    )

    if session:
        if payload.event_type == "EXAM_END" and session.end_time is None:
            session.end_time = timestamp
        if payload.event_type == "LOCATION":
            if payload.location:
                session.location = payload.location
            elif payload.latitude is not None and payload.longitude is not None:
                session.location = f"{payload.latitude},{payload.longitude}"
        if payload.network_isp:
            session.network_isp = payload.network_isp

    tracking_penalties = {
        "MOBILE_PHONE_DETECTED": 25.0,
        "MOBILE_DEVICE_DETECTED": 20.0,
        "SECONDARY_PHONE_CHEATING": 25.0,
        "PHONE_DETECTED": 25.0,
        "MULTIPLE_FACES": 20.0,
        "MULTIPLE_PEOPLE": 20.0,
        "SCREENSHOT_ATTEMPT": 20.0,
        "FACE_MISSING": 15.0,
        "FULLSCREEN_EXIT": 15.0,
        "TAB_SWITCH": 10.0,
        "LOOKING_AWAY": 10.0,
        "COPY_PASTE": 10.0,
        "BACK_NAVIGATION": 10.0,
        "WINDOW_BLUR": 5.0,
        "FOCUS_LOST": 5.0,
        "BLOCKED_KEY": 5.0,
        "SECURITY_VIOLATION": 15.0,
    }
    penalty = tracking_penalties.get(payload.event_type, 0.0)
    if session and penalty > 0.0:
        current_score = float(session.trust_score if session.trust_score is not None else 100.0)
        session.trust_score = max(0.0, round(current_score - penalty, 2))

    await db.commit()

    auto_warning_sent = False
    auto_warning_message = None
    if penalty > 0.0:
        try:
            from app.api.invigilator_ws import dispatch_auto_warning, hub
            from app.db.models import Exam

            inst_id = session.institute_id if session else subject.get("institute_id")
            sid_str = str(session.id if session else student_id)
            roll_no = str(subject.get("roll_no") or "Candidate")
            cand_name = str(subject.get("candidate_name") or subject.get("name") or roll_no)
            exam_bucket = str(session.exam_id) if session and session.exam_id else "ALL"
            if session and session.exam_id is not None:
                exam_row = await db.get(Exam, int(session.exam_id))
                if exam_row:
                    if inst_id is None and exam_row.institute_id is not None:
                        inst_id = exam_row.institute_id
                    if exam_row.slug:
                        exam_bucket = exam_row.slug
            resolved_inst_int = int(inst_id) if inst_id is not None else None
            cand_state = hub.find_candidate("ALL", sid_str) or hub.get_or_create_candidate(
                exam_id=exam_bucket,
                session_id=sid_str,
                candidate_id=str(student_id),
                roll_no=roll_no,
                name=cand_name,
                institute_id=resolved_inst_int,
            )
            if cand_state.institute_id is None and resolved_inst_int is not None:
                cand_state.institute_id = resolved_inst_int
            if session:
                cand_state.trust_score = min(float(cand_state.trust_score), float(session.trust_score))
            else:
                cand_state.trust_score = max(0.0, round(cand_state.trust_score - penalty, 2))
            cand_state.latest_violation = payload.event_type
            cand_state.last_heartbeat = timestamp

            await hub.broadcast_to_invigilators(
                exam_bucket,
                {"type": "CANDIDATE_HEARTBEAT", "candidate": cand_state.to_dict()},
                institute_id=resolved_inst_int,
            )

            if payload.event_type in {
                "MOBILE_PHONE_DETECTED",
                "MOBILE_DEVICE_DETECTED",
                "SECONDARY_PHONE_CHEATING",
                "MULTIPLE_FACES",
                "SCREENSHOT_ATTEMPT",
            }:
                await hub.broadcast_to_invigilators(
                    exam_bucket,
                    {
                        "type": "CANDIDATE_VIOLATION_ALERT",
                        "violation": payload.event_type,
                        "studentId": student_id,
                        "sessionId": sid_str,
                        "rollNo": roll_no,
                        "name": cand_name,
                        "trustScore": cand_state.trust_score,
                        "message": f"Candidate {cand_name} ({roll_no}) triggered {payload.event_type.replace('_', ' ').title()}!",
                        "timestamp": timestamp.isoformat(),
                    },
                    institute_id=resolved_inst_int,
                )
            auto_warning_sent, auto_warning_message = await dispatch_auto_warning(
                exam_id=exam_bucket,
                session_id=sid_str,
                violation_type=payload.event_type,
            )
        except Exception:
            pass

    return {
        "status": "logged",
        "event_type": payload.event_type,
        "ip": client_ip,
        "session_id": session.id if session else None,
        "trust_score": float(session.trust_score) if session and session.trust_score is not None else None,
        "timestamp": timestamp.isoformat(),
        "autoWarningSent": auto_warning_sent,
        "autoWarningMessage": auto_warning_message,
    }


@router.get("/geofence/check")
async def check_geofence(
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, object] | None = Depends(get_optional_subject),
) -> dict[str, str | bool]:
    client_ip = get_client_ip(request)
    allowed = is_ip_allowed(client_ip, settings.ALLOWED_IP_RANGES)

    if subject and subject.get("role") == "student":
        student_id = int(subject["student_id"])
        session = await _latest_session(db, student_id)
        if session and session.ip_address != client_ip:
            session.ip_address = client_ip

        if not allowed:
            db.add(
                ExamLog(
                    student_id=student_id,
                    session_id=session.id if session else None,
                    event_type="IP_MISMATCH",
                    timestamp=datetime.now(timezone.utc),
                    details=json.dumps(
                        {
                            "ip_address": client_ip,
                            "allowed_ranges": settings.ALLOWED_IP_RANGES,
                            "session_id": session.id if session else None,
                        },
                        separators=(",", ":"),
                    ),
                )
            )
        await db.commit()

    return {
        "ip": client_ip,
        "allowed": allowed,
        "allowed_ranges": settings.ALLOWED_IP_RANGES,
    }
