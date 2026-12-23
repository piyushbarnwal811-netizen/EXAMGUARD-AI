import asyncio
import json
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.security import (
    INVIGILATOR_ROLES,
    consume_ws_ticket,
    get_optional_subject,
    get_subject_institute_id,
    is_super_admin_subject,
    require_invigilator,
    require_student,
    require_tenant_institute_id,
)
from app.db.models import ExamLog, ExamSession, Student
from app.db.session import get_db
from app.services.audit_service import record_audit_log

router = APIRouter(prefix="/v1/proctor", tags=["proctoring"])
settings = get_settings()

# In-memory pub-sub bus for real-time examiner SSE synchronization
EXAMINER_EVENT_QUEUES: dict[str, list[asyncio.Queue]] = {}


class ViolationTypeEnum(str, Enum):
    MULTIPLE_FACES = "MULTIPLE_FACES"
    CANDIDATE_ABSENT = "CANDIDATE_ABSENT"
    FACE_MISSING = "FACE_MISSING"
    GAZE_ANOMALY = "GAZE_ANOMALY"
    LOOKING_AWAY = "LOOKING_AWAY"
    PROHIBITED_OBJECT = "PROHIBITED_OBJECT"
    OBJECT_DETECTED = "OBJECT_DETECTED"
    MOBILE_PHONE_DETECTED = "MOBILE_PHONE_DETECTED"
    MOBILE_DEVICE_DETECTED = "MOBILE_DEVICE_DETECTED"
    SECONDARY_PHONE_CHEATING = "SECONDARY_PHONE_CHEATING"
    SPEECH_DETECTED = "SPEECH_DETECTED"
    ACOUSTIC_ACTIVITY = "ACOUSTIC_ACTIVITY"
    TAB_SWITCH = "TAB_SWITCH"
    WINDOW_BLUR = "WINDOW_BLUR"
    FULLSCREEN_EXIT = "FULLSCREEN_EXIT"
    DUAL_MONITOR_DETECTED = "DUAL_MONITOR_DETECTED"
    CLIPBOARD_VIOLATION = "CLIPBOARD_VIOLATION"
    COPY_PASTE = "COPY_PASTE"
    SCREENSHOT_ATTEMPT = "SCREENSHOT_ATTEMPT"
    BACK_NAVIGATION = "BACK_NAVIGATION"
    UNAUTHORIZED_KEY = "UNAUTHORIZED_KEY"
    DEVTOOLS_OPENED = "DEVTOOLS_OPENED"
    SECURITY_VIOLATION = "SECURITY_VIOLATION"


DEFAULT_PENALTY_WEIGHTS: dict[str, float] = {
    "MULTIPLE_FACES": 20.0,
    "CANDIDATE_ABSENT": 15.0,
    "FACE_MISSING": 15.0,
    "GAZE_ANOMALY": 10.0,
    "LOOKING_AWAY": 10.0,
    "PROHIBITED_OBJECT": 25.0,
    "OBJECT_DETECTED": 25.0,
    "MOBILE_PHONE_DETECTED": 25.0,
    "MOBILE_DEVICE_DETECTED": 20.0,
    "SECONDARY_PHONE_CHEATING": 25.0,
    "SPEECH_DETECTED": 10.0,
    "ACOUSTIC_ACTIVITY": 10.0,
    "TAB_SWITCH": 10.0,
    "WINDOW_BLUR": 5.0,
    "FULLSCREEN_EXIT": 15.0,
    "CLIPBOARD_VIOLATION": 10.0,
    "COPY_PASTE": 10.0,
    "SCREENSHOT_ATTEMPT": 20.0,
    "BACK_NAVIGATION": 10.0,
    "DUAL_MONITOR_DETECTED": 20.0,
    "UNAUTHORIZED_KEY": 5.0,
    "DEVTOOLS_OPENED": 20.0,
    "SECURITY_VIOLATION": 15.0,
}


