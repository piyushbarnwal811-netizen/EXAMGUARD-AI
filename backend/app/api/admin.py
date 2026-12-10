import csv
import asyncio
import hashlib
import io
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import secrets
import string

from openpyxl.styles import Alignment, Font, PatternFill
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response as FastApiResponse
from pydantic import BaseModel, EmailStr, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.security import (
    hash_secret,
    require_admin,
    require_super_admin,
    require_tenant_institute_id,
)
from app.db.models import (
    AuditLog,
    Batch,
    CodeSubmission,
    CodingContest,
    Course,
    Exam,
    ExamLog,
    ExamSession,
    Institute,
    InstituteMembership,
    InstituteSettings,
    Question,
    Response,
    Student,
    Subject,
    User,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.schemas.coding import ExamHistoryOut
from app.schemas.student import (
    CsvUploadResult,
    InstituteCreate,
    InstituteOut,
    InstituteResetPassword,
    InviteBatchResult,
    InviteFailure,
    PinGenerationResult,
    PinRecord,
    StudentCsvRow,
    StudentImportResult,
)
from app.services.email_service import (
    send_email,
    send_smtp_batch,
    validate_email_settings,
    EmailConfigurationError,
    EmailDeliveryError,
)
from app.services.excel_service import generate_excel_report
from app.services.invite_service import (
    build_exam_invite_link,
    build_invite_email_body,
    build_invite_email_html,
    create_invite_token,
    hash_invite_token,
    send_exam_invite_email,
)
from app.services.student_import_service import (
    ImportedStudentRow,
    StudentSheetValidationError,
    parse_student_sheet,
)

class EmailTestRequest(BaseModel):
    to_email: EmailStr

router = APIRouter(prefix="/admin", tags=["admin"])
PIN_ALPHABET = string.ascii_uppercase + string.digits
ROLL_NO_SAFE = re.compile(r"[^A-Z0-9]+")
AI_CHEATING_EVENTS = {
    "FACE_MISSING",
    "LOOKING_AWAY",
    "MOBILE_PHONE_DETECTED",
    "MULTIPLE_FACES",
}

@router.post("/email-test")
async def send_test_email(
    payload: EmailTestRequest,
    _admin: dict[str, object] = Depends(require_admin),
) -> dict[str, str]:
    try:
        validate_email_settings()
        await run_in_threadpool(
            send_email,
            str(payload.to_email),
            "ExamGuard AI email delivery test",
            "This test confirms that ExamGuard AI can deliver email using its configured SMTP settings.",
        )
    except (EmailConfigurationError, EmailDeliveryError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    return {"status": "sent", "to_email": str(payload.to_email)}


@dataclass
class InviteJob:
    student: Student
    email: str
    name: str
    token: str
    expires_at: datetime
    strict_mode: bool = False


def _ensure_invite_email_configured() -> None:
    try:
        validate_email_settings()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _normalize_header(value: str) -> str:
    return value.strip().lower().replace(" ", "_").replace("-", "_")


def _normalize_csv_row(raw: dict[str, str]) -> dict[str, str]:
    return {
        _normalize_header(key): (value or "").strip()
        for key, value in raw.items()
        if key is not None
    }


def _first_value(row: dict[str, str], aliases: tuple[str, ...]) -> str:
    for alias in aliases:
        value = row.get(alias)
        if value:
            return value
    return ""


def _clean_validation_errors(exc: ValidationError) -> list[dict[str, object]]:
    return [
        {
            "loc": error.get("loc", []),
            "msg": error.get("msg", "Invalid value."),
            "type": error.get("type", "validation_error"),
        }
        for error in exc.errors()
    ]


def _new_pin(used_pins: set[str]) -> str:
    while True:
        pin = "".join(secrets.choice(PIN_ALPHABET) for _ in range(6))
        if pin not in used_pins:
            used_pins.add(pin)
            return pin


def _generated_roll_no(email: str, reserved_roll_numbers: set[str]) -> str:
    local_part = email.split("@", 1)[0].upper()
    prefix = ROLL_NO_SAFE.sub("", local_part)[:20] or "STUDENT"
    digest = hashlib.sha1(email.encode("utf-8")).hexdigest()[:8].upper()
    base = f"{prefix}-{digest}"[:50]
    candidate = base
    counter = 2

    while candidate in reserved_roll_numbers:
        suffix = f"-{counter}"
        candidate = f"{base[:50 - len(suffix)]}{suffix}"
        counter += 1

    reserved_roll_numbers.add(candidate)
    return candidate


def _queue_invites(students: list[Student], strict_mode: bool = False) -> list[InviteJob]:
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        hours=settings.EXAM_INVITE_EXPIRE_HOURS
    )
    used_hashes: set[str] = set()
    jobs: list[InviteJob] = []

    for student in students:
        while True:
            token = create_invite_token()
            token_hash = hash_invite_token(token)
            if token_hash not in used_hashes:
                used_hashes.add(token_hash)
                break

        student.invite_token_hash = token_hash
        student.invite_token_expires_at = expires_at
        student.invite_sent_at = None
        student.invite_accepted_at = None
        student.is_invite_used = False
        jobs.append(
            InviteJob(
                student=student,
                email=student.email,
                name=student.name,
                token=token,
                expires_at=expires_at,
                strict_mode=strict_mode,
            )
        )

    return jobs


async def _send_invite_jobs(jobs: list[InviteJob]) -> tuple[int, list[InviteFailure]]:
    if not jobs:
        return 0, []

    try:
        validate_email_settings()
    except RuntimeError as exc:
        return 0, [InviteFailure(email=job.email, error=str(exc)) for job in jobs]

    semaphore = asyncio.Semaphore(2)

    async def send_one(job: InviteJob) -> tuple[InviteJob, str | None]:
        invite_link = build_exam_invite_link(job.token, strict_mode=job.strict_mode)
        try:
            async with semaphore:
                if job.strict_mode:
                    await run_in_threadpool(
                        send_exam_invite_email,
                        job.email,
                        job.name,
                        invite_link,
                        job.expires_at,
                        True,
                    )
                else:
                    await run_in_threadpool(
                        send_exam_invite_email,
                        job.email,
                        job.name,
                        invite_link,
                        job.expires_at,
                    )
        except Exception as exc:
            return job, str(exc)
        return job, None

    outcomes = await asyncio.gather(*(send_one(job) for job in jobs))
    sent = 0
    failures: list[InviteFailure] = []
    now = datetime.now(timezone.utc)

    for job, error in outcomes:
        if error:
            failures.append(InviteFailure(email=job.email, error=error))
            if job.student:
                job.student.invite_status = "FAILED"
        else:
            if job.student:
                job.student.invite_sent_at = now
                job.student.invite_status = "SENT"
            sent += 1

    return sent, failures




async def _upsert_imported_students(
    rows: list[ImportedStudentRow],
    db: AsyncSession,
    institute_id: int | None = None,
) -> tuple[int, int, list[Student]]:
    emails = [str(row.email) for row in rows]
    existing_by_email: dict[str, Student] = {}
    email_result = await db.execute(
        select(Student).where(func.lower(Student.email).in_(emails))
    )
    for student in email_result.scalars().all():
        email = student.email.strip().lower()
        if email in existing_by_email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Multiple existing students use email {email}.",
            )
        if institute_id is not None and student.institute_id is not None and student.institute_id != institute_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Student email {email} belongs to another coaching institute.",
            )
        existing_by_email[email] = student

    provided_roll_numbers = [row.roll_no for row in rows if row.roll_no]
    existing_by_roll: dict[str, Student] = {}
    if provided_roll_numbers:
        roll_result = await db.execute(
            select(Student).where(Student.roll_no.in_(provided_roll_numbers))
        )
        for student in roll_result.scalars().all():
            if institute_id is not None and student.institute_id is not None and student.institute_id != institute_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Roll number {student.roll_no} belongs to another coaching institute.",
                )
            existing_by_roll[student.roll_no] = student

    roll_result = await db.execute(select(Student.roll_no))
    reserved_roll_numbers = set(roll_result.scalars().all())

    inserted = 0
    updated = 0
    imported_students: list[Student] = []

    for row in rows:
        email = str(row.email)
        existing = existing_by_email.get(email)

        if row.roll_no:
            roll_owner = existing_by_roll.get(row.roll_no)
            if roll_owner and existing and roll_owner.id != existing.id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Row {row.row_number} email and roll_no belong to "
                        "different existing students."
                    ),
                )
            if roll_owner and not existing:
                existing = roll_owner

        if existing:
            existing.name = row.name
            existing.email = email
            existing.invite_status = "PENDING"
            if existing.institute_id is None and institute_id is not None:
                existing.institute_id = institute_id
            if row.roll_no and existing.roll_no != row.roll_no:
                reserved_roll_numbers.discard(existing.roll_no)
                existing.roll_no = row.roll_no
                reserved_roll_numbers.add(row.roll_no)
                existing_by_roll[row.roll_no] = existing
            existing_by_email[email] = existing
            imported_students.append(existing)
            updated += 1
            continue

        roll_no = row.roll_no or _generated_roll_no(email, reserved_roll_numbers)
        if row.roll_no:
            reserved_roll_numbers.add(roll_no)

        student = Student(
            institute_id=institute_id,
            roll_no=roll_no,
            name=row.name,
            email=email,
            secret_pin=None,
            is_pin_used=False,
            invite_status="PENDING",
        )
        db.add(student)
        existing_by_email[email] = student
        existing_by_roll[roll_no] = student
        imported_students.append(student)
        inserted += 1

    return inserted, updated, imported_students


