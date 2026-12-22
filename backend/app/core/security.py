from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import re
import secrets
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext

from app.config import get_settings

settings = get_settings()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/verify-pin")
optional_oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/auth/verify-pin",
    auto_error=False,
)

ADMIN_ROLES = {"admin", "coaching_admin", "institute_admin"}
INVIGILATOR_ROLES = {"admin", "coaching_admin", "institute_admin", "invigilator"}
TEACHER_ROLES = {"admin", "coaching_admin", "institute_admin", "teacher"}
STAFF_ROLES = {"admin", "coaching_admin", "institute_admin", "teacher", "invigilator"}
PARENT_ROLES = {"parent"}

# Short-lived, single-use WebSocket / SSE tickets (keyed by random token)
_WS_TICKETS: dict[str, dict[str, Any]] = {}
# Sliding-window in-memory rate limit buckets
_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)


def hash_secret(value: str) -> str:
    return pwd_context.hash(value)


def verify_secret(plain_value: str, hashed_value: str) -> bool:
    return pwd_context.verify(plain_value, hashed_value)


def create_access_token(
    data: dict[str, Any],
    expires_minutes: int | None = None,
) -> str:
    ttl_minutes = expires_minutes or settings.ACCESS_TOKEN_EXPIRE_MINUTES
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    payload = {**data, "exp": expires_at}
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
        ) from exc


def get_current_subject(token: str = Depends(oauth2_scheme)) -> dict[str, Any]:
    return decode_access_token(token)


def get_optional_subject(
    token: str | None = Depends(optional_oauth2_scheme),
) -> dict[str, Any] | None:
    if not token:
        return None
    try:
        return decode_access_token(token)
    except HTTPException:
        return None


def require_role(required_role: str):
    def checker(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
        if subject.get("role") != required_role:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions.",
            )
        return subject

    return checker


def is_super_admin_subject(subject: dict[str, Any]) -> bool:
    return subject.get("role") == "admin" and bool(subject.get("is_super_admin", False))


def get_subject_institute_id(subject: dict[str, Any]) -> int | None:
    raw = subject.get("institute_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def require_tenant_institute_id(subject: dict[str, Any]) -> int | None:
    """
    Returns None for unrestricted Super Admin,
    or enforces a valid integer institute_id for tenant-scoped staff.
    """
    if is_super_admin_subject(subject):
        return None
    inst_id = get_subject_institute_id(subject)
    if inst_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant institute membership required for this operation.",
        )
    return inst_id


def require_admin(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
    role = subject.get("role")
    if role not in ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin permissions required.",
        )
    return subject


def require_invigilator(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
    role = subject.get("role")
    if role not in INVIGILATOR_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invigilator or Admin permissions required.",
        )
    return subject


def require_teacher(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
    role = subject.get("role")
    if role not in TEACHER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Teacher or Admin permissions required.",
        )
    return subject


def require_staff(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
    role = subject.get("role")
    if role not in STAFF_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Staff permissions required.",
        )
    return subject


def require_super_admin(subject: dict[str, Any] = Depends(get_current_subject)) -> dict[str, Any]:
    if not is_super_admin_subject(subject):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Master Administrator permissions required.",
        )
    return subject


require_student = require_role("student")
require_parent = require_role("parent")


def require_user_id(subject: dict[str, Any]) -> int:
    raw = subject.get("user_id")
    if raw is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User identity claim missing from token.",
        )
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid user identity claim.",
        ) from exc


def check_rate_limit(key: str, limit: int, window_seconds: int = 60) -> None:
    """Sliding-window rate limiter; raises HTTP 429 if limit is exceeded."""
    now = time.monotonic()
    cutoff = now - window_seconds
    bucket = _RATE_BUCKETS[key]
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please wait a moment and try again.",
        )
    bucket.append(now)


def issue_ws_ticket(claims: dict[str, Any], ttl_seconds: int | None = None) -> str:
    """Issues a short-lived, single-use ticket for WebSocket or SSE authentication."""
    now = time.monotonic()
    # Prune expired tickets
    expired = [k for k, v in _WS_TICKETS.items() if v["expires_mono"] < now]
    for k in expired:
        _WS_TICKETS.pop(k, None)

    ttl = ttl_seconds or settings.WS_TICKET_TTL_SECONDS
    ticket = secrets.token_urlsafe(32)
    _WS_TICKETS[ticket] = {
        "claims": dict(claims),
        "expires_mono": now + ttl,
    }
    return ticket


def consume_ws_ticket(ticket: str) -> dict[str, Any] | None:
    """Consumes and validates a single-use WS/SSE ticket."""
    if not ticket:
        return None
    record = _WS_TICKETS.pop(ticket, None)
    if not record:
        return None
    if record["expires_mono"] < time.monotonic():
        return None
    return record["claims"]


