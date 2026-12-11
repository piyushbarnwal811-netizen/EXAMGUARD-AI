"""
ExamGuard AI - Live Invigilator Cockpit WebSocket & Real-Time Hub
Module 1: 1:50 Monitoring Grid, Micro-Stream Polling & Live Interventions
"""

from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Any, Dict, Set

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel

from app.core.security import (
    INVIGILATOR_ROLES,
    consume_ws_ticket,
    decode_access_token,
    get_subject_institute_id,
    is_super_admin_subject,
    issue_ws_ticket,
    require_invigilator,
    require_student,
    require_tenant_institute_id,
)
from app.db.models import ExamSession
from app.db.session import AsyncSessionLocal
from app.services.audit_service import record_audit_log

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ws", tags=["invigilator_realtime"])
rest_router = APIRouter(prefix="/v1/invigilator", tags=["invigilator_cockpit"])

# ---------------------------------------------------------------------------
# IN-MEMORY REAL-TIME HUBS (Tenant-Scoped)
# ---------------------------------------------------------------------------


class ExamSessionState:
    def __init__(
        self,
        session_id: str,
        candidate_id: str,
        roll_no: str,
        name: str,
        institute_id: int | None = None,
    ):
        self.session_id = session_id
        self.candidate_id = candidate_id
        self.roll_no = roll_no
        self.name = name
        self.institute_id = institute_id
        self.trust_score: float = 100.0
        self.latest_violation: str | None = None
        self.thumbnail_base64: str | None = None
        self.is_frozen: bool = False
        self.freeze_reason: str | None = None
        self.is_terminated: bool = False
        self.last_heartbeat: datetime = datetime.now(timezone.utc)
        self.candidate_socket: WebSocket | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "candidateId": self.candidate_id,
            "instituteId": self.institute_id,
            "rollNo": self.roll_no,
            "name": self.name,
            "trustScore": self.trust_score,
            "latestViolation": self.latest_violation,
            "thumbnailBase64": self.thumbnail_base64,
            "isFrozen": self.is_frozen,
            "freezeReason": self.freeze_reason,
            "isTerminated": self.is_terminated,
            "lastHeartbeat": self.last_heartbeat.isoformat(),
        }