_ILLEGAL_EXCEL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _excel_safe(value: object) -> object:
    if isinstance(value, str):
        return _ILLEGAL_EXCEL_CHARS_RE.sub("", value)
    return value


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.isoformat(timespec="seconds")


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _contest_status(contest: CodingContest, now: datetime) -> str:
    start_time = _as_aware_utc(contest.start_time)
    end_time = _as_aware_utc(contest.end_time)
    if now < start_time:
        return "LOCKED"
    if now < end_time:
        return "ACTIVE"
    return "ENDED"


def _report_filename(contest: CodingContest | None = None) -> str:
    if contest is None:
        return "Exam_Report.xlsx"

    safe_title = re.sub(r"[^A-Za-z0-9]+", "_", contest.title).strip("_")
    safe_title = safe_title[:48] or "Exam"
    start_date = _as_aware_utc(contest.start_time).strftime("%Y%m%d_%H%M")
    return f"Exam_Report_{contest.id}_{safe_title}_{start_date}.xlsx"


def _log_details(log: ExamLog | None) -> dict[str, object]:
    if not log or not log.details:
        return {}
    try:
        loaded = json.loads(log.details)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _nested_details(details: dict[str, object]) -> dict[str, object]:
    nested = details.get("details")
    return nested if isinstance(nested, dict) else {}


def _client_time(details: dict[str, object]) -> str:
    nested = _nested_details(details)
    return str(details.get("client_timestamp") or nested.get("client_local_timestamp") or "")


def _client_timezone(details: dict[str, object]) -> str:
    nested = _nested_details(details)
    return str(nested.get("client_timezone") or details.get("client_timezone") or "")


def _cheat_direction(details: dict[str, object]) -> str:
    nested = _nested_details(details)
    return str(nested.get("direction") or details.get("direction") or "")