class ViolationPayload(BaseModel):
    candidateId: str
    examId: str
    sessionId: str | None = None
    timestamp: str | datetime
    violationType: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    snapshot: str | None = None  # Base64 WebP image proof (strictly <= 50KB)
    currentScore: float | None = None
    metadata: dict[str, Any] | None = None

    @field_validator("violationType")
    @classmethod
    def validate_type(cls, val: str) -> str:
        clean = val.strip().upper()
        # Accept valid enum values
        valid = {v.value for v in ViolationTypeEnum}
        if clean not in valid:
            raise ValueError(f"Invalid violationType: {clean}. Allowed: {', '.join(sorted(valid))}")
        return clean

    @field_validator("snapshot")
    @classmethod
    def validate_snapshot_size(cls, val: str | None) -> str | None:
        if val:
            # 50KB binary is ~68,267 characters in Base64 (with data URL prefix ~70KB string)
            # We strictly enforce max 75,000 characters to prevent server memory bloat
            if len(val) > 75000:
                raise ValueError("Evidence snapshot exceeds maximum allowed size (strictly 50KB WebP).")
        return val


class ViolationReviewPayload(BaseModel):
    action: str = Field(..., description="'CONFIRMED' or 'DISMISSED'")
    examinerNotes: str | None = None


# ---------------------------------------------------------------------------
# SERVER-SIDE TRUST SCORE COMPUTATION ENGINE
# ---------------------------------------------------------------------------
def calculate_trust_score(
    violation_counts: dict[str, int],
    custom_weights: dict[str, float] | None = None,
) -> float:
    """
    Computes candidate trust score:
    Trust Score = 100 - SUM(Violation_Count[type] * Penalty_Weight[type])
    Clamped to range [0, 100].
    """
    weights = {**DEFAULT_PENALTY_WEIGHTS, **(custom_weights or {})}
    total_penalty = 0.0

    for v_type, count in violation_counts.items():
        penalty = weights.get(v_type, 10.0)
        total_penalty += count * penalty

    return max(0.0, round(100.0 - total_penalty, 2))


async def broadcast_event(exam_id: str, event_data: dict[str, Any]) -> None:
    """Dispatches real-time proctoring alert to connected examiner SSE channels."""
    queues = EXAMINER_EVENT_QUEUES.get(str(exam_id), [])
    dead_queues = []
    message = json.dumps(event_data)

    for q in queues:
        try:
            q.put_nowait(message)
        except asyncio.QueueFull:
            dead_queues.append(q)

    for dead in dead_queues:
        if dead in queues:
            queues.remove(dead)