class RealtimeInvigilatorHub:
    def __init__(self):
        # exam_id -> { session_id -> ExamSessionState }
        self.exam_candidates: Dict[str, Dict[str, ExamSessionState]] = {}
        # exam_id -> { ws: tenant_institute_id_or_None }
        self.invigilator_sockets: Dict[str, Dict[WebSocket, int | None]] = {}

    def get_or_create_candidate(
        self,
        exam_id: str,
        session_id: str,
        candidate_id: str,
        roll_no: str,
        name: str,
        institute_id: int | None = None,
    ) -> ExamSessionState:
        if exam_id not in self.exam_candidates:
            self.exam_candidates[exam_id] = {}
        if session_id not in self.exam_candidates[exam_id]:
            self.exam_candidates[exam_id][session_id] = ExamSessionState(
                session_id, candidate_id, roll_no, name, institute_id=institute_id
            )
        else:
            state = self.exam_candidates[exam_id][session_id]
            if candidate_id:
                state.candidate_id = candidate_id
            if roll_no:
                state.roll_no = roll_no
            if name:
                state.name = name
            if institute_id is not None:
                state.institute_id = institute_id
        return self.exam_candidates[exam_id][session_id]

    def list_candidates(
        self,
        exam_id: str,
        institute_id: int | None = None,
    ) -> list[ExamSessionState]:
        if exam_id == "ALL":
            all_states: list[ExamSessionState] = []
            for bucket in self.exam_candidates.values():
                all_states.extend(bucket.values())
        else:
            all_states = list(self.exam_candidates.get(exam_id, {}).values())

        if institute_id is not None:
            return [
                c for c in all_states
                if c.institute_id is None or int(c.institute_id) == int(institute_id)
            ]
        return all_states

    def find_candidate(self, exam_id: str, session_id: str) -> ExamSessionState | None:
        direct = self.exam_candidates.get(exam_id, {}).get(session_id)
        if direct is not None or exam_id != "ALL":
            return direct
        for bucket in self.exam_candidates.values():
            if session_id in bucket:
                return bucket[session_id]
        return None

    def register_invigilator(
        self, exam_id: str, ws: WebSocket, institute_id: int | None = None
    ):
        if exam_id not in self.invigilator_sockets:
            self.invigilator_sockets[exam_id] = {}
        self.invigilator_sockets[exam_id][ws] = institute_id

    def unregister_invigilator(self, exam_id: str, ws: WebSocket):
        if exam_id in self.invigilator_sockets:
            self.invigilator_sockets[exam_id].pop(ws, None)

    async def broadcast_to_invigilators(
        self,
        exam_id: str,
        message: dict[str, Any],
        institute_id: int | None = None,
    ):
        """Dispatches real-time update to tenant-authorized invigilator cockpit screens."""
        target_buckets = [exam_id] if exam_id == "ALL" else [exam_id, "ALL"]
        payload_text = json.dumps(message)

        for bucket_id in target_buckets:
            socket_map = dict(self.invigilator_sockets.get(bucket_id, {}))
            dead_sockets = []
            for ws, ws_institute_id in socket_map.items():
                if (
                    ws_institute_id is not None
                    and institute_id is not None
                    and int(ws_institute_id) != int(institute_id)
                ):
                    continue
                try:
                    await ws.send_text(payload_text)
                except Exception:
                    dead_sockets.append(ws)
            for dead in dead_sockets:
                self.unregister_invigilator(bucket_id, dead)

    async def send_to_candidate(self, exam_id: str, session_id: str, message: dict[str, Any]) -> bool:
        """Sends targeted command directly to student's browser socket."""
        state = self.find_candidate(exam_id, session_id)
        if state and state.candidate_socket:
            try:
                await state.candidate_socket.send_text(json.dumps(message))
                return True
            except Exception as e:
                logger.warning(f"Failed to deliver command to candidate {session_id}: {e}")
                return False
        return False


hub = RealtimeInvigilatorHub()

AUTO_WARNING_MESSAGES: dict[str, str] = {
    "MOBILE_PHONE_DETECTED": "Warning: Mobile phone or electronic device detected. Keep devices away from the exam area immediately.",
    "MOBILE_DEVICE_DETECTED": "Warning: Mobile phone or electronic device detected. Keep devices away from the exam area immediately.",
    "SECONDARY_PHONE_CHEATING": "Warning: Secondary mobile device detected. Remove unauthorized devices immediately.",
    "MULTIPLE_FACES": "Warning: Multiple faces detected in your camera view. Ensure you are alone in the room.",
    "LOOKING_AWAY": "Warning: Please keep your eyes and face focused on the exam screen.",
    "FACE_MISSING": "Warning: Your face is not visible to the camera. Please remain clearly seated in front of your webcam.",
    "SCREENSHOT_ATTEMPT": "Warning: Screenshot or screen capture is strictly prohibited during this exam.",
    "TAB_SWITCH": "Warning: Tab switching is not allowed. Stay on the exam tab.",
    "WINDOW_BLUR": "Warning: Do not switch applications or windows during the exam.",
    "FULLSCREEN_EXIT": "Warning: Fullscreen mode is mandatory. Please return to fullscreen immediately.",
    "COPY_PASTE": "Warning: Copy and paste is disabled during this exam.",
    "BACK_NAVIGATION": "Warning: Browser navigation away from the exam is not permitted.",
    "BLOCKED_KEY": "Warning: Restricted keyboard shortcut detected. Focus on the exam.",
}