def _build_report_rows(
    students: list[Student],
    sessions: list[ExamSession],
    responses: list[tuple[Response, Question]],
    logs: list[ExamLog],
    questions: list[Question],
    submissions: list[CodeSubmission] | None = None,
    contest: CodingContest | None = None,
) -> list[dict[str, object]]:
    latest_session_by_student: dict[int, ExamSession] = {}
    for session in sessions:
        current = latest_session_by_student.get(session.student_id)
        if current is None or _as_aware_utc(session.start_time) > _as_aware_utc(current.start_time):
            latest_session_by_student[session.student_id] = session

    logs_by_student: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    mobile_detected_at_by_student: dict[int, datetime] = {}
    mobile_blocked_at_by_student: dict[int, datetime] = {}
    mobile_phone_detected_at_by_student: dict[int, datetime] = {}
    mobile_phone_latest_detected_at_by_student: dict[int, datetime] = {}
    ai_logs_by_student: dict[int, list[ExamLog]] = defaultdict(list)
    for log in logs:
        logs_by_student[log.student_id][log.event_type] += 1
        if log.event_type == "MOBILE_DEVICE_DETECTED":
            current = mobile_detected_at_by_student.get(log.student_id)
            if current is None or _as_aware_utc(log.timestamp) < _as_aware_utc(current):
                mobile_detected_at_by_student[log.student_id] = log.timestamp
        if log.event_type == "MOBILE_DEVICE_BLOCKED":
            current = mobile_blocked_at_by_student.get(log.student_id)
            if current is None or _as_aware_utc(log.timestamp) < _as_aware_utc(current):
                mobile_blocked_at_by_student[log.student_id] = log.timestamp
        if log.event_type == "MOBILE_PHONE_DETECTED":
            first = mobile_phone_detected_at_by_student.get(log.student_id)
            latest = mobile_phone_latest_detected_at_by_student.get(log.student_id)
            if first is None or _as_aware_utc(log.timestamp) < _as_aware_utc(first):
                mobile_phone_detected_at_by_student[log.student_id] = log.timestamp
            if latest is None or _as_aware_utc(log.timestamp) > _as_aware_utc(latest):
                mobile_phone_latest_detected_at_by_student[log.student_id] = log.timestamp
        if log.event_type in AI_CHEATING_EVENTS:
            ai_logs_by_student[log.student_id].append(log)

    responses_by_student: dict[int, list[tuple[Response, Question]]] = defaultdict(list)
    for response, question in responses:
        responses_by_student[response.student_id].append((response, question))

    latest_submission_by_student: dict[int, CodeSubmission] = {}
    submission_count_by_student: dict[int, int] = defaultdict(int)
    for submission in submissions or []:
        submission_count_by_student[submission.student_id] += 1
        current = latest_submission_by_student.get(submission.student_id)
        if current is None or _as_aware_utc(submission.submitted_at) > _as_aware_utc(current.submitted_at):
            latest_submission_by_student[submission.student_id] = submission

    question_ids = [question.id for question in questions]
    total_questions = len(question_ids)
    rows: list[dict[str, object]] = []

    for student in students:
        latest_session = latest_session_by_student.get(student.id)
        student_responses = responses_by_student.get(student.id, [])
        correct_count = sum(
            1
            for response, question in student_responses
            if response.selected_option.upper() == question.correct_option.upper()
        )

        row: dict[str, object] = {
            "roll_no": student.roll_no,
            "name": student.name,
            "email": student.email,
            "pin_used": student.is_pin_used,
            "invite_sent_at": _iso(student.invite_sent_at),
            "invite_accepted_at": _iso(student.invite_accepted_at),
            "invite_expires_at": _iso(student.invite_token_expires_at),
            "score": correct_count,
            "total_questions": total_questions,
            "score_percent": round((correct_count / total_questions) * 100, 2)
            if total_questions
            else 0,
            "ip_address": latest_session.ip_address if latest_session else "",
            "location": latest_session.location if latest_session else "",
            "network_isp": latest_session.network_isp if latest_session else "",
            "latest_session_id": latest_session.id if latest_session else "",
            "exam_start_time": _iso(latest_session.start_time if latest_session else None),
            "exam_end_time": _iso(latest_session.end_time if latest_session else None),
            "tab_switch_count": logs_by_student[student.id].get("TAB_SWITCH", 0),
            "fullscreen_exit_count": logs_by_student[student.id].get("FULLSCREEN_EXIT", 0),
            "ip_mismatch_count": logs_by_student[student.id].get("IP_MISMATCH", 0),
            "blocked_key_count": logs_by_student[student.id].get("BLOCKED_KEY", 0),
            "camera_started_count": logs_by_student[student.id].get("CAMERA_STARTED", 0),
            "camera_error_count": logs_by_student[student.id].get("CAMERA_ERROR", 0),
            "focus_lost_count": logs_by_student[student.id].get("FOCUS_LOST", 0),
            "mobile_device_detected_count": logs_by_student[student.id].get(
                "MOBILE_DEVICE_DETECTED",
                0,
            ),
            "mobile_device_blocked_count": logs_by_student[student.id].get(
                "MOBILE_DEVICE_BLOCKED",
                0,
            ),
            "mobile_device_first_detected_at": _iso(
                mobile_detected_at_by_student.get(student.id)
            ),
            "mobile_device_first_blocked_at": _iso(
                mobile_blocked_at_by_student.get(student.id)
            ),
            "mobile_phone_camera_detected": "YES"
            if logs_by_student[student.id].get("MOBILE_PHONE_DETECTED", 0)
            else "NO",
            "mobile_phone_camera_detection_count": logs_by_student[student.id].get(
                "MOBILE_PHONE_DETECTED",
                0,
            ),
            "mobile_phone_camera_first_detected_at": _iso(
                mobile_phone_detected_at_by_student.get(student.id)
            ),
            "mobile_phone_camera_latest_detected_at": _iso(
                mobile_phone_latest_detected_at_by_student.get(student.id)
            ),
        }

        if contest:
            row.update(
                {
                    "exam_id": contest.id,
                    "exam_title": contest.title,
                    "exam_scheduled_start": _iso(_as_aware_utc(contest.start_time)),
                    "exam_scheduled_end": _iso(_as_aware_utc(contest.end_time)),
                }
            )

        if submissions is not None:
            latest_submission = latest_submission_by_student.get(student.id)
            row.update(
                {
                    "coding_attempts": submission_count_by_student.get(student.id, 0),
                    "latest_code_submission_id": latest_submission.id
                    if latest_submission
                    else "",
                    "coding_submitted_at": _iso(
                        latest_submission.submitted_at if latest_submission else None
                    ),
                    "coding_language": latest_submission.language
                    if latest_submission
                    else "",
                    "coding_status": latest_submission.status
                    if latest_submission
                    else "NOT_SUBMITTED",
                    "coding_score": latest_submission.score if latest_submission else 0,
                    "coding_passed_cases": latest_submission.passed_cases
                    if latest_submission
                    else 0,
                    "coding_total_cases": latest_submission.total_cases
                    if latest_submission
                    else 0,
                    "coding_auto_submitted": latest_submission.is_auto_submitted
                    if latest_submission
                    else False,
                    "exam_score": latest_submission.score if latest_submission else 0,
                    "exam_result_status": latest_submission.status
                    if latest_submission
                    else "NOT_SUBMITTED",
                }
            )

        ai_logs = ai_logs_by_student.get(student.id, [])
        first_ai_log = ai_logs[0] if ai_logs else None
        latest_ai_log = ai_logs[-1] if ai_logs else None
        first_ai_details = _log_details(first_ai_log)
        latest_ai_details = _log_details(latest_ai_log)
        row.update(
            {
                "ai_cheating_detected_count": len(ai_logs),
                "looking_away_count": logs_by_student[student.id].get("LOOKING_AWAY", 0),
                "face_missing_count": logs_by_student[student.id].get("FACE_MISSING", 0),
                "multiple_faces_count": logs_by_student[student.id].get("MULTIPLE_FACES", 0),
                "ai_first_event_type": first_ai_log.event_type if first_ai_log else "",
                "ai_first_server_time": _iso(first_ai_log.timestamp if first_ai_log else None),
                "ai_first_client_time": _client_time(first_ai_details),
                "ai_first_client_timezone": _client_timezone(first_ai_details),
                "ai_first_direction": _cheat_direction(first_ai_details),
                "ai_latest_event_type": latest_ai_log.event_type if latest_ai_log else "",
                "ai_latest_server_time": _iso(
                    latest_ai_log.timestamp if latest_ai_log else None
                ),
                "ai_latest_client_time": _client_time(latest_ai_details),
                "ai_latest_client_timezone": _client_timezone(latest_ai_details),
                "ai_latest_direction": _cheat_direction(latest_ai_details),
            }
        )

        response_by_question = {
            response.question_id: response
            for response, _question in student_responses
        }
        for question_id in question_ids:
            response = response_by_question.get(question_id)
            row[f"Q{question_id}_selected_option"] = (
                response.selected_option if response else ""
            )
            row[f"Q{question_id}_submitted_at"] = _iso(response.timestamp if response else None)

        rows.append(row)

    return rows


@router.post("/import-students", response_model=None)
async def import_students_sheet(
    file: UploadFile = File(...),
    send_invites: bool = Form(True),
    strict_mode: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
):
    tenant_id = require_tenant_institute_id(admin)
    settings = get_settings()
    try:
        if not file.filename:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please upload a student sheet.",
            )

        content = await file.read()
        if len(content) > settings.MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Uploaded student sheet exceeds 10 MB limit.",
            )
        try:
            rows = await run_in_threadpool(parse_student_sheet, content, file.filename)
        except StudentSheetValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"message": exc.message, "errors": exc.errors},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        seen_emails = set()
        dedup_rows = []
        for row in rows:
            email_key = str(row.email).strip().lower()
            if not email_key:
                continue
            if email_key in seen_emails:
                continue
            seen_emails.add(email_key)
            dedup_rows.append(row)

        inserted, updated, students = await _upsert_imported_students(
            dedup_rows, db, institute_id=tenant_id
        )

        invite_jobs = _queue_invites(students, strict_mode=strict_mode) if send_invites else []

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            for stu in students:
                if stu.id is None:
                    result = await db.execute(
                        select(Student).where(func.lower(Student.email) == stu.email.lower())
                    )
                    existing = result.scalars().first()
                    if existing:
                        existing.name = stu.name
                        existing.roll_no = stu.roll_no
                        students[students.index(stu)] = existing
                        updated += 1
                        inserted -= 1
            await db.commit()

        sent = 0
        failures: list[InviteFailure] = []
        if invite_jobs:
            sent, failures = await _send_invite_jobs(invite_jobs)
            await db.commit()

        return {
            "status": "success",
            "message": "Students imported successfully. Invite delivery results are included below.",
            "inserted": inserted,
            "updated": updated,
            "total_students": len(students),
            "invites_sent": sent,
            "invites_failed": len(failures),
            "failed_invites": failures,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Import failed: {exc}",
        ) from exc