# ---------------------------------------------------------------------------
# API ROUTE: Ingest Violation Payload & Verify Trust Score
# ---------------------------------------------------------------------------
@router.post("/violation-log", status_code=status.HTTP_201_CREATED)
async def ingest_violation_log(
    payload: ViolationPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(require_student),
) -> dict[str, Any]:
    """
    Ingests authenticated student proctoring violation logs.
    - Validates student identity from JWT claims (prevents spoofing)
    - Validates lightweight metadata & compressed snapshot (<=50KB)
    - Verifies Trust Score server-side against tampering
    - Checks auto-termination threshold (<= 30% score or >= 3 unapproved exits)
    - Broadcasts live alert to tenant-authorized examiner SSE channels
    """
    now = datetime.now(timezone.utc)
    client_ip = request.client.host if request.client else "unknown"

    student_id = int(subject["student_id"])
    token_institute_id = get_subject_institute_id(subject)
    token_session_id = subject.get("session_id")
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Authenticated student record not found.",
        )

    institute_id = student.institute_id if student.institute_id is not None else token_institute_id

    # Resolve active exam session strictly owned by this student
    session = None
    target_sid = token_session_id or (int(payload.sessionId) if payload.sessionId and str(payload.sessionId).isdigit() else None)
    if target_sid:
        result = await db.execute(
            select(ExamSession).where(
                ExamSession.id == int(target_sid),
                ExamSession.student_id == student_id,
            )
        )
        session = result.scalar_one_or_none()
    if not session:
        result = await db.execute(
            select(ExamSession)
            .where(ExamSession.student_id == student_id, ExamSession.end_time.is_(None))
            .order_by(ExamSession.start_time.desc())
            .limit(1)
        )
        session = result.scalar_one_or_none()

    # 2. Fetch Historical Violations for Accurate Server-Side Trust Score Recalculation
    hist_stmt = select(ExamLog.event_type)
    if session is not None:
        hist_stmt = hist_stmt.where(ExamLog.session_id == session.id)
    else:
        hist_stmt = hist_stmt.where(ExamLog.student_id == student_id)
    hist_result = await db.execute(hist_stmt)
    existing_events = [row[0] for row in hist_result.fetchall()]

    violation_counts: dict[str, int] = {}
    for ev in existing_events + [payload.violationType]:
        violation_counts[ev] = violation_counts.get(ev, 0) + 1

    verified_trust_score = calculate_trust_score(violation_counts)

    tampering_detected = False
    if payload.currentScore is not None and (payload.currentScore - verified_trust_score) > 15:
        tampering_detected = True

    exit_count = violation_counts.get("FULLSCREEN_EXIT", 0)
    is_auto_terminated = False
    termination_reason = None

    if verified_trust_score <= 30.0:
        is_auto_terminated = True
        termination_reason = f"Trust score ({verified_trust_score}%) fell below critical threshold (30%)."
    elif exit_count >= 3:
        is_auto_terminated = True
        termination_reason = f"Maximum allowed fullscreen exits reached ({exit_count}/3)."

    if session:
        session.trust_score = verified_trust_score
        if institute_id is None and session.institute_id is not None:
            institute_id = session.institute_id
        if is_auto_terminated and session.end_time is None:
            session.end_time = now
            session.status = "TERMINATED"

    # 4. Persist Violation Log to Database
    details_dict = {
        "candidateId": str(student.roll_no or student.id),
        "examId": payload.examId,
        "confidence": payload.confidence,
        "snapshot": payload.snapshot,
        "currentScore": verified_trust_score,
        "clientReportedScore": payload.currentScore,
        "tamperingDetected": tampering_detected,
        "metadata": payload.metadata or {},
        "ip_address": client_ip,
        "reviewStatus": "PENDING",
        "penaltyApplied": DEFAULT_PENALTY_WEIGHTS.get(payload.violationType, 10.0),
    }

    log_entry = ExamLog(
        institute_id=institute_id,
        exam_id=session.exam_id if session else None,
        student_id=student_id,
        session_id=session.id if session else None,
        event_type=payload.violationType,
        timestamp=now,
        details=json.dumps(details_dict, separators=(",", ":")),
    )
    db.add(log_entry)
    await db.commit()
    await db.refresh(log_entry)

    # 5. Broadcast Real-Time Alert to Authorized Admin/Examiner Streams
    event_payload = {
        "id": log_entry.id,
        "instituteId": institute_id,
        "candidateId": str(student.roll_no or student.id),
        "examId": payload.examId,
        "sessionId": session.id if session else None,
        "timestamp": now.isoformat(),
        "violationType": payload.violationType,
        "confidence": payload.confidence,
        "snapshot": payload.snapshot,
        "verifiedTrustScore": verified_trust_score,
        "penaltyApplied": details_dict["penaltyApplied"],
        "isAutoTerminated": is_auto_terminated,
        "terminationReason": termination_reason,
        "metadata": payload.metadata or {},
    }
    await broadcast_event(payload.examId, event_payload)

    # Also update Live Invigilator Cockpit WebSocket hub so trustScore & alerts reflect immediately
    auto_warning_sent = False
    auto_warning_message = None
    try:
        from app.api.invigilator_ws import dispatch_auto_warning, hub
        from app.db.models import Exam

        sid_str = str(session.id if session else (payload.sessionId or student_id))
        resolved_inst_id = (
            session.institute_id
            if (session and session.institute_id is not None)
            else (institute_id if institute_id is not None else student.institute_id)
        )
        resolved_exam_bucket = str(payload.examId or "ALL")
        if session and session.exam_id is not None:
            exam_row = await db.get(Exam, int(session.exam_id))
            if exam_row:
                if resolved_inst_id is None and exam_row.institute_id is not None:
                    resolved_inst_id = exam_row.institute_id
                if exam_row.slug and resolved_exam_bucket in {"ALL", "exam_default", str(session.exam_id), ""}:
                    resolved_exam_bucket = exam_row.slug

        cand_state = hub.find_candidate("ALL", sid_str) or hub.get_or_create_candidate(
            exam_id=resolved_exam_bucket,
            session_id=sid_str,
            candidate_id=str(student_id),
            roll_no=str(student.roll_no or "N/A"),
            name=str(student.name or "Candidate"),
            institute_id=resolved_inst_id,
        )
        if cand_state.institute_id is None and resolved_inst_id is not None:
            cand_state.institute_id = resolved_inst_id
        cand_state.trust_score = float(verified_trust_score)
        cand_state.latest_violation = payload.violationType
        cand_state.last_heartbeat = now
        if is_auto_terminated:
            cand_state.is_terminated = True
        if payload.snapshot and not cand_state.thumbnail_base64:
            cand_state.thumbnail_base64 = payload.snapshot
        await hub.broadcast_to_invigilators(
            resolved_exam_bucket,
            {"type": "CANDIDATE_HEARTBEAT", "candidate": cand_state.to_dict()},
            institute_id=resolved_inst_id,
        )
        if is_auto_terminated:
            await hub.send_to_candidate(
                resolved_exam_bucket,
                sid_str,
                {
                    "type": "FORCE_TERMINATE",
                    "sessionId": sid_str,
                    "reason": termination_reason or "Trust score dropped below threshold.",
                },
            )
            await hub.broadcast_to_invigilators(
                resolved_exam_bucket,
                {
                    "type": "CANDIDATE_TERMINATED",
                    "sessionId": sid_str,
                    "reason": termination_reason or "Auto-terminated due to violations.",
                },
                institute_id=resolved_inst_id,
            )
        else:
            auto_warning_sent, auto_warning_message = await dispatch_auto_warning(
                exam_id=resolved_exam_bucket,
                session_id=sid_str,
                violation_type=payload.violationType,
            )
    except Exception:
        pass

    return {
        "status": "success",
        "violationId": log_entry.id,
        "violationType": payload.violationType,
        "verifiedTrustScore": verified_trust_score,
        "isAutoTerminated": is_auto_terminated,
        "terminationReason": termination_reason,
        "tamperingDetected": tampering_detected,
        "autoWarningSent": auto_warning_sent,
        "autoWarningMessage": auto_warning_message,
    }