async def dispatch_auto_warning(
    *,
    exam_id: str,
    session_id: str,
    violation_type: str,
    message: str | None = None,
) -> tuple[bool, str]:
    """Build an automatic spoken/visual warning for a violation and push it over WS."""
    vtype = (violation_type or "").strip().upper()
    resolved_msg = message or AUTO_WARNING_MESSAGES.get(
        vtype,
        f"Warning: {vtype.replace('_', ' ').title() or 'Exam rule violation'} detected. Please focus on your exam.",
    )
    await hub.send_to_candidate(
        exam_id or "ALL",
        session_id,
        {
            "type": "TRIGGER_AUDIO_ALERT",
            "sessionId": session_id,
            "message": resolved_msg,
            "autoTriggered": True,
            "violationType": vtype,
        },
    )
    return True, resolved_msg


def _authenticate_ws_claims(
    ticket: str | None,
    token: str | None,
) -> dict[str, Any] | None:
    if ticket:
        claims = consume_ws_ticket(ticket)
        if claims:
            return claims
    if token:
        try:
            return decode_access_token(token)
        except Exception:
            return None
    return None


def _can_manage_candidate(
    cand_state: ExamSessionState | None,
    caller_institute_id: int | None,
) -> bool:
    if caller_institute_id is None or cand_state is None or cand_state.institute_id is None:
        return True
    return int(cand_state.institute_id) == int(caller_institute_id)


async def _persist_intervention_and_audit(
    *,
    session_id: str,
    action: str,
    actor_identifier: str,
    actor_role: str,
    actor_institute_id: int | None,
    reason: str | None = None,
    is_frozen: bool | None = None,
) -> None:
    async with AsyncSessionLocal() as db:
        try:
            if str(session_id).isdigit():
                sess = await db.get(ExamSession, int(session_id))
                if sess:
                    if is_frozen is not None:
                        sess.is_frozen = is_frozen
                        sess.freeze_reason = reason if is_frozen else None
                        sess.status = "FROZEN" if is_frozen else "IN_PROGRESS"
                    if action == "TERMINATE":
                        sess.status = "TERMINATED"
                        if sess.end_time is None:
                            sess.end_time = datetime.now(timezone.utc)
            await record_audit_log(
                db,
                action=f"INVIGILATOR_{action}",
                resource_type="exam_session",
                resource_id=session_id,
                actor_identifier=actor_identifier,
                actor_role=actor_role,
                institute_id=actor_institute_id,
                details={"reason": reason},
                commit=True,
            )
        except Exception:
            await db.rollback()
            logger.warning("Failed to persist intervention audit", exc_info=True)