@router.get("/students", response_model=None)
async def list_students(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
):
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Student).where(Student.deleted_at.is_(None)).order_by(Student.roll_no)
    if tenant_id is not None:
        stmt = stmt.where(Student.institute_id == tenant_id)
    result = await db.execute(stmt)
    students = result.scalars().all()
    output = []
    for stu in students:
        output.append(
            {
                "id": stu.id,
                "institute_id": stu.institute_id,
                "roll_no": stu.roll_no,
                "name": stu.name,
                "email": stu.email,
                "invite_status": stu.invite_status or "PENDING",
                "invite_sent_at": stu.invite_sent_at.isoformat() if stu.invite_sent_at else None,
                "is_pin_used": stu.is_pin_used,
                "is_invite_used": stu.is_invite_used,
                "status": stu.status,
            }
        )
    return output


@router.post("/students/{student_id}/resend-invite", response_model=None)
async def resend_individual_student_invite(
    student_id: int,
    strict_mode: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
):
    tenant_id = require_tenant_institute_id(admin)
    student = await db.get(Student, student_id)
    if not student:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Student not found.",
        )
    if tenant_id is not None and student.institute_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: Student belongs to another institute.",
        )

    _ensure_invite_email_configured()
    settings = get_settings()
    expires_at = datetime.now(timezone.utc) + timedelta(
        hours=settings.EXAM_INVITE_EXPIRE_HOURS
    )
    token = create_invite_token()
    token_hash = hash_invite_token(token)

    student.invite_token_hash = token_hash
    student.invite_token_expires_at = expires_at
    student.is_invite_used = False
    await db.commit()

    job = InviteJob(
        student=student,
        email=student.email,
        name=student.name,
        token=token,
        expires_at=expires_at,
        strict_mode=strict_mode,
    )
    sent, failures = await _send_invite_jobs([job])
    await db.commit()

    if failures:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send invite email to {student.email}: {failures[0].error}",
        )

    invite_link = build_exam_invite_link(token, strict_mode=strict_mode)
    return {
        "status": "success",
        "message": f"Invite email sent successfully to {student.email}.",
        "invite_link": invite_link,
        "student_id": student.id,
    }


@router.post("/send-invites", response_model=None)
async def send_student_invites(
    resend_all: bool = Query(default=False),
    strict_mode: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
):
    tenant_id = require_tenant_institute_id(admin)
    try:
        query = select(Student).where(Student.deleted_at.is_(None))
        if tenant_id is not None:
            query = query.where(Student.institute_id == tenant_id)
        if not resend_all:
            query = query.where(
                or_(
                    Student.invite_status == "PENDING",
                    Student.invite_status == "FAILED",
                    Student.invite_status.is_(None),
                )
            )
        result = await db.execute(query.order_by(Student.roll_no))
        students = result.scalars().all()
        if not students:
            return {
                "status": "warning",
                "message": "No pending students found to send invites. Please upload a student sheet first or use resend all.",
                "sent": 0,
                "failed": 0,
                "invites_sent": 0,
                "invites_failed": 0,
                "failed_invites": [],
            }

        _ensure_invite_email_configured()
        invite_jobs = _queue_invites(students, strict_mode=strict_mode)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invite generation conflicts with existing database constraints.",
            ) from exc

        sent, failures = await _send_invite_jobs(invite_jobs)
        await db.commit()

        return {
            "status": "success",
            "message": "Invite emails sent successfully.",
            "sent": sent,
            "failed": len(failures),
            "invites_sent": sent,
            "invites_failed": len(failures),
            "failed_invites": failures,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send invites: {exc}",
        ) from exc


@router.post("/upload-csv", response_model=CsvUploadResult)
async def upload_students_csv(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> CsvUploadResult:
    tenant_id = require_tenant_institute_id(admin)
    settings = get_settings()
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload a .csv file.",
        )

    content = await file.read()
    if len(content) > settings.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="CSV exceeds 10 MB limit.")
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV must be encoded as UTF-8.",
        ) from exc

    reader = csv.DictReader(io.StringIO(decoded))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV header row is missing.",
        )

    students_by_roll: dict[str, StudentCsvRow] = {}
    errors: list[dict[str, object]] = []

    for row_number, raw_row in enumerate(reader, start=2):
        row = _normalize_csv_row(raw_row)
        try:
            student = StudentCsvRow(
                row_number=row_number,
                roll_no=_first_value(row, ("roll_no", "roll", "roll_number")),
                name=_first_value(row, ("name", "student_name", "full_name")),
                email=_first_value(row, ("email", "email_id", "student_email")),
            )
        except ValidationError as exc:
            errors.append(
                {
                    "row": row_number,
                    "errors": _clean_validation_errors(exc),
                }
            )
            continue

        if student.roll_no in students_by_roll:
            errors.append(
                {
                    "row": row_number,
                    "errors": [
                        {
                            "loc": ["roll_no"],
                            "msg": f"Duplicate roll_no {student.roll_no} in CSV.",
                            "type": "duplicate_roll_no",
                        }
                    ],
                }
            )
            continue

        students_by_roll[student.roll_no] = student

    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": "Invalid student CSV rows.", "errors": errors},
        )

    if not students_by_roll:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV does not contain any student rows.",
        )

    roll_numbers = list(students_by_roll)
    result = await db.execute(select(Student).where(Student.roll_no.in_(roll_numbers)))
    existing_by_roll = {student.roll_no: student for student in result.scalars().all()}

    inserted = 0
    updated = 0

    for student_row in students_by_roll.values():
        existing = existing_by_roll.get(student_row.roll_no)
        if existing:
            if tenant_id is not None and existing.institute_id is not None and existing.institute_id != tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Roll number {student_row.roll_no} belongs to another coaching institute.",
                )
            existing.name = student_row.name
            existing.email = str(student_row.email)
            if existing.institute_id is None and tenant_id is not None:
                existing.institute_id = tenant_id
            updated += 1
        else:
            db.add(
                Student(
                    institute_id=tenant_id,
                    roll_no=student_row.roll_no,
                    name=student_row.name,
                    email=str(student_row.email),
                    secret_pin=None,
                    is_pin_used=False,
                )
            )
            inserted += 1

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Student upload conflicts with existing database constraints.",
        ) from exc

    return CsvUploadResult(
        filename=file.filename,
        inserted=inserted,
        updated=updated,
        total_students=len(students_by_roll),
    )


@router.post("/generate-pins", response_model=PinGenerationResult)
async def generate_pins(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> PinGenerationResult:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Student).where(Student.deleted_at.is_(None)).order_by(Student.roll_no)
    if tenant_id is not None:
        stmt = stmt.where(Student.institute_id == tenant_id)
    result = await db.execute(stmt)
    students = result.scalars().all()
    if not students:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload students before generating PINs.",
        )

    used_pins: set[str] = set()
    records: list[PinRecord] = []
    for student in students:
        pin = _new_pin(used_pins)
        student.secret_pin = hash_secret(pin)
        student.is_pin_used = False
        records.append(
            PinRecord(
                roll_no=student.roll_no,
                name=student.name,
                email=student.email,
                pin=pin,
            )
        )

    await db.commit()
    return PinGenerationResult(total_students=len(records), pins=records)