_MOBILE_UA_RE = re.compile(
    r"Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini|Mobile",
    re.IGNORECASE,
)
_SEB_UA_RE = re.compile(r"ExamGuardBrowser(?:/[\d.]+)?|SEB|SafeExamBrowser", re.IGNORECASE)


def enforce_exam_device_and_browser_policy(
    request: Request,
    proctor_cfg: dict[str, Any] | None,
) -> None:
    """Enforces per-exam compulsory ExamGuard Browser and mobile-device blocking rules server-side."""
    if not proctor_cfg:
        return

    ua = (request.headers.get("user-agent") or "").strip()
    is_mobile_client = bool(
        _MOBILE_UA_RE.search(ua)
        or request.headers.get("sec-ch-ua-mobile") == "?1"
    )
    if proctor_cfg.get("block_mobile") and is_mobile_client:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="MOBILE_BLOCKED: This exam is restricted to Desktop / Laptop computers and cannot be opened on mobile or tablet devices.",
        )

    if proctor_cfg.get("strict_safe_browser"):
        has_seb_header = bool(
            request.headers.get("x-safe-exam-browser-configkeyhash")
            or request.headers.get("x-safe-exam-browser-requesthash")
            or request.headers.get("x-safeexambrowser")
            or request.headers.get("x-examguard-browser")
        )
        if not (_SEB_UA_RE.search(ua) or has_seb_header):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="STRICT_SEB_REQUIRED: ExamGuard Browser is compulsory for this exam.",
            )


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def validate_exam_schedule_bounds(
    starts_at: datetime | None,
    ends_at: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    sa = _as_utc(starts_at)
    ea = _as_utc(ends_at)
    if sa and ea and ea <= sa:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Exam end time must be strictly after start time.",
        )
    return sa, ea


def get_exam_schedule_state(
    exam_obj: Any,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    sa = _as_utc(getattr(exam_obj, "starts_at", None))
    ea = _as_utc(getattr(exam_obj, "ends_at", None))
    raw_status = str(getattr(exam_obj, "status", "LIVE") or "LIVE").upper()

    if raw_status in {"CANCELLED", "ARCHIVED", "ENDED", "DRAFT"}:
        return {
            "allowed": False,
            "state": raw_status,
            "starts_at": sa.isoformat() if sa else None,
            "ends_at": ea.isoformat() if ea else None,
            "server_time": now.isoformat(),
            "seconds_until_start": 0,
            "seconds_until_end": 0,
            "detail": f"Examination is not active (status: {raw_status}).",
        }

    if raw_status == "SCHEDULED" and sa is None:
        return {
            "allowed": False,
            "state": "NOT_STARTED",
            "starts_at": None,
            "ends_at": ea.isoformat() if ea else None,
            "server_time": now.isoformat(),
            "seconds_until_start": 0,
            "seconds_until_end": 0,
            "detail": "EXAM_NOT_STARTED: Exam abhi start nahi hua hai. Kripya scheduled time par try karein.",
        }

    if sa and now < sa:
        wait_secs = max(1, int((sa - now).total_seconds()))
        return {
            "allowed": False,
            "state": "NOT_STARTED",
            "starts_at": sa.isoformat(),
            "ends_at": ea.isoformat() if ea else None,
            "server_time": now.isoformat(),
            "seconds_until_start": wait_secs,
            "seconds_until_end": max(0, int((ea - now).total_seconds())) if ea else 0,
            "detail": f"EXAM_NOT_STARTED: Exam abhi start nahi hua hai. Scheduled start time: {sa.isoformat()}.",
        }

    if ea and now > ea:
        return {
            "allowed": False,
            "state": "ENDED",
            "starts_at": sa.isoformat() if sa else None,
            "ends_at": ea.isoformat() if ea else None,
            "server_time": now.isoformat(),
            "seconds_until_start": 0,
            "seconds_until_end": 0,
            "detail": f"EXAM_ENDED: Exam ka scheduled time khatam ho chuka hai. Closed at: {ea.isoformat()}.",
        }

    return {
        "allowed": True,
        "state": "OPEN",
        "starts_at": sa.isoformat() if sa else None,
        "ends_at": ea.isoformat() if ea else None,
        "server_time": now.isoformat(),
        "seconds_until_start": 0,
        "seconds_until_end": max(0, int((ea - now).total_seconds())) if ea else None,
        "detail": None,
    }


def enforce_exam_schedule_window(
    exam_obj: Any,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    state = get_exam_schedule_state(exam_obj, now_utc=now_utc)
    if not state["allowed"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=state["detail"] or "Examination is outside its scheduled window.",
        )
    return state