# ---------------------------------------------------------------------------
# WEBSOCKET ENDPOINT: Invigilator Cockpit & Authenticated Candidate Socket
# ---------------------------------------------------------------------------
@router.websocket("/invigilator/{exam_id}")
async def websocket_invigilator_endpoint(
    websocket: WebSocket,
    exam_id: str,
    role: str = Query("invigilator"),
    session_id: str = Query(""),
    candidate_id: str = Query(""),
    roll_no: str = Query(""),
    name: str = Query(""),
    token: str | None = Query(None),
    ticket: str | None = Query(None),
):
    await websocket.accept()
    claims = _authenticate_ws_claims(ticket, token)

    if role == "invigilator":
        if not claims:
            logger.warning("Invigilator WS rejected: Missing or invalid authentication credential.")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        user_role = claims.get("role")
        if user_role not in INVIGILATOR_ROLES:
            logger.warning("Invigilator WS rejected: Role '%s' not authorized.", user_role)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        allowed_exams = claims.get("allowed_exams")
        token_exam_id = claims.get("exam_id")
        if allowed_exams and "*" not in allowed_exams and exam_id != "ALL" and exam_id not in allowed_exams:
            logger.warning("Invigilator WS rejected: Exam '%s' not in allowed exams.", exam_id)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if token_exam_id and token_exam_id != "*" and exam_id != "ALL" and token_exam_id != exam_id:
            logger.warning("Invigilator WS rejected: Token exam mismatch.")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        caller_institute_id = (
            None if is_super_admin_subject(claims) else get_subject_institute_id(claims)
        )
        actor_identifier = str(claims.get("sub") or "invigilator")

        hub.register_invigilator(exam_id, websocket, institute_id=caller_institute_id)
        try:
            existing_candidates = [
                c.to_dict() for c in hub.list_candidates(exam_id, institute_id=caller_institute_id)
            ]
            await websocket.send_text(json.dumps({
                "type": "INITIAL_MATRIX_STATE",
                "examId": exam_id,
                "candidates": existing_candidates,
            }))

            while True:
                data = await websocket.receive_text()
                msg = json.loads(data)
                event_type = msg.get("type")
                target_session = msg.get("sessionId")
                cand_state = hub.find_candidate(exam_id, target_session) if target_session else None

                if target_session and not _can_manage_candidate(cand_state, caller_institute_id):
                    continue

                if event_type == "TRIGGER_AUDIO_ALERT" and target_session:
                    warning_msg = msg.get("message", "Keep your eyes on the screen.")
                    await hub.send_to_candidate(exam_id, target_session, {
                        "type": "TRIGGER_AUDIO_ALERT",
                        "sessionId": target_session,
                        "audioBase64": msg.get("audioBase64"),
                        "audioBufferUrl": msg.get("audioBufferUrl"),
                        "message": warning_msg,
                    })
                    await _persist_intervention_and_audit(
                        session_id=target_session,
                        action="WARN",
                        actor_identifier=actor_identifier,
                        actor_role=str(user_role),
                        actor_institute_id=caller_institute_id,
                        reason=warning_msg,
                    )

                elif event_type == "TOGGLE_SESSION_FREEZE" and target_session:
                    is_frozen = bool(msg.get("isFrozen", True))
                    reason = msg.get("reason", "Integrity check in progress")
                    if cand_state:
                        cand_state.is_frozen = is_frozen
                        cand_state.freeze_reason = reason

                    await hub.send_to_candidate(exam_id, target_session, {
                        "type": "TOGGLE_SESSION_FREEZE",
                        "sessionId": target_session,
                        "isFrozen": is_frozen,
                        "reason": reason,
                    })
                    await hub.broadcast_to_invigilators(exam_id, {
                        "type": "CANDIDATE_FREEZE_UPDATED",
                        "sessionId": target_session,
                        "isFrozen": is_frozen,
                        "reason": reason,
                    }, institute_id=caller_institute_id)
                    await _persist_intervention_and_audit(
                        session_id=target_session,
                        action="FREEZE" if is_frozen else "UNFREEZE",
                        actor_identifier=actor_identifier,
                        actor_role=str(user_role),
                        actor_institute_id=caller_institute_id,
                        reason=reason,
                        is_frozen=is_frozen,
                    )

                elif event_type == "FORCE_TERMINATE" and target_session:
                    reason = msg.get("reason", "Session terminated by invigilator.")
                    if cand_state:
                        cand_state.is_terminated = True

                    await hub.send_to_candidate(exam_id, target_session, {
                        "type": "FORCE_TERMINATE",
                        "sessionId": target_session,
                        "reason": reason,
                    })
                    await hub.broadcast_to_invigilators(exam_id, {
                        "type": "CANDIDATE_TERMINATED",
                        "sessionId": target_session,
                        "reason": reason,
                    }, institute_id=caller_institute_id)
                    await _persist_intervention_and_audit(
                        session_id=target_session,
                        action="TERMINATE",
                        actor_identifier=actor_identifier,
                        actor_role=str(user_role),
                        actor_institute_id=caller_institute_id,
                        reason=reason,
                    )

        except WebSocketDisconnect:
            hub.unregister_invigilator(exam_id, websocket)
        except Exception as e:
            logger.error(f"Invigilator socket exception: {e}")
            hub.unregister_invigilator(exam_id, websocket)

    elif role == "candidate":
        # Candidate WebSocket MUST present a valid student ticket or student JWT
        if not claims or claims.get("role") != "student":
            logger.warning("Candidate WS rejected: Missing or invalid student token/ticket.")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        verified_sid = str(claims.get("session_id") or session_id or f"session_{id(websocket)}")
        verified_cid = str(claims.get("student_id") or candidate_id or f"cand_{id(websocket)}")
        verified_roll = str(claims.get("roll_no") or roll_no or "N/A")
        verified_name = str(claims.get("candidate_name") or name or "Candidate")
        verified_institute_id = get_subject_institute_id(claims)

        cand_state = hub.get_or_create_candidate(
            exam_id=exam_id,
            session_id=verified_sid,
            candidate_id=verified_cid,
            roll_no=verified_roll,
            name=verified_name,
            institute_id=verified_institute_id,
        )
        cand_state.candidate_socket = websocket

        try:
            while True:
                data = await websocket.receive_text()
                msg = json.loads(data)
                event_type = msg.get("type")

                if event_type == "CANDIDATE_HEARTBEAT":
                    cand_state.trust_score = float(msg.get("trustScore", cand_state.trust_score))
                    cand_state.latest_violation = msg.get("latestViolation")
                    cand_state.thumbnail_base64 = msg.get("thumbnailBase64") or cand_state.thumbnail_base64
                    cand_state.last_heartbeat = datetime.now(timezone.utc)

                    await hub.broadcast_to_invigilators(
                        exam_id,
                        {
                            "type": "CANDIDATE_HEARTBEAT",
                            "candidate": cand_state.to_dict(),
                        },
                        institute_id=verified_institute_id,
                    )

        except WebSocketDisconnect:
            if cand_state.candidate_socket == websocket:
                cand_state.candidate_socket = None
        except Exception as e:
            logger.error(f"Candidate socket exception: {e}")
            if cand_state.candidate_socket == websocket:
                cand_state.candidate_socket = None
    else:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)