@router.get("/exam-history", response_model=list[ExamHistoryOut])
async def exam_history(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[ExamHistoryOut]:
    now = datetime.now(timezone.utc)
    tenant_id = require_tenant_institute_id(admin)
    history_items: list[ExamHistoryOut] = []

    contest_stmt = select(CodingContest).order_by(CodingContest.start_time.desc())
    if tenant_id is not None:
        contest_stmt = contest_stmt.where(CodingContest.institute_id == tenant_id)
    contests = (await db.execute(contest_stmt)).scalars().all()

    if contests:
        contest_ids = [contest.id for contest in contests]
        count_rows = await db.execute(
            select(
                CodeSubmission.contest_id,
                func.count(CodeSubmission.id),
                func.count(func.distinct(CodeSubmission.student_id)),
            )
            .where(CodeSubmission.contest_id.in_(contest_ids))
            .group_by(CodeSubmission.contest_id)
        )
        counts_by_contest = {
            contest_id: (int(total_submissions), int(students_submitted))
            for contest_id, total_submissions, students_submitted in count_rows.all()
        }
        for contest in contests:
            history_items.append(
                ExamHistoryOut(
                    id=contest.id,
                    title=contest.title,
                    start_time=_as_aware_utc(contest.start_time),
                    end_time=_as_aware_utc(contest.end_time),
                    is_published=contest.is_published,
                    status=_contest_status(contest, now),
                    total_submissions=counts_by_contest.get(contest.id, (0, 0))[0],
                    students_submitted=counts_by_contest.get(contest.id, (0, 0))[1],
                )
            )

    # Include persisted Exam records (MCQ & coaching exams)
    exam_stmt = select(Exam).order_by(Exam.created_at.desc())
    if tenant_id is not None:
        exam_stmt = exam_stmt.where(Exam.institute_id == tenant_id)
    persisted_exams = (await db.execute(exam_stmt)).scalars().all()
    tracked_coaching_names = set()
    for ex in persisted_exams:
        tracked_coaching_names.add(ex.coaching_name.strip().lower())
        pub_start = _as_aware_utc(ex.starts_at or ex.created_at or now)
        pub_end = _as_aware_utc(ex.ends_at) if ex.ends_at else (pub_start + timedelta(minutes=ex.duration_minutes))
        st_count = (
            await db.execute(
                select(func.count(func.distinct(ExamSession.student_id))).where(
                    or_(ExamSession.exam_id == ex.id, ExamSession.location == ex.coaching_name)
                )
            )
        ).scalar() or 0
        history_items.append(
            ExamHistoryOut(
                id=9000 + ex.id,
                title=f"📝 {ex.title} • {ex.coaching_name}",
                start_time=pub_start,
                end_time=pub_end,
                is_published=True,
                status="ACTIVE" if now < pub_end else "ENDED",
                total_submissions=st_count,
                students_submitted=st_count,
            )
        )

    # Fallback: legacy in-memory or session-location coaching assessments
    from app.api.exam import published_coaching_exams
    my_inst_name = str(admin.get("institute_name") or "").strip().lower()
    for slug, data in published_coaching_exams.items():
        coaching = str(data.get("coaching_name", "Institute")).strip()
        if tenant_id is not None and my_inst_name and coaching.lower() != my_inst_name:
            continue
        if coaching.lower() in tracked_coaching_names:
            continue
        tracked_coaching_names.add(coaching.lower())
        exam_title = str(data.get("exam_title", "Objective Assessment")).strip()
        duration_mins = int(data.get("duration_minutes", 60))
        pub_at_str = data.get("published_at")
        try:
            pub_start = datetime.fromisoformat(pub_at_str) if pub_at_str else now
        except Exception:
            pub_start = now
        pub_end = pub_start + timedelta(minutes=duration_mins)
        st_count = (
            await db.execute(
                select(func.count(func.distinct(ExamSession.student_id)))
                .where(ExamSession.location == coaching)
            )
        ).scalar() or 0
        history_items.append(
            ExamHistoryOut(
                id=9000 + (abs(hash(slug)) % 900),
                title=f"📝 {exam_title} • {coaching}",
                start_time=_as_aware_utc(pub_start),
                end_time=_as_aware_utc(pub_end),
                is_published=True,
                status="ACTIVE" if now < pub_end else "ENDED",
                total_submissions=st_count,
                students_submitted=st_count,
            )
        )

    loc_stmt = (
        select(
            ExamSession.location,
            func.min(ExamSession.start_time),
            func.max(ExamSession.start_time),
            func.count(func.distinct(ExamSession.student_id)),
        )
        .where(ExamSession.location.is_not(None))
        .group_by(ExamSession.location)
    )
    if tenant_id is not None:
        loc_stmt = loc_stmt.where(ExamSession.institute_id == tenant_id)
    for loc_name, earliest, latest, student_count in (await db.execute(loc_stmt)).all():
        if not loc_name or loc_name.strip().lower() in tracked_coaching_names:
            continue
        tracked_coaching_names.add(loc_name.strip().lower())
        history_items.append(
            ExamHistoryOut(
                id=8000 + (abs(hash(loc_name)) % 900),
                title=f"📝 Objective Assessment • {loc_name.strip()}",
                start_time=_as_aware_utc(earliest or now),
                end_time=_as_aware_utc(latest or now),
                is_published=True,
                status="ENDED",
                total_submissions=student_count,
                students_submitted=student_count,
            )
        )

    return history_items


def _format_report_worksheet(worksheet) -> None:
    if not worksheet or worksheet.max_row < 1 or worksheet.max_column < 1:
        return
    worksheet.freeze_panes = "A2"
    if worksheet.dimensions and worksheet.max_column >= 1:
        worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_view.showGridLines = False
    worksheet.row_dimensions[1].height = 30

    for cell in worksheet[1]:
        cell.fill = PatternFill(fill_type="solid", fgColor="17365D")
        cell.font = Font(color="FFFFFF", bold=True, size=10)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for column in worksheet.columns:
        column_letter = column[0].column_letter
        max_length = max(
            (len(str(cell.value)) for cell in column if cell.value is not None),
            default=0,
        )
        worksheet.column_dimensions[column_letter].width = min(max(max_length + 2, 12), 42)

    status_column = next(
        (
            cell.column
            for cell in worksheet[1]
            if cell.value == "mobile_phone_camera_detected"
        ),
        None,
    )
    if status_column is not None:
        for row in worksheet.iter_rows(min_row=2, min_col=status_column, max_col=status_column):
            cell = row[0]
            color = "FCE4D6" if cell.value == "YES" else "E2F0D9"
            cell.fill = PatternFill(fill_type="solid", fgColor=color)
            cell.font = Font(bold=True, color="9C0006" if cell.value == "YES" else "375623")
            cell.alignment = Alignment(horizontal="center")


@router.get("/export")
async def export_excel_report(
    contest_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
):
    tenant_id = require_tenant_institute_id(admin)
    # Handle synthetic coaching ExamHistory IDs (9000 + exam.id or 8000..8999 legacy coaching rows)
    if contest_id is not None and contest_id >= 8000:
        from app.api.exam import export_coaching_results

        if contest_id >= 9000:
            candidate_exam_id = contest_id - 9000
            matched_exam = await db.get(Exam, candidate_exam_id)
            if matched_exam:
                if tenant_id is not None and matched_exam.institute_id not in (None, tenant_id):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Access denied: Exam belongs to another institute.",
                    )
                return await export_coaching_results(
                    exam_id=matched_exam.id,
                    latest_only=False,
                    db=db,
                    admin=admin,
                )
        return await export_coaching_results(
            exam_id=None,
            latest_only=False,
            db=db,
            admin=admin,
        )

    contest: CodingContest | None = None
    if contest_id is not None:
        contest = await db.get(CodingContest, contest_id)
        if contest and tenant_id is not None and contest.institute_id not in (None, tenant_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Contest belongs to another institute.",
            )

    student_stmt = select(Student).where(Student.deleted_at.is_(None)).order_by(Student.roll_no)
    if tenant_id is not None:
        student_stmt = student_stmt.where(Student.institute_id == tenant_id)
    students = (await db.execute(student_stmt)).scalars().all()
    student_ids = [s.id for s in students]

    if contest:
        sess_stmt = select(ExamSession).where(
            ExamSession.start_time <= contest.end_time,
            or_(
                ExamSession.end_time.is_(None),
                ExamSession.end_time >= contest.start_time,
            ),
        )
        if tenant_id is not None:
            sess_stmt = sess_stmt.where(ExamSession.student_id.in_(student_ids)) if student_ids else sess_stmt.where(ExamSession.id == -1)
        sessions = (await db.execute(sess_stmt.order_by(ExamSession.start_time))).scalars().all()
        session_ids = [session.id for session in sessions]
        logs = (
            (
                await db.execute(
                    select(ExamLog)
                    .where(ExamLog.session_id.in_(session_ids))
                    .order_by(ExamLog.timestamp)
                )
            ).scalars().all()
            if session_ids
            else []
        )
        questions = []
        responses = []
        sub_stmt = select(CodeSubmission).where(CodeSubmission.contest_id == contest.id)
        if tenant_id is not None:
            sub_stmt = sub_stmt.where(CodeSubmission.student_id.in_(student_ids)) if student_ids else sub_stmt.where(CodeSubmission.id == -1)
        submissions = (
            await db.execute(sub_stmt.order_by(CodeSubmission.student_id, CodeSubmission.submitted_at))
        ).scalars().all()
    else:
        sess_stmt = select(ExamSession).order_by(ExamSession.start_time)
        log_stmt = select(ExamLog).order_by(ExamLog.timestamp)
        resp_stmt = (
            select(Response, Question)
            .join(Question, Response.question_id == Question.id)
            .order_by(Response.student_id, Response.question_id)
        )
        sub_stmt = select(CodeSubmission).order_by(
            CodeSubmission.student_id,
            CodeSubmission.contest_id,
            CodeSubmission.submitted_at,
        )
        if tenant_id is not None:
            if student_ids:
                sess_stmt = sess_stmt.where(ExamSession.student_id.in_(student_ids))
                log_stmt = log_stmt.where(ExamLog.student_id.in_(student_ids))
                resp_stmt = resp_stmt.where(Response.student_id.in_(student_ids))
                sub_stmt = sub_stmt.where(CodeSubmission.student_id.in_(student_ids))
            else:
                sess_stmt = sess_stmt.where(ExamSession.id == -1)
                log_stmt = log_stmt.where(ExamLog.id == -1)
                resp_stmt = resp_stmt.where(Response.id == -1)
            sub_stmt = sub_stmt.where(CodeSubmission.id == -1)

        from app.api.exam import resolve_questions_for_scope

        sessions = (await db.execute(sess_stmt)).scalars().all()
        logs = (await db.execute(log_stmt)).scalars().all()
        questions = await resolve_questions_for_scope(db, tenant_id, None)
        responses = (await db.execute(resp_stmt)).all()
        submissions = (await db.execute(sub_stmt)).scalars().all()

    rows = _build_report_rows(
        students,
        sessions,
        responses,
        logs,
        questions,
        submissions,
        contest,
    )
    safe_rows = [
        {k: _excel_safe(v) for k, v in r.items()}
        for r in rows
    ]
    filename = _report_filename(contest)
    import pandas as pd
    out = io.BytesIO()
    dataframe = (
        pd.DataFrame(safe_rows)
        if safe_rows
        else pd.DataFrame(
            columns=["roll_no", "name", "email", "score", "total_questions", "score_percent"]
        )
    )
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        dataframe.to_excel(writer, index=False)
        _format_report_worksheet(writer.sheets["Sheet1"])
    out.seek(0)

    return FastApiResponse(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


# ---------------------------------------------------------------------------
# INSTITUTES & COACHINGS MULTI-TENANCY MANAGEMENT (SUPER-ADMIN)
# ---------------------------------------------------------------------------

@router.get("/institutes", response_model=list[InstituteOut])
async def list_institutes(
    db: AsyncSession = Depends(get_db),
    _super: dict[str, object] = Depends(require_super_admin),
) -> list[InstituteOut]:
    """Lists all registered coachings and colleges for master super-admin."""
    result = await db.execute(select(Institute).order_by(Institute.id.desc()))
    institutes = result.scalars().all()
    return [
        InstituteOut(
            id=inst.id,
            name=inst.name,
            code=inst.code,
            username=inst.username,
            contact_person=inst.contact_person,
            phone=inst.phone,
            email=inst.email,
            is_active=inst.is_active,
            created_at=inst.created_at.strftime("%Y-%m-%d %H:%M") if inst.created_at else None,
        )
        for inst in institutes
    ]


@router.post("/institutes", response_model=InstituteOut, status_code=status.HTTP_201_CREATED)
async def create_institute(
    payload: InstituteCreate,
    db: AsyncSession = Depends(get_db),
    super_admin: dict[str, object] = Depends(require_super_admin),
) -> InstituteOut:
    """Creates a new coaching or college account with an assigned login ID & password."""
    clean_username = payload.username.strip().lower()
    clean_name = payload.name.strip()

    existing = await db.execute(
        select(Institute).where(
            or_(
                func.lower(Institute.username) == clean_username,
                func.lower(Institute.name) == clean_name.lower(),
            )
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Is naam ya username ka coaching account pehle se bana hua hai (Duplicate institute name or username).",
        )

    base_slug = re.sub(r"[^A-Za-z0-9]+", "-", clean_name).strip("-").upper()[:48] or "INST"
    slug_code = base_slug
    while (
        await db.execute(select(Institute.id).where(func.lower(Institute.code) == slug_code.lower()))
    ).scalar_one_or_none():
        slug_code = f"{base_slug[:40]}-{secrets.token_hex(2).upper()}"

    pw_hash = hash_secret(payload.password)
    institute = Institute(
        name=clean_name,
        code=slug_code,
        username=clean_username,
        password_hash=pw_hash,
        contact_person=payload.contact_person.strip() if payload.contact_person else None,
        phone=payload.phone.strip() if payload.phone else None,
        email=payload.email.strip().lower() if payload.email else None,
        is_active=True,
        status="ACTIVE",
    )
    db.add(institute)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate institute name, code, or username.",
        ) from exc
    db.add(InstituteSettings(institute_id=institute.id))

    user_email = (institute.email or f"{clean_username}@institute.examguard.ai").lower()
    existing_user = (
        await db.execute(
            select(User).where(
                or_(
                    func.lower(User.email) == user_email,
                    func.lower(User.username) == clean_username,
                )
            ).limit(1)
        )
    ).scalar_one_or_none()
    if not existing_user:
        user = User(
            email=user_email,
            username=clean_username,
            full_name=institute.contact_person or clean_name,
            phone=institute.phone,
            password_hash=pw_hash,
            global_role="USER",
            is_active=True,
        )
        db.add(user)
        await db.flush()
    else:
        user = existing_user
        user.password_hash = pw_hash
        user.is_active = True

    db.add(
        InstituteMembership(
            institute_id=institute.id,
            user_id=user.id,
            role="INSTITUTE_ADMIN",
            is_active=True,
        )
    )
    await record_audit_log(
        db,
        action="INSTITUTE_CREATED",
        resource_type="institute",
        resource_id=institute.id,
        actor_identifier=str(super_admin.get("sub") or "super_admin"),
        actor_role="SUPER_ADMIN",
        institute_id=institute.id,
        details={"name": clean_name, "username": clean_username},
    )
    await db.commit()
    await db.refresh(institute)

    return InstituteOut(
        id=institute.id,
        name=institute.name,
        code=institute.code,
        username=institute.username,
        contact_person=institute.contact_person,
        phone=institute.phone,
        email=institute.email,
        is_active=institute.is_active,
        created_at=institute.created_at.strftime("%Y-%m-%d %H:%M") if institute.created_at else None,
    )


@router.patch("/institutes/{institute_id}/toggle", response_model=InstituteOut)
async def toggle_institute_active(
    institute_id: int,
    db: AsyncSession = Depends(get_db),
    super_admin: dict[str, object] = Depends(require_super_admin),
) -> InstituteOut:
    """Toggles active/inactive status for a coaching account."""
    result = await db.execute(select(Institute).where(Institute.id == institute_id))
    institute = result.scalar_one_or_none()
    if not institute:
        raise HTTPException(status_code=404, detail="Institute not found.")

    institute.is_active = not institute.is_active
    institute.status = "ACTIVE" if institute.is_active else "SUSPENDED"
    await record_audit_log(
        db,
        action="INSTITUTE_TOGGLED",
        resource_type="institute",
        resource_id=institute.id,
        actor_identifier=str(super_admin.get("sub") or "super_admin"),
        actor_role="SUPER_ADMIN",
        institute_id=institute.id,
        details={"is_active": institute.is_active, "status": institute.status},
    )
    await db.commit()
    await db.refresh(institute)

    return InstituteOut(
        id=institute.id,
        name=institute.name,
        code=institute.code,
        username=institute.username,
        contact_person=institute.contact_person,
        phone=institute.phone,
        email=institute.email,
        is_active=institute.is_active,
        created_at=institute.created_at.strftime("%Y-%m-%d %H:%M") if institute.created_at else None,
    )


@router.post("/institutes/{institute_id}/reset-password")
async def reset_institute_password(
    institute_id: int,
    payload: InstituteResetPassword,
    db: AsyncSession = Depends(get_db),
    super_admin: dict[str, object] = Depends(require_super_admin),
) -> dict[str, str]:
    """Resets the password for a coaching account."""
    result = await db.execute(select(Institute).where(Institute.id == institute_id))
    institute = result.scalar_one_or_none()
    if not institute:
        raise HTTPException(status_code=404, detail="Institute not found.")

    new_hash = hash_secret(payload.new_password)
    institute.password_hash = new_hash
    user_res = await db.execute(
        select(User).where(func.lower(User.username) == institute.username.lower())
    )
    linked_user = user_res.scalar_one_or_none()
    if linked_user:
        linked_user.password_hash = new_hash

    await record_audit_log(
        db,
        action="INSTITUTE_PASSWORD_RESET",
        resource_type="institute",
        resource_id=institute.id,
        actor_identifier=str(super_admin.get("sub") or "super_admin"),
        actor_role="SUPER_ADMIN",
        institute_id=institute.id,
    )
    await db.commit()
    return {"status": "success", "message": f"Password reset successfully for {institute.name}."}


@router.delete("/institutes/{institute_id}")
async def delete_institute(
    institute_id: int,
    db: AsyncSession = Depends(get_db),
    super_admin: dict[str, object] = Depends(require_super_admin),
) -> dict[str, str]:
    """Deletes an institute account."""
    result = await db.execute(select(Institute).where(Institute.id == institute_id))
    institute = result.scalar_one_or_none()
    if not institute:
        raise HTTPException(status_code=404, detail="Institute not found.")

    inst_name = institute.name
    await db.delete(institute)
    await record_audit_log(
        db,
        action="INSTITUTE_DELETED",
        resource_type="institute",
        resource_id=institute_id,
        actor_identifier=str(super_admin.get("sub") or "super_admin"),
        actor_role="SUPER_ADMIN",
        details={"name": inst_name},
    )
    await db.commit()
    return {"status": "success", "message": f"Institute {inst_name} deleted."}


@router.get("/current-profile")
async def get_current_admin_profile(
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    """Returns the profile and role info of the currently authenticated administrator."""
    return {
        "username": admin.get("sub"),
        "role": admin.get("role"),
        "is_super_admin": admin.get("is_super_admin", False),
        "institute_id": admin.get("institute_id"),
        "institute_name": admin.get("institute_name", "Institute Administration"),
    }


# ---------------------------------------------------------------------------
# PHASE 2 & 3 FOUNDATION: STAFF RBAC, COURSES, SUBJECTS, BATCHES & AUDIT LOGS
# ---------------------------------------------------------------------------
class StaffCreateRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str
    role: str = "TEACHER"  # TEACHER | INVIGILATOR | INSTITUTE_ADMIN
    phone: str | None = None


class CourseCreateRequest(BaseModel):
    name: str
    code: str
    duration_months: int | None = None


class SubjectCreateRequest(BaseModel):
    name: str
    code: str | None = None
    course_id: int | None = None


class BatchCreateRequest(BaseModel):
    name: str
    course_id: int | None = None
    timings: str | None = None
    capacity: int | None = None


class InstituteSettingsUpdate(BaseModel):
    logo_url: str | None = None
    primary_color: str | None = None
    accent_color: str | None = None
    default_instructions: str | None = None
    result_release_policy: str | None = None
    allow_ai_debugger_in_exam: bool | None = None
    enable_parent_portal: bool | None = None
    allow_teacher_result_publish: bool | None = None
    evidence_retention_days: int | None = None


@router.get("/staff")
async def list_institute_staff(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[dict[str, object]]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = (
        select(InstituteMembership, User)
        .join(User, User.id == InstituteMembership.user_id)
        .order_by(InstituteMembership.id.desc())
    )
    if tenant_id is not None:
        stmt = stmt.where(InstituteMembership.institute_id == tenant_id)
    rows = (await db.execute(stmt)).all()
    return [
        {
            "membership_id": mem.id,
            "user_id": usr.id,
            "institute_id": mem.institute_id,
            "full_name": usr.full_name,
            "email": usr.email,
            "phone": usr.phone,
            "role": mem.role,
            "is_active": mem.is_active and usr.is_active,
            "created_at": mem.created_at.isoformat() if mem.created_at else None,
        }
        for mem, usr in rows
    ]


@router.post("/staff", status_code=status.HTTP_201_CREATED)
async def create_institute_staff(
    payload: StaffCreateRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        # Super Admin falls back to SUPER-ADMIN institute unless specific
        super_inst = (
            await db.execute(select(Institute).where(func.lower(Institute.code) == "super-admin").limit(1))
        ).scalar_one_or_none()
        if not super_inst:
            raise HTTPException(status_code=400, detail="No target institute found.")
        tenant_id = super_inst.id

    role_upper = payload.role.strip().upper()
    if role_upper not in {"TEACHER", "INVIGILATOR", "INSTITUTE_ADMIN", "PARENT"}:
        raise HTTPException(
            status_code=400,
            detail="role must be TEACHER, INVIGILATOR, INSTITUTE_ADMIN, or PARENT.",
        )

    clean_email = str(payload.email).strip().lower()
    user_res = await db.execute(select(User).where(func.lower(User.email) == clean_email))
    user = user_res.scalar_one_or_none()
    if not user:
        user = User(
            email=clean_email,
            username=clean_email,
            full_name=payload.full_name.strip(),
            phone=payload.phone.strip() if payload.phone else None,
            password_hash=hash_secret(payload.password),
            global_role="USER",
            is_active=True,
        )
        db.add(user)
        await db.flush()

    existing_mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == tenant_id,
                InstituteMembership.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if existing_mem:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of this institute.",
        )

    membership = InstituteMembership(
        institute_id=tenant_id,
        user_id=user.id,
        role=role_upper,
        is_active=True,
    )
    db.add(membership)
    await db.flush()
    await record_audit_log(
        db,
        action="STAFF_CREATED",
        resource_type="institute_membership",
        resource_id=membership.id,
        actor_identifier=str(admin.get("sub") or "admin"),
        actor_role=str(admin.get("role") or "admin"),
        institute_id=tenant_id,
        details={"email": clean_email, "role": role_upper},
    )
    await db.commit()
    return {
        "membership_id": membership.id,
        "user_id": user.id,
        "institute_id": tenant_id,
        "full_name": user.full_name,
        "email": user.email,
        "role": membership.role,
        "is_active": membership.is_active,
    }


@router.get("/courses")
async def list_courses(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[dict[str, object]]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Course).order_by(Course.id.desc())
    if tenant_id is not None:
        stmt = stmt.where(Course.institute_id == tenant_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": c.id,
            "institute_id": c.institute_id,
            "name": c.name,
            "code": c.code,
            "duration_months": c.duration_months,
            "status": c.status,
        }
        for c in rows
    ]


@router.post("/courses", status_code=status.HTTP_201_CREATED)
async def create_course(
    payload: CourseCreateRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        inst = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
        tenant_id = inst.id if inst else 1
    course = Course(
        institute_id=tenant_id,
        name=payload.name.strip(),
        code=payload.code.strip().upper(),
        duration_months=payload.duration_months,
    )
    db.add(course)
    try:
        await db.commit()
        await db.refresh(course)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Course code already exists in this institute.") from exc
    return {"id": course.id, "institute_id": course.institute_id, "name": course.name, "code": course.code}


@router.get("/subjects")
async def list_subjects(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[dict[str, object]]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Subject).order_by(Subject.id.desc())
    if tenant_id is not None:
        stmt = stmt.where(Subject.institute_id == tenant_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {"id": s.id, "institute_id": s.institute_id, "course_id": s.course_id, "name": s.name, "code": s.code}
        for s in rows
    ]


@router.post("/subjects", status_code=status.HTTP_201_CREATED)
async def create_subject(
    payload: SubjectCreateRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        inst = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
        tenant_id = inst.id if inst else 1
    subject = Subject(
        institute_id=tenant_id,
        course_id=payload.course_id,
        name=payload.name.strip(),
        code=payload.code.strip().upper() if payload.code else None,
    )
    db.add(subject)
    try:
        await db.commit()
        await db.refresh(subject)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Subject already exists in this institute.") from exc
    return {"id": subject.id, "institute_id": subject.institute_id, "name": subject.name, "code": subject.code}


@router.get("/batches")
async def list_batches(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[dict[str, object]]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(Batch).order_by(Batch.id.desc())
    if tenant_id is not None:
        stmt = stmt.where(Batch.institute_id == tenant_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": b.id,
            "institute_id": b.institute_id,
            "course_id": b.course_id,
            "name": b.name,
            "timings": b.timings,
            "capacity": b.capacity,
            "status": b.status,
        }
        for b in rows
    ]


@router.post("/batches", status_code=status.HTTP_201_CREATED)
async def create_batch(
    payload: BatchCreateRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        inst = (await db.execute(select(Institute).limit(1))).scalar_one_or_none()
        tenant_id = inst.id if inst else 1
    batch = Batch(
        institute_id=tenant_id,
        course_id=payload.course_id,
        name=payload.name.strip(),
        timings=payload.timings,
        capacity=payload.capacity,
    )
    db.add(batch)
    try:
        await db.commit()
        await db.refresh(batch)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Batch name already exists in this institute.") from exc
    return {"id": batch.id, "institute_id": batch.institute_id, "name": batch.name, "status": batch.status}


@router.get("/settings")
async def get_institute_settings(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        inst = (await db.execute(select(Institute).where(func.lower(Institute.code) == "super-admin").limit(1))).scalar_one_or_none()
        tenant_id = inst.id if inst else 1
    row = await db.get(InstituteSettings, tenant_id)
    if not row:
        row = InstituteSettings(institute_id=tenant_id)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    return {
        "institute_id": row.institute_id,
        "logo_url": row.logo_url,
        "primary_color": row.primary_color,
        "accent_color": row.accent_color,
        "default_instructions": row.default_instructions,
        "result_release_policy": row.result_release_policy,
        "allow_ai_debugger_in_exam": row.allow_ai_debugger_in_exam,
        "enable_parent_portal": bool(row.enable_parent_portal),
        "allow_teacher_result_publish": bool(row.allow_teacher_result_publish),
        "evidence_retention_days": row.evidence_retention_days,
    }


@router.put("/settings")
async def update_institute_settings(
    payload: InstituteSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> dict[str, object]:
    tenant_id = require_tenant_institute_id(admin)
    if tenant_id is None:
        inst = (await db.execute(select(Institute).where(func.lower(Institute.code) == "super-admin").limit(1))).scalar_one_or_none()
        tenant_id = inst.id if inst else 1
    row = await db.get(InstituteSettings, tenant_id)
    if not row:
        row = InstituteSettings(institute_id=tenant_id)
        db.add(row)
    for field, value in payload.model_dump(exclude_none=True).items():
        setattr(row, field, value)
    await db.commit()
    await db.refresh(row)
    return {
        "institute_id": row.institute_id,
        "logo_url": row.logo_url,
        "primary_color": row.primary_color,
        "accent_color": row.accent_color,
        "default_instructions": row.default_instructions,
        "result_release_policy": row.result_release_policy,
        "allow_ai_debugger_in_exam": row.allow_ai_debugger_in_exam,
        "enable_parent_portal": bool(row.enable_parent_portal),
        "allow_teacher_result_publish": bool(row.allow_teacher_result_publish),
        "evidence_retention_days": row.evidence_retention_days,
    }


@router.get("/audit-logs")
async def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, object] = Depends(require_admin),
) -> list[dict[str, object]]:
    tenant_id = require_tenant_institute_id(admin)
    stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if tenant_id is not None:
        stmt = stmt.where(AuditLog.institute_id == tenant_id)
    logs = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": log.id,
            "institute_id": log.institute_id,
            "actor_identifier": log.actor_identifier,
            "actor_role": log.actor_role,
            "action": log.action,
            "resource_type": log.resource_type,
            "resource_id": log.resource_id,
            "details_json": log.details_json,
            "ip_address": log.ip_address,
            "created_at": log.created_at.isoformat() if log.created_at else None,
        }
        for log in logs
    ]