@router.get("/sessions/{session_id}/report")
async def get_candidate_session_report(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_invigilator),
) -> dict[str, Any]:
    """
    Returns full candidate proctoring audit trail (strictly tenant-scoped).
    """
    session_result = await db.execute(
        select(ExamSession).where(ExamSession.id == session_id)
    )
    session = session_result.scalar_one_or_none()
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Candidate session {session_id} not found.",
        )

    student_result = await db.execute(
        select(Student).where(Student.id == session.student_id)
    )
    student = student_result.scalar_one_or_none()

    tenant_id = require_tenant_institute_id(admin)
    record_institute_id = session.institute_id or (student.institute_id if student else None)
    if tenant_id is not None and record_institute_id is not None and record_institute_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Session belongs to another coaching institute.",
        )

    logs_result = await db.execute(
        select(ExamLog)
        .where(ExamLog.session_id == session_id)
        .order_by(ExamLog.timestamp.desc())
    )
    logs = logs_result.scalars().all()

    timeline = []
    violation_counts: dict[str, int] = {}

    for log in logs:
        violation_counts[log.event_type] = violation_counts.get(log.event_type, 0) + 1

        parsed_details = {}
        if log.details:
            try:
                parsed_details = json.loads(log.details)
            except Exception:
                parsed_details = {"raw": log.details}

        timeline.append({
            "id": log.id,
            "timestamp": log.timestamp.isoformat(),
            "violationType": log.event_type,
            "confidence": parsed_details.get("confidence", 0.95),
            "snapshot": parsed_details.get("snapshot"),
            "currentScore": parsed_details.get("currentScore", 100),
            "penaltyApplied": parsed_details.get("penaltyApplied", DEFAULT_PENALTY_WEIGHTS.get(log.event_type, 10)),
            "reviewStatus": log.review_status or parsed_details.get("reviewStatus", "PENDING"),
            "examinerNotes": parsed_details.get("examinerNotes"),
            "metadata": parsed_details.get("metadata", {}),
        })

    verified_trust_score = calculate_trust_score(violation_counts)

    return {
        "sessionId": session.id,
        "instituteId": record_institute_id,
        "candidate": {
            "id": student.id if student else None,
            "name": student.name if student else "Unknown Candidate",
            "email": student.email if student else "N/A",
            "rollNo": student.roll_no if student else "N/A",
        },
        "session": {
            "startTime": session.start_time.isoformat() if session.start_time else None,
            "endTime": session.end_time.isoformat() if session.end_time else None,
            "status": session.status,
            "isFrozen": session.is_frozen,
            "ipAddress": session.ip_address,
            "location": session.location,
            "networkIsp": session.network_isp,
        },
        "trustScore": verified_trust_score,
        "integrityStatus": (
            "SAFE" if verified_trust_score >= 80 else "SUSPICIOUS" if verified_trust_score >= 50 else "CRITICAL"
        ),
        "totalViolations": len(timeline),
        "violationCounts": violation_counts,
        "timeline": timeline,
    }