# ---------------------------------------------------------------------------
# REST TICKETS & INTERVENTION FALLBACK ENDPOINTS
# ---------------------------------------------------------------------------
class InterveneRequest(BaseModel):
    action: str  # "WARN", "FREEZE", "UNFREEZE", "TERMINATE"
    sessionId: str
    message: str | None = None
    reason: str | None = None
    audioBase64: str | None = None


@rest_router.post("/ws-ticket")
async def create_invigilator_ws_ticket(
    exam_id: str = Query(default="ALL"),
    admin: dict[str, Any] = Depends(require_invigilator),
) -> dict[str, Any]:
    """Issues a short-lived, single-use WebSocket/SSE ticket so long-lived JWTs never appear in URLs."""
    ticket = issue_ws_ticket(
        {
            "sub": admin.get("sub"),
            "user_id": admin.get("user_id"),
            "role": admin.get("role"),
            "is_super_admin": admin.get("is_super_admin", False),
            "institute_id": admin.get("institute_id"),
            "allowed_exams": admin.get("allowed_exams", ["*"]),
            "exam_id": exam_id,
        }
    )
    return {"ticket": ticket, "examId": exam_id, "expiresInSeconds": 60}


@rest_router.post("/candidate-ws-ticket")
async def create_candidate_ws_ticket(
    student: dict[str, Any] = Depends(require_student),
) -> dict[str, Any]:
    """Issues a short-lived, single-use candidate WebSocket ticket bound to student claims."""
    ticket = issue_ws_ticket(
        {
            "sub": student.get("sub"),
            "role": "student",
            "student_id": student.get("student_id"),
            "institute_id": student.get("institute_id"),
            "session_id": student.get("session_id"),
            "roll_no": student.get("roll_no"),
            "candidate_name": student.get("candidate_name"),
        }
    )
    return {"ticket": ticket, "expiresInSeconds": 60}