@router.post("/violations/{violation_id}/review")
async def review_violation_action(
    violation_id: int,
    payload: ViolationReviewPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_invigilator),
) -> dict[str, Any]:
    """
    Allows examiner to confirm or dismiss flagged events with audit trail.
    """
    action_clean = payload.action.strip().upper()
    if action_clean not in {"CONFIRMED", "DISMISSED", "PENDING"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="action must be one of: CONFIRMED, DISMISSED, PENDING.",
        )

    result = await db.execute(select(ExamLog).where(ExamLog.id == violation_id))
    log = result.scalar_one_or_none()
    if not log:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Violation record {violation_id} not found.",
        )

    tenant_id = require_tenant_institute_id(admin)
    record_institute_id = log.institute_id
    if record_institute_id is None:
        student = await db.get(Student, log.student_id)
        record_institute_id = student.institute_id if student else None
    if tenant_id is not None and record_institute_id is not None and record_institute_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Violation belongs to another coaching institute.",
        )

    parsed_details = {}
    if log.details:
        try:
            parsed_details = json.loads(log.details)
        except Exception:
            parsed_details = {}

    now = datetime.now(timezone.utc)
    parsed_details["reviewStatus"] = action_clean
    parsed_details["examinerNotes"] = payload.examinerNotes
    parsed_details["reviewedAt"] = now.isoformat()
    parsed_details["reviewedBy"] = str(admin.get("sub") or "admin")

    log.review_status = action_clean
    log.reviewed_by_user_id = int(admin["user_id"]) if admin.get("user_id") else None
    log.reviewed_at = now
    log.details = json.dumps(parsed_details, separators=(",", ":"))

    await record_audit_log(
        db,
        action="PROCTOR_VIOLATION_REVIEWED",
        resource_type="exam_log",
        resource_id=log.id,
        actor_user_id=int(admin["user_id"]) if admin.get("user_id") else None,
        actor_identifier=str(admin.get("sub") or "admin"),
        actor_role=str(admin.get("role") or "admin"),
        institute_id=record_institute_id,
        details={"reviewStatus": action_clean, "notes": payload.examinerNotes},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()

    return {
        "status": "updated",
        "violationId": violation_id,
        "reviewStatus": action_clean,
        "examinerNotes": payload.examinerNotes,
    }


@router.get("/events/stream/{exam_id}")
async def stream_proctor_events(
    exam_id: str,
    request: Request,
    ticket: str | None = Query(default=None),
    subject: dict[str, Any] | None = Depends(get_optional_subject),
) -> StreamingResponse:
    """
    Authenticated Server-Sent Events (SSE) channel for real-time examiner monitoring.
    Requires either a single-use WS/SSE ticket or a valid Admin/Invigilator JWT.
    """
    claims = consume_ws_ticket(ticket) if ticket else subject
    if not claims or claims.get("role") not in INVIGILATOR_ROLES:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to stream live proctoring events.",
        )

    caller_institute_id = (
        None if is_super_admin_subject(claims) else get_subject_institute_id(claims)
    )

    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    if exam_id not in EXAMINER_EVENT_QUEUES:
        EXAMINER_EVENT_QUEUES[exam_id] = []
    EXAMINER_EVENT_QUEUES[exam_id].append(queue)

    async def event_generator() -> AsyncGenerator[str, None]:
        try:
            yield f"data: {json.dumps({'type': 'CONNECTED', 'examId': exam_id})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    raw_data = await asyncio.wait_for(queue.get(), timeout=20.0)
                    if caller_institute_id is not None:
                        try:
                            parsed = json.loads(raw_data)
                            ev_inst = parsed.get("instituteId")
                            if ev_inst is not None and int(ev_inst) != int(caller_institute_id):
                                continue
                        except Exception:
                            pass
                    yield f"data: {raw_data}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            if exam_id in EXAMINER_EVENT_QUEUES and queue in EXAMINER_EVENT_QUEUES[exam_id]:
                EXAMINER_EVENT_QUEUES[exam_id].remove(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