@rest_router.get("/{exam_id}/matrix")
async def get_live_matrix_snapshot(
    exam_id: str,
    admin: dict[str, object] = Depends(require_invigilator),
):
    """Returns the current active candidate matrix state scoped to caller's institute."""
    tenant_id = require_tenant_institute_id(admin)
    candidates = [c.to_dict() for c in hub.list_candidates(exam_id, institute_id=tenant_id)]
    return {
        "examId": exam_id,
        "totalActive": len(candidates),
        "candidates": candidates,
    }


@rest_router.post("/{exam_id}/intervene")
async def execute_live_intervention(
    exam_id: str,
    payload: InterveneRequest,
    admin: dict[str, object] = Depends(require_invigilator),
):
    """REST endpoint to trigger live voice warning, screen freeze, or disqualification."""
    action = payload.action.upper()
    session_id = payload.sessionId
    tenant_id = require_tenant_institute_id(admin)
    cand_state = hub.find_candidate(exam_id, session_id)
    if not _can_manage_candidate(cand_state, tenant_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Candidate belongs to another coaching institute.",
        )

    actor_identifier = str(admin.get("sub") or "admin")
    actor_role = str(admin.get("role") or "admin")

    if action == "WARN":
        msg = payload.message or "Warning: Maintain test integrity."
        await hub.send_to_candidate(exam_id, session_id, {
            "type": "TRIGGER_AUDIO_ALERT",
            "sessionId": session_id,
            "audioBase64": payload.audioBase64,
            "message": msg,
        })
        await _persist_intervention_and_audit(
            session_id=session_id,
            action="WARN",
            actor_identifier=actor_identifier,
            actor_role=actor_role,
            actor_institute_id=tenant_id,
            reason=msg,
        )
        return {"status": "dispatched", "action": "WARN"}

    elif action in {"FREEZE", "UNFREEZE"}:
        is_frozen = (action == "FREEZE")
        reason = payload.reason or "Investigating suspected irregularity."
        if cand_state:
            cand_state.is_frozen = is_frozen
            cand_state.freeze_reason = reason

        await hub.send_to_candidate(exam_id, session_id, {
            "type": "TOGGLE_SESSION_FREEZE",
            "sessionId": session_id,
            "isFrozen": is_frozen,
            "reason": reason,
        })
        await hub.broadcast_to_invigilators(
            exam_id,
            {
                "type": "CANDIDATE_FREEZE_UPDATED",
                "sessionId": session_id,
                "isFrozen": is_frozen,
                "reason": reason,
            },
            institute_id=tenant_id,
        )
        await _persist_intervention_and_audit(
            session_id=session_id,
            action=action,
            actor_identifier=actor_identifier,
            actor_role=actor_role,
            actor_institute_id=tenant_id,
            reason=reason,
            is_frozen=is_frozen,
        )
        return {"status": "success", "isFrozen": is_frozen}

    elif action == "TERMINATE":
        reason = payload.reason or "Disqualified by Invigilator."
        if cand_state:
            cand_state.is_terminated = True

        await hub.send_to_candidate(exam_id, session_id, {
            "type": "FORCE_TERMINATE",
            "sessionId": session_id,
            "reason": reason,
        })
        await hub.broadcast_to_invigilators(
            exam_id,
            {
                "type": "CANDIDATE_TERMINATED",
                "sessionId": session_id,
                "reason": reason,
            },
            institute_id=tenant_id,
        )
        await _persist_intervention_and_audit(
            session_id=session_id,
            action="TERMINATE",
            actor_identifier=actor_identifier,
            actor_role=actor_role,
            actor_institute_id=tenant_id,
            reason=reason,
        )
        return {"status": "terminated"}

    raise HTTPException(status_code=400, detail=f"Unsupported action: {action}")

