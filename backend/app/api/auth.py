import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.geofence import get_client_ip
from app.core.security import (
    check_rate_limit,
    create_access_token,
    enforce_exam_device_and_browser_policy,
    enforce_exam_schedule_window,
    get_current_subject,
    hash_secret,
    is_super_admin_subject,
    require_student,
    require_super_admin,
    verify_secret,
)
from app.db.models import (
    Exam,
    ExamSession,
    Institute,
    InstituteMembership,
    InstituteSettings,
    ParentStudentLink,
    PasswordResetToken,
    PlatformSettings,
    Student,
    User,
)
from app.db.session import get_db
from app.schemas.student import AdminLogin, InviteTokenVerify, StudentLogin, TokenResponse
from app.services.audit_service import record_audit_log
from app.services.credit_service import consume_institute_credit_atomic
from app.services.email_service import (
    EmailConfigurationError,
    EmailDeliveryError,
    send_email,
)
from app.services.invite_service import hash_invite_token

router = APIRouter(prefix="/auth", tags=["auth"])
settings = get_settings()

ROLE_TOKEN_MAP = {
    "INSTITUTE_ADMIN": "coaching_admin",
    "TEACHER": "teacher",
    "INVIGILATOR": "invigilator",
    "STUDENT": "student",
    "PARENT": "parent",
}


def _redirect_for_role(role: str, is_super_admin: bool = False) -> str:
    if is_super_admin or role == "admin":
        return "super-admin.html"
    if role in {"coaching_admin", "institute_admin"}:
        return "admin.html"
    if role == "teacher":
        return "teacher.html"
    if role == "invigilator":
        return "invigilator.html"
    if role == "parent":
        return "parent.html"
    if role == "student":
        return "student-dashboard.html"
    return "login.html"


def _verify_totp(secret_b32: str, code: str | None) -> bool:
    if not secret_b32 or not code:
        return False
    cleaned = code.strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False
    try:
        padded = secret_b32.strip().upper()
        missing = len(padded) % 8
        if missing:
            padded += "=" * (8 - missing)
        key = base64.b32decode(padded, casefold=True)
    except Exception:
        return False
    now_step = int(time.time() // 30)
    for offset in (-1, 0, 1):
        msg = struct.pack(">Q", now_step + offset)
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        pos = digest[-1] & 0x0F
        truncated = struct.unpack(">I", digest[pos : pos + 4])[0] & 0x7FFFFFFF
        otp = f"{truncated % 1_000_000:06d}"
        if hmac.compare_digest(otp, cleaned):
            return True
    return False


async def _check_maintenance_mode(db: AsyncSession, *, is_super: bool) -> None:
    if is_super:
        return
    pset = (await db.execute(select(PlatformSettings).where(PlatformSettings.id == 1))).scalar_one_or_none()
    if pset and pset.maintenance_mode:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=pset.maintenance_message or "Platform is currently in maintenance mode. Please try again later.",
        )


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _verify_student_pin(
    payload: StudentLogin,
    request: Request,
    db: AsyncSession,
) -> TokenResponse:
    client_ip = get_client_ip(request)
    check_rate_limit(f"student-login:{client_ip}", settings.LOGIN_RATE_LIMIT_PER_MINUTE)

    result = await db.execute(
        select(Student)
        .where(Student.roll_no == payload.roll_no)
        .with_for_update()
    )
    student = result.scalar_one_or_none()

    if not student or not student.secret_pin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid roll number or PIN.",
        )

    if student.status != "ACTIVE" or student.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student account is inactive.",
        )

    if student.is_pin_used:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This PIN has already been used.",
        )

    if not verify_secret(payload.pin, student.secret_pin):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid roll number or PIN.",
        )

    student.is_pin_used = True
    session = ExamSession(
        institute_id=student.institute_id,
        student_id=student.id,
        ip_address=client_ip,
        location=None,
        network_isp=None,
    )
    db.add(session)
    await db.flush()
    await db.commit()

    token = create_access_token(
        {
            "sub": student.roll_no,
            "role": "student",
            "student_id": student.id,
            "institute_id": student.institute_id,
            "roll_no": student.roll_no,
            "candidate_name": student.name,
            "session_id": session.id,
        }
    )
    return TokenResponse(
        access_token=token,
        role="student",
        student_id=student.id,
        session_id=session.id,
        roll_no=student.roll_no,
        institute_id=student.institute_id,
        full_name=student.name,
        redirect_url="student-dashboard.html",
    )


@router.post("/student-login", response_model=TokenResponse)
async def student_login(
    payload: StudentLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    return await _verify_student_pin(payload, request, db)


def institute_shared_student_email(inst: Institute) -> str:
    base = (inst.code or inst.username or inst.name or f"inst{inst.id}").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "", base)[:32] or f"inst{inst.id}"
    return f"{slug}@student.examguard.in"


def _institute_slug(inst: Institute) -> str:
    base = (inst.code or inst.username or inst.name or f"inst{inst.id}").strip().lower()
    return re.sub(r"[^a-z0-9]+", "", base)[:32] or f"inst{inst.id}"


async def _find_institute_by_student_identifier(
    db: AsyncSession,
    identifier: str,
) -> Institute | None:
    ident = identifier.strip().lower()
    if not ident:
        return None
    insts = (
        await db.execute(
            select(Institute).where(
                Institute.deleted_at.is_(None),
                Institute.is_active.is_(True),
            )
        )
    ).scalars().all()
    clean_admin_user = settings.ADMIN_USERNAME.strip().lower()
    for inst in insts:
        if inst.username.strip().lower() == clean_admin_user:
            continue
        slug = _institute_slug(inst)
        accepted = {
            institute_shared_student_email(inst),
            f"{slug}@student.examguard.ai",
            f"{slug}@examguard.in",
            f"{slug}@examguard.ai",
            inst.username.strip().lower(),
            inst.code.strip().lower() if inst.code else "",
            inst.email.strip().lower() if inst.email else "",
            inst.name.strip().lower(),
        }
        if ident in accepted:
            return inst
    return None


class StudentPasswordRegisterRequest(BaseModel):
    coaching_email: str = Field(..., min_length=2, max_length=255)
    name: str = Field(..., min_length=2, max_length=120)
    roll_no: str = Field(..., min_length=1, max_length=50)
    password: str = Field(..., min_length=6, max_length=128)
    phone: str | None = Field(default=None, max_length=30)


class StudentPasswordLoginRequest(BaseModel):
    email: str = Field(..., min_length=2, max_length=255)
    roll_no: str | None = Field(default=None, max_length=50)
    password: str = Field(..., min_length=1, max_length=128)


@router.get("/coaching-student-emails")
async def list_coaching_student_emails(
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Lists active coaching institutes and their shared special student login email."""
    insts = (
        await db.execute(
            select(Institute)
            .where(
                Institute.deleted_at.is_(None),
                Institute.is_active.is_(True),
                Institute.status == "ACTIVE",
            )
            .order_by(Institute.name.asc())
        )
    ).scalars().all()
    clean_admin_user = settings.ADMIN_USERNAME.strip().lower()
    return [
        {
            "id": inst.id,
            "name": inst.name,
            "code": inst.code,
            "shared_student_email": institute_shared_student_email(inst),
        }
        for inst in insts
        if inst.username.strip().lower() != clean_admin_user
    ]


@router.post("/student-register-password", response_model=TokenResponse)
async def student_register_password(
    payload: StudentPasswordRegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    client_ip = get_client_ip(request)
    check_rate_limit(f"student-reg:{client_ip}", max(120, settings.LOGIN_RATE_LIMIT_PER_MINUTE * 3))

    inst = await _find_institute_by_student_identifier(db, payload.coaching_email)
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Coaching institute ya special student email nahi mila. Apne teacher se coaching ka special email verify karein.",
        )

    clean_roll = payload.roll_no.strip().upper()
    clean_name = payload.name.strip()
    scoped_roll = f"{clean_roll}#I{inst.id}"[:50]

    student = (
        await db.execute(
            select(Student)
            .where(
                Student.institute_id == inst.id,
                or_(Student.roll_no == clean_roll, Student.roll_no == scoped_roll),
                Student.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    if student is None:
        global_match = (
            await db.execute(select(Student).where(Student.roll_no == clean_roll).limit(1))
        ).scalar_one_or_none()
        if global_match is not None:
            if global_match.institute_id in (None, inst.id):
                student = global_match
            else:
                clean_roll = scoped_roll

    if student is not None:
        if student.password_hash:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Is Roll Number ka password pehle se bana hua hai. Kripya seedha Student Login karein.",
            )
        old_first = re.sub(r"[^a-z0-9]", "", (student.name or "").strip().lower().split()[0]) if (student.name or "").strip() else ""
        new_first = re.sub(r"[^a-z0-9]", "", clean_name.lower().split()[0]) if clean_name else ""
        if old_first and new_first and old_first != new_first:
            has_sess = (
                await db.execute(select(ExamSession.id).where(ExamSession.student_id == student.id).limit(1))
            ).scalar_one_or_none()
            if has_sess is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Roll Number '{payload.roll_no.strip()}' is coaching me pehle se '{student.name}' ke naam par registered hai. Kripya apna sahi Roll Number dalein.",
                )
        student.name = clean_name
        student.institute_id = inst.id
        if payload.phone:
            student.phone = payload.phone.strip()
        student.password_hash = hash_secret(payload.password)
    else:
        slug = _institute_slug(inst)
        safe_email = f"{re.sub(r'[^a-z0-9._-]+', '.', clean_roll.lower()).strip('.')}@{slug}.student.examguard.in"
        email_exists = (
            await db.execute(select(Student.id).where(func.lower(Student.email) == safe_email).limit(1))
        ).scalar_one_or_none()
        if email_exists is not None:
            safe_email = f"{re.sub(r'[^a-z0-9._-]+', '.', clean_roll.lower()).strip('.')}.{secrets.token_hex(2)}@{slug}.student.examguard.in"

        student = Student(
            institute_id=inst.id,
            name=clean_name,
            roll_no=clean_roll,
            email=safe_email,
            phone=payload.phone.strip() if payload.phone else None,
            password_hash=hash_secret(payload.password),
            status="ACTIVE",
        )
        db.add(student)

    await db.commit()
    await db.refresh(student)

    token = create_access_token(
        {
            "sub": student.roll_no or student.email,
            "role": "student",
            "student_id": student.id,
            "institute_id": inst.id,
            "roll_no": student.roll_no,
            "candidate_name": student.name,
            "coaching_name": inst.name,
        }
    )
    return TokenResponse(
        access_token=token,
        role="student",
        student_id=student.id,
        roll_no=student.roll_no,
        institute_id=inst.id,
        institute_name=inst.name,
        full_name=student.name,
        redirect_url="student-dashboard.html",
    )


@router.post("/student-password-login", response_model=TokenResponse)
async def student_password_login(
    payload: StudentPasswordLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    client_ip = get_client_ip(request)
    check_rate_limit(f"student-pw-login:{client_ip}", max(120, settings.LOGIN_RATE_LIMIT_PER_MINUTE * 3))

    ident = payload.email.strip().lower()
    inst = await _find_institute_by_student_identifier(db, ident)
    student: Student | None = None

    if inst is not None:
        raw_roll = (payload.roll_no or "").strip().upper()
        if not raw_roll:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"'{inst.name}' ke special email ke saath apna Roll Number bhi dalein.",
            )
        scoped_roll = f"{raw_roll}#I{inst.id}"[:50]
        student = (
            await db.execute(
                select(Student)
                .where(
                    Student.institute_id == inst.id,
                    or_(Student.roll_no == raw_roll, Student.roll_no == scoped_roll),
                    Student.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if not student:
            student = (
                await db.execute(
                    select(Student)
                    .where(
                        Student.roll_no == raw_roll,
                        Student.institute_id.is_(None),
                        Student.deleted_at.is_(None),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
    else:
        student = (
            await db.execute(
                select(Student)
                .where(
                    or_(
                        func.lower(Student.email) == ident,
                        Student.roll_no == payload.email.strip().upper(),
                    ),
                    Student.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if student and student.institute_id:
            inst = await db.get(Institute, int(student.institute_id))

    if not student:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Student account nahi mila. Pehle 'Create My Password' tab se apna account/password set karein.",
        )

    if student.status != "ACTIVE" or student.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student account is inactive.",
        )

    if not student.password_hash:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Is account ka password abhi set nahi hai. Pehle 'Create My Password' par click karke apna password banayein.",
        )

    if not verify_secret(payload.password, student.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Galat password. Kripya sahi password dalein.",
        )

    coaching_name = inst.name if inst else None
    token = create_access_token(
        {
            "sub": student.roll_no or student.email,
            "role": "student",
            "student_id": student.id,
            "institute_id": student.institute_id,
            "roll_no": student.roll_no,
            "candidate_name": student.name,
            "coaching_name": coaching_name,
        }
    )
    return TokenResponse(
        access_token=token,
        role="student",
        student_id=student.id,
        roll_no=student.roll_no,
        institute_id=student.institute_id,
        institute_name=coaching_name,
        full_name=student.name,
        redirect_url="student-dashboard.html",
    )


def _verify_admin_password(plain_password: str, stored_password: str) -> bool:
    if not stored_password:
        return False
    if stored_password.startswith("$2b$") or stored_password.startswith("$2a$"):
        return verify_secret(plain_password, stored_password)
    return hmac.compare_digest(plain_password.strip(), stored_password.strip())


@router.post("/admin-login", response_model=TokenResponse)
async def admin_login(
    payload: AdminLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    client_ip = get_client_ip(request)
    check_rate_limit(f"admin-login:{client_ip}", settings.LOGIN_RATE_LIMIT_PER_MINUTE)

    login_id = payload.identifier.strip().lower()
    if not login_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username or email is required.",
        )

    clean_admin = settings.ADMIN_USERNAME.strip().lower()
    master_identifiers = {clean_admin}
    if clean_admin == "piyushbarnwal811@gmail.com":
        master_identifiers.add("piyushbarnwal811@gmail.com")

    # 1. Check Master Super-Admin credentials from settings / env
    if (
        login_id in master_identifiers
        and _verify_admin_password(payload.password, settings.ADMIN_PASSWORD)
    ):
        super_inst = (
            await db.execute(
                select(Institute).where(func.lower(Institute.code) == "super-admin").limit(1)
            )
        ).scalar_one_or_none()
        super_user = (
            await db.execute(
                select(User).where(func.lower(User.email) == "piyushbarnwal811@gmail.com").limit(1)
            )
        ).scalar_one_or_none()
        if super_user and super_user.mfa_enabled and super_user.mfa_secret:
            if not payload.mfa_code:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="MFA_REQUIRED",
                )
            if not _verify_totp(super_user.mfa_secret, payload.mfa_code):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid MFA verification code.",
                )
        token = create_access_token({
            "sub": "piyushbarnwal811@gmail.com",
            "user_id": super_user.id if super_user else None,
            "role": "admin",
            "is_super_admin": True,
            "institute_id": super_inst.id if super_inst else None,
            "institute_name": "Master Administration",
            "allowed_exams": ["*"],
        })
        await record_audit_log(
            db,
            action="ADMIN_LOGIN_SUCCESS",
            resource_type="auth",
            actor_user_id=super_user.id if super_user else None,
            actor_identifier="piyushbarnwal811@gmail.com",
            actor_role="SUPER_ADMIN",
            institute_id=super_inst.id if super_inst else None,
            ip_address=client_ip,
            commit=True,
        )
        return TokenResponse(
            access_token=token,
            role="admin",
            is_super_admin=True,
            user_id=super_user.id if super_user else None,
            institute_id=super_inst.id if super_inst else None,
            institute_name="Master Administration",
            full_name=super_user.full_name if super_user else "Super Administrator",
            redirect_url="super-admin.html",
        )

    # 2. Check Institute / Coaching Admin credentials from Database
    result = await db.execute(
        select(Institute).where(
            or_(
                func.lower(Institute.username) == login_id,
                func.lower(Institute.email) == login_id,
            )
        )
    )
    institute = result.scalar_one_or_none()

    if institute:
        is_super = (
            institute.code == "SUPER-ADMIN"
            or (institute.email and institute.email.lower() == "piyushbarnwal811@gmail.com")
            or institute.username.lower() == "piyushbarnwal811@gmail.com"
        )
        await _check_maintenance_mode(db, is_super=is_super)
        if not institute.is_active or institute.status in {"SUSPENDED", "ARCHIVED"} or institute.deleted_at is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Aapka coaching account inactive kar diya gaya hai. Kripya master admin se contact karein.",
            )
        if verify_secret(payload.password, institute.password_hash):
            linked_user = (
                await db.execute(
                    select(User)
                    .join(InstituteMembership, InstituteMembership.user_id == User.id)
                    .where(
                        InstituteMembership.institute_id == institute.id,
                        InstituteMembership.role == "INSTITUTE_ADMIN",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if linked_user and linked_user.mfa_enabled and linked_user.mfa_secret:
                if not payload.mfa_code:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="MFA_REQUIRED",
                    )
                if not _verify_totp(linked_user.mfa_secret, payload.mfa_code):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid MFA verification code.",
                    )
            role = "admin" if is_super else "coaching_admin"
            token = create_access_token({
                "sub": institute.username,
                "user_id": linked_user.id if linked_user else None,
                "role": role,
                "is_super_admin": is_super,
                "institute_id": institute.id,
                "institute_name": "Master Administration" if is_super else institute.name,
                "allowed_exams": ["*"] if is_super else ["ALL", institute.name],
            })
            await record_audit_log(
                db,
                action="INSTITUTE_LOGIN_SUCCESS",
                resource_type="institute",
                resource_id=institute.id,
                actor_user_id=linked_user.id if linked_user else None,
                actor_identifier=institute.username,
                actor_role=role,
                institute_id=institute.id,
                ip_address=client_ip,
                commit=True,
            )
            return TokenResponse(
                access_token=token,
                role=role,
                is_super_admin=is_super,
                user_id=linked_user.id if linked_user else None,
                institute_id=institute.id,
                institute_name="Master Administration" if is_super else institute.name,
                full_name=institute.contact_person or institute.name,
                redirect_url=_redirect_for_role(role, is_super),
            )

    # 3. Check Multi-User Staff Account (Teacher / Invigilator / Institute Admin / Parent)
    user_res = await db.execute(
        select(User).where(
            or_(
                func.lower(User.email) == login_id,
                func.lower(User.username) == login_id,
            )
        )
    )
    user = user_res.scalar_one_or_none()
    if user:
        now_utc = datetime.now(timezone.utc)
        if user.locked_until and _as_aware_utc(user.locked_until) > now_utc:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Account temporarily locked due to repeated failed login attempts. Try again later.",
            )
        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User account is inactive.",
            )
        if not verify_secret(payload.password, user.password_hash):
            user.failed_login_attempts = int(user.failed_login_attempts or 0) + 1
            if user.failed_login_attempts >= 5:
                user.locked_until = now_utc + timedelta(minutes=15)
            await record_audit_log(
                db,
                action="LOGIN_FAILED",
                resource_type="user",
                resource_id=user.id,
                actor_user_id=user.id,
                actor_identifier=user.email,
                actor_role=user.global_role,
                ip_address=client_ip,
                commit=True,
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin credentials. Username ya password galat hai.",
            )

        if user.mfa_enabled and user.mfa_secret:
            if not payload.mfa_code:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="MFA_REQUIRED",
                )
            if not _verify_totp(user.mfa_secret, payload.mfa_code):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid MFA verification code.",
                )

        mem_res = await db.execute(
            select(InstituteMembership, Institute)
            .join(Institute, Institute.id == InstituteMembership.institute_id)
            .where(
                InstituteMembership.user_id == user.id,
                InstituteMembership.is_active.is_(True),
            )
            .limit(1)
        )
        pair = mem_res.first()
        if pair:
            membership, inst = pair
            is_super = user.global_role == "SUPER_ADMIN"
            await _check_maintenance_mode(db, is_super=is_super)
            if not inst.is_active or inst.status in {"SUSPENDED", "ARCHIVED"} or inst.deleted_at is not None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Institute account is suspended or inactive.",
                )
            if membership.role == "PARENT":
                inst_settings = (
                    await db.execute(
                        select(InstituteSettings).where(InstituteSettings.institute_id == inst.id)
                    )
                ).scalar_one_or_none()
                if not inst_settings or not inst_settings.enable_parent_portal:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Parent Portal is disabled for this institute.",
                    )

            jwt_role = ROLE_TOKEN_MAP.get(membership.role, "coaching_admin")
            if is_super:
                jwt_role = "admin"
            user.failed_login_attempts = 0
            user.locked_until = None
            user.last_login_at = now_utc
            token = create_access_token({
                "sub": user.email,
                "user_id": user.id,
                "role": jwt_role,
                "is_super_admin": is_super,
                "institute_id": inst.id,
                "institute_name": "Master Administration" if is_super else inst.name,
                "allowed_exams": ["*"] if is_super else ["ALL", inst.name],
            })
            await record_audit_log(
                db,
                action="STAFF_LOGIN_SUCCESS",
                resource_type="user",
                resource_id=user.id,
                actor_user_id=user.id,
                actor_identifier=user.email,
                actor_role=membership.role,
                institute_id=inst.id,
                ip_address=client_ip,
                commit=True,
            )
            return TokenResponse(
                access_token=token,
                role=jwt_role,
                is_super_admin=is_super,
                user_id=user.id,
                institute_id=inst.id,
                institute_name="Master Administration" if is_super else inst.name,
                full_name=user.full_name,
                redirect_url=_redirect_for_role(jwt_role, is_super),
            )

    await record_audit_log(
        db,
        action="LOGIN_FAILED",
        resource_type="auth",
        actor_identifier=login_id,
        actor_role="anonymous",
        ip_address=client_ip,
        commit=True,
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid admin credentials. Username ya password galat hai.",
    )


@router.post("/verify-pin", response_model=TokenResponse)
async def verify_pin(
    payload: StudentLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    return await _verify_student_pin(payload, request, db)


@router.post("/verify-invite", response_model=TokenResponse)
async def verify_invite(
    payload: InviteTokenVerify,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    check_rate_limit(f"verify-invite:{get_client_ip(request)}", settings.LOGIN_RATE_LIMIT_PER_MINUTE)
    token_hash = hash_invite_token(payload.token.strip())
    result = await db.execute(
        select(Student)
        .where(Student.invite_token_hash == token_hash)
        .with_for_update()
    )
    student = result.scalar_one_or_none()
    now = datetime.now(timezone.utc)

    if not student or not student.invite_token_expires_at:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid exam invitation link.",
        )

    if student.invite_accepted_at:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This exam invitation link has already been used.",
        )

    expires_at = _as_aware_utc(student.invite_token_expires_at)
    if expires_at < now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This exam invitation link has expired.",
        )

    if payload.pin:
        if not student.secret_pin:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This invitation does not have a PIN configured.",
            )
        if student.is_pin_used:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This PIN has already been used.",
            )
        if not verify_secret(payload.pin, student.secret_pin):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid exam invitation link or PIN.",
            )

    claim_result = await db.execute(
        update(Student)
        .where(
            Student.id == student.id,
            Student.invite_token_hash == token_hash,
            Student.invite_accepted_at.is_(None),
            Student.invite_token_expires_at >= now,
        )
        .values(
            invite_accepted_at=now,
            is_invite_used=True,
            is_pin_used=True,
        )
        .execution_options(synchronize_session=False)
    )
    if claim_result.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This exam invitation link has already been used.",
        )

    client_ip = get_client_ip(request)
    consumed = await consume_institute_credit_atomic(db, student.institute_id)
    student.invite_accepted_at = now
    student.is_invite_used = True
    student.is_pin_used = True
    session = ExamSession(
        institute_id=student.institute_id,
        student_id=student.id,
        ip_address=client_ip,
        location=None,
        network_isp=None,
        credit_consumed=consumed,
    )
    db.add(session)
    try:
        await db.flush()
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    token = create_access_token(
        {
            "sub": student.roll_no,
            "role": "student",
            "student_id": student.id,
            "institute_id": student.institute_id,
            "roll_no": student.roll_no,
            "candidate_name": student.name,
            "session_id": session.id,
        }
    )
    return TokenResponse(
        access_token=token,
        role="student",
        student_id=student.id,
        session_id=session.id,
        roll_no=student.roll_no,
        institute_id=student.institute_id,
        full_name=student.name,
        redirect_url="student-dashboard.html",
    )


class CoachingCandidateOnboard(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    roll_no: str = Field(..., min_length=1, max_length=50)
    contact: str | None = None
    coaching_name: str = Field(..., min_length=1, max_length=200)
    exam_id: str | None = None
    device_id: str | None = Field(default=None, max_length=120)


def _session_reentry_lock_message(sess: ExamSession) -> str | None:
    if sess.status == "TERMINATED" or (sess.trust_score is not None and float(sess.trust_score) <= 30.0):
        return "SESSION_TERMINATED: Aapka exam invigilator ya security threshold ke karan terminate ho chuka hai. Dobara start nahi kar sakte."
    if bool(sess.is_frozen) or sess.status == "FROZEN":
        reason = sess.freeze_reason or "Integrity verification chal rahi hai"
        return f"SESSION_FROZEN: Aapka exam invigilator dwara freeze kiya gaya hai ({reason}). Teacher ke Unfreeze karne par hi aage badh payenge."
    return None


@router.post("/coaching-candidate-onboard", response_model=TokenResponse)
async def coaching_candidate_onboard(
    payload: CoachingCandidateOnboard,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    client_ip = get_client_ip(request)
    check_rate_limit(f"onboard:{client_ip}", max(250, settings.LOGIN_RATE_LIMIT_PER_MINUTE * 5))

    roll_no = payload.roll_no.strip().upper()
    name = payload.name.strip()
    if not name or len(name) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Student name must be at least 2 characters long.",
        )
    if not roll_no:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Valid roll number is required.",
        )

    # Resolve Exam and/or Institute context cleanly from database
    exam_record: Exam | None = None
    if payload.exam_id:
        exam_res = await db.execute(select(Exam).where(Exam.slug == payload.exam_id.strip()))
        exam_record = exam_res.scalar_one_or_none()
        if exam_record and exam_record.enrollment_mode == "INVITE_ONLY":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This exam is invite-only. Please use your registered email invitation link or PIN.",
            )
        if exam_record and exam_record.proctor_config_json:
            try:
                enforce_exam_device_and_browser_policy(
                    request, json.loads(exam_record.proctor_config_json)
                )
            except ValueError:
                pass

    coaching_name_clean = payload.coaching_name.strip()
    resolved_institute_id: int | None = exam_record.institute_id if exam_record else None
    if resolved_institute_id is None and coaching_name_clean:
        inst_res = await db.execute(
            select(Institute).where(
                or_(
                    func.lower(Institute.name) == coaching_name_clean.lower(),
                    func.lower(Institute.code) == coaching_name_clean.lower(),
                )
            )
        )
        matched_inst = inst_res.scalars().first()
        if matched_inst:
            if not matched_inst.is_active or matched_inst.status in {"SUSPENDED", "ARCHIVED"}:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="This coaching institute's portal is currently inactive.",
                )
            resolved_institute_id = matched_inst.id

    # If opened via generic link without exam slug, attach to institute's active LIVE/SCHEDULED exam
    if exam_record is None and resolved_institute_id is not None:
        exam_record = (
            await db.execute(
                select(Exam)
                .where(
                    Exam.institute_id == resolved_institute_id,
                    Exam.status.in_(["LIVE", "SCHEDULED"]),
                )
                .order_by(Exam.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    clean_device_id = (payload.device_id or request.headers.get("X-Device-Id") or "").strip()[:120] or None

    # Enforce Device Lock for this exam so frozen/terminated/flagged users cannot bypass with fake names/rolls
    if clean_device_id and exam_record is not None:
        dev_sessions = (
            await db.execute(
                select(ExamSession)
                .where(
                    ExamSession.exam_id == exam_record.id,
                    ExamSession.device_id == clean_device_id,
                )
                .order_by(ExamSession.start_time.desc())
            )
        ).scalars().all()
        for ds in dev_sessions:
            lock_msg = _session_reentry_lock_message(ds)
            if lock_msg:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=lock_msg)
            if ds.end_time is None and ds.trust_score is not None and float(ds.trust_score) < 85.0:
                ds_stu = await db.get(Student, ds.student_id)
                ds_base_roll = (
                    re.sub(r"-[0-9A-F]{4}$", "", ds_stu.roll_no.split("#")[0].strip().upper())
                    if ds_stu and ds_stu.roll_no
                    else ""
                )
                ds_old_first = re.sub(r"[^a-z0-9]", "", (ds_stu.name or "").strip().lower().split()[0]) if (ds_stu and (ds_stu.name or "").strip()) else ""
                ds_new_first = re.sub(r"[^a-z0-9]", "", name.strip().lower().split()[0]) if name.strip() else ""
                same_person = bool(
                    ds_stu
                    and (ds_base_roll == roll_no or ds_stu.roll_no.strip().upper() == roll_no)
                    and ((not ds_old_first) or (not ds_new_first) or (ds_old_first == ds_new_first))
                )
                if not same_person:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="SESSION_LOCKED: Is device par ek active exam session violation ke saath chal raha hai. Naya naam ya roll number daalkar bypass nahi kar sakte.",
                    )

    if exam_record is not None:
        # Check if an existing candidate already completed, got terminated/frozen, or left an open session past ends_at
        existing_stu = None
        if resolved_institute_id is not None:
            existing_stu = (
                await db.execute(
                    select(Student).where(
                        Student.roll_no == roll_no,
                        Student.institute_id == resolved_institute_id,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if not existing_stu:
                scoped_roll_chk = f"{roll_no}#I{resolved_institute_id}"[:50]
                existing_stu = (
                    await db.execute(
                        select(Student).where(
                            Student.roll_no == scoped_roll_chk,
                            Student.institute_id == resolved_institute_id,
                        ).limit(1)
                    )
                ).scalar_one_or_none()
        if not existing_stu:
            existing_stu = (
                await db.execute(select(Student).where(Student.roll_no == roll_no).limit(1))
            ).scalar_one_or_none()
            if (
                existing_stu
                and resolved_institute_id is not None
                and existing_stu.institute_id not in (None, resolved_institute_id)
            ):
                existing_stu = None

        if existing_stu is not None:
            old_first = re.sub(r"[^a-z0-9]", "", (existing_stu.name or "").strip().lower().split()[0]) if (existing_stu.name or "").strip() else ""
            new_first = re.sub(r"[^a-z0-9]", "", name.strip().lower().split()[0]) if name.strip() else ""
            same_candidate = (not old_first) or (not new_first) or (old_first == new_first)

            roll_sessions = (
                await db.execute(
                    select(ExamSession)
                    .where(
                        ExamSession.student_id == existing_stu.id,
                        ExamSession.exam_id == exam_record.id,
                    )
                    .order_by(ExamSession.start_time.desc())
                )
            ).scalars().all()
            for rs in roll_sessions:
                lock_msg = _session_reentry_lock_message(rs)
                if lock_msg and (same_candidate or not clean_device_id or rs.device_id == clean_device_id):
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=lock_msg)

            if same_candidate:
                done_sess = next((s for s in roll_sessions if s.end_time is not None), None)
                if not done_sess and exam_record.ends_at:
                    ea_utc = exam_record.ends_at if exam_record.ends_at.tzinfo else exam_record.ends_at.replace(tzinfo=timezone.utc)
                    if datetime.now(timezone.utc) > ea_utc:
                        lingering = next((s for s in roll_sessions if s.end_time is None), None)
                        if lingering:
                            lingering.end_time = ea_utc
                            await db.commit()
                            done_sess = lingering
                if done_sess is not None:
                    from app.api.exam import compute_session_mcq_result

                    done_result = await compute_session_mcq_result(db, done_sess, exam_record)
                    return JSONResponse(
                        status_code=status.HTTP_409_CONFLICT,
                        content={
                            "detail": "Aapka exam pehle hi submit ho chuka hai. Duplicate attempts allowed nahi hain (Exam already completed).",
                            "result": done_result,
                        },
                    )

        enforce_exam_schedule_window(exam_record)

    duration_minutes = exam_record.duration_minutes if exam_record else 60

    contact = (payload.contact or "").strip()
    email = contact if "@" in contact else f"{roll_no.lower()}@student.examguard.ai"

    # Look up student scoped to this institute first so duplicate roll_no across coachings never collide
    student = None
    if resolved_institute_id is not None:
        student = (
            await db.execute(
                select(Student).where(
                    Student.roll_no == roll_no,
                    Student.institute_id == resolved_institute_id,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if not student:
            scoped_roll = f"{roll_no}#I{resolved_institute_id}"[:50]
            student = (
                await db.execute(
                    select(Student).where(
                        Student.roll_no == scoped_roll,
                        Student.institute_id == resolved_institute_id,
                    ).limit(1)
                )
            ).scalar_one_or_none()

    if not student:
        existing_global_roll = (
            await db.execute(select(Student).where(Student.roll_no == roll_no).limit(1))
        ).scalar_one_or_none()
        if existing_global_roll is not None:
            if existing_global_roll.institute_id is None or (
                resolved_institute_id is not None and existing_global_roll.institute_id == resolved_institute_id
            ):
                student = existing_global_roll
            elif resolved_institute_id is not None:
                roll_no = f"{roll_no}#I{resolved_institute_id}"[:50]
            else:
                # Never match an unscoped demo session onto another institute's student record
                roll_no = f"{roll_no}-DEMO-{secrets.token_hex(2).upper()}"[:50]

    # Prevent a different candidate inside the same institute from overwriting an existing student's name/session when both type the same roll number
    if student is not None:
        old_first = re.sub(r"[^a-z0-9]", "", (student.name or "").strip().lower().split()[0]) if (student.name or "").strip() else ""
        new_first = re.sub(r"[^a-z0-9]", "", name.strip().lower().split()[0]) if name.strip() else ""
        if old_first and new_first and old_first != new_first:
            has_any_session = (
                await db.execute(
                    select(ExamSession.id).where(ExamSession.student_id == student.id).limit(1)
                )
            ).scalar_one_or_none()
            if has_any_session is not None:
                roll_no = f"{roll_no}-{secrets.token_hex(2).upper()}"[:50]
                email = contact if "@" in contact else f"{roll_no.lower()}@student.examguard.ai"
                student = None

    if not student:
        # Guard against duplicate emails across two different roll numbers
        email_conflict = (
            await db.execute(select(Student.id).where(Student.email == email))
        ).scalar_one_or_none()
        safe_email = (
            f"{roll_no.lower().replace('#', '.')}@student.examguard.ai" if email_conflict else email
        )
        if safe_email != email:
            fallback_conflict = (
                await db.execute(select(Student.id).where(Student.email == safe_email))
            ).scalar_one_or_none()
            if fallback_conflict:
                safe_email = f"{roll_no.lower().replace('#', '.')}.{int(datetime.now(timezone.utc).timestamp())}@student.examguard.ai"

        student = Student(
            institute_id=resolved_institute_id,
            name=name,
            roll_no=roll_no,
            email=safe_email,
            is_pin_used=True,
            is_invite_used=True,
        )
        db.add(student)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            student = (await db.execute(select(Student).where(Student.roll_no == roll_no))).scalar_one()
    else:
        student.name = name
        if student.institute_id is None and resolved_institute_id is not None:
            student.institute_id = resolved_institute_id

    # Serialize concurrent double-tap onboarding for the same student so duplicate sessions/credits never happen
    await db.execute(select(Student.id).where(Student.id == student.id).with_for_update())

    # Prevent duplicate attempts / bypassed locks per exam for this student
    stu_exam_filters = [ExamSession.student_id == student.id]
    if exam_record is not None:
        stu_exam_filters.append(ExamSession.exam_id == exam_record.id)
    else:
        stu_exam_filters.append(ExamSession.exam_id.is_(None))

    stu_exam_sessions = (
        await db.execute(
            select(ExamSession).where(*stu_exam_filters).order_by(ExamSession.start_time.desc())
        )
    ).scalars().all()

    for ses in stu_exam_sessions:
        lock_msg = _session_reentry_lock_message(ses)
        if lock_msg:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=lock_msg)

    completed_session = next((s for s in stu_exam_sessions if s.end_time is not None), None)
    if completed_session:
        from app.api.exam import compute_session_mcq_result

        completed_result = await compute_session_mcq_result(db, completed_session, exam_record)
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": "Aapka exam pehle hi submit ho chuka hai. Duplicate attempts allowed nahi hain (Exam already completed).",
                "result": completed_result,
            },
        )

    # Session reuse: reuse existing active session so lowered trust_score & elapsed time persist
    active_session = next((s for s in stu_exam_sessions if s.end_time is None), None)

    if active_session:
        session = active_session
        session.ip_address = client_ip
        session.location = coaching_name_clean
        if clean_device_id and not session.device_id:
            session.device_id = clean_device_id
        if session.institute_id is None and resolved_institute_id is not None:
            session.institute_id = resolved_institute_id
        if session.exam_id is None and exam_record is not None:
            session.exam_id = exam_record.id
    else:
        credit_inst_id = resolved_institute_id if resolved_institute_id is not None else student.institute_id
        consumed = await consume_institute_credit_atomic(db, credit_inst_id)
        session = ExamSession(
            institute_id=resolved_institute_id,
            exam_id=exam_record.id if exam_record else None,
            student_id=student.id,
            ip_address=client_ip,
            device_id=clean_device_id,
            location=coaching_name_clean,
            network_isp=None,
            credit_consumed=consumed,
        )
        db.add(session)
        await db.flush()

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    token = create_access_token(
        {
            "sub": student.roll_no,
            "role": "student",
            "student_id": student.id,
            "institute_id": resolved_institute_id or student.institute_id,
            "exam_id": exam_record.id if exam_record else None,
            "duration_minutes": duration_minutes,
            "roll_no": student.roll_no,
            "session_id": session.id,
            "candidate_name": student.name,
            "coaching_name": coaching_name_clean,
        }
    )
    return TokenResponse(
        access_token=token,
        role="student",
        student_id=student.id,
        session_id=session.id,
        roll_no=student.roll_no,
        institute_id=resolved_institute_id or student.institute_id,
        full_name=student.name,
        redirect_url="student-dashboard.html",
    )


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=12, max_length=255)
    new_password: str = Field(..., min_length=6, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class ChangePinRequest(BaseModel):
    current_pin: str | None = Field(default=None, min_length=6, max_length=6)
    new_pin: str = Field(..., min_length=6, max_length=6, pattern=r"^[A-Za-z0-9]{6}$")


class MfaToggleRequest(BaseModel):
    enable: bool
    code: str | None = None


@router.get("/me")
async def get_auth_me(
    subject: dict = Depends(get_current_subject),
    db: AsyncSession = Depends(get_db),
):
    role = subject.get("role")
    is_super = is_super_admin_subject(subject)
    inst_id = subject.get("institute_id")
    user_id = subject.get("user_id")
    student_id = subject.get("student_id")

    inst_data = None
    settings_data = None
    if inst_id is not None:
        inst = (await db.execute(select(Institute).where(Institute.id == int(inst_id)))).scalar_one_or_none()
        if inst:
            inst_data = {
                "id": inst.id,
                "name": inst.name,
                "code": inst.code,
                "status": inst.status,
            }
        iset = (
            await db.execute(
                select(InstituteSettings).where(InstituteSettings.institute_id == int(inst_id))
            )
        ).scalar_one_or_none()
        if iset:
            settings_data = {
                "logo_url": iset.logo_url,
                "primary_color": iset.primary_color,
                "accent_color": iset.accent_color,
                "enable_parent_portal": bool(iset.enable_parent_portal),
                "result_release_policy": iset.result_release_policy,
            }

    user_data = None
    if user_id is not None:
        usr = (await db.execute(select(User).where(User.id == int(user_id)))).scalar_one_or_none()
        if usr:
            user_data = {
                "id": usr.id,
                "email": usr.email,
                "full_name": usr.full_name,
                "phone": usr.phone,
                "mfa_enabled": bool(usr.mfa_enabled),
            }

    student_data = None
    if student_id is not None:
        stu = (await db.execute(select(Student).where(Student.id == int(student_id)))).scalar_one_or_none()
        if stu:
            student_data = {
                "id": stu.id,
                "roll_no": stu.roll_no,
                "name": stu.name,
                "email": stu.email,
                "phone": stu.phone,
            }

    return {
        "subject": subject.get("sub"),
        "role": role,
        "is_super_admin": is_super,
        "redirect_url": _redirect_for_role(str(role or ""), is_super),
        "institute": inst_data,
        "institute_settings": settings_data,
        "user": user_data,
        "student": student_data,
    }


@router.post("/logout")
async def logout_session(
    request: Request,
    subject: dict = Depends(get_current_subject),
    db: AsyncSession = Depends(get_db),
):
    await record_audit_log(
        db,
        action="LOGOUT",
        resource_type="auth",
        actor_user_id=subject.get("user_id"),
        actor_identifier=str(subject.get("sub") or "unknown"),
        actor_role=str(subject.get("role") or "unknown"),
        institute_id=subject.get("institute_id"),
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"status": "logged_out"}


@router.post("/forgot-password")
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    client_ip = get_client_ip(request)
    check_rate_limit(f"forgot-password:{client_ip}", settings.LOGIN_RATE_LIMIT_PER_MINUTE)
    email_clean = str(payload.email).strip().lower()

    user = (
        await db.execute(select(User).where(func.lower(User.email) == email_clean))
    ).scalar_one_or_none()

    email_dispatched = False
    delivery_status = "processed"
    if user and user.is_active:
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        db.add(
            PasswordResetToken(
                user_id=user.id,
                email=email_clean,
                token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=30),
            )
        )
        await db.commit()

        reset_link = f"{settings.FRONTEND_URL.rstrip('/')}/src/pages/login.html?reset_token={raw_token}"
        body = (
            f"Hello {user.full_name},\n\n"
            f"Use the following password reset token within 30 minutes:\n{raw_token}\n\n"
            f"Or open: {reset_link}\n"
        )
        try:
            await asyncio.to_thread(send_email, email_clean, "ExamGuard AI Password Reset", body)
            email_dispatched = True
            delivery_status = "sent"
        except EmailConfigurationError:
            delivery_status = "smtp_not_configured"
        except EmailDeliveryError:
            delivery_status = "smtp_delivery_failed"

        await record_audit_log(
            db,
            action="PASSWORD_RESET_REQUESTED",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=user.id,
            actor_identifier=email_clean,
            actor_role=user.global_role,
            ip_address=client_ip,
            details={"delivery_status": delivery_status},
            commit=True,
        )

    return {
        "status": delivery_status,
        "email_dispatched": email_dispatched,
        "message": "If an active account matches that email address, password reset instructions have been processed.",
    }


@router.post("/reset-password")
async def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    check_rate_limit(f"reset-password:{get_client_ip(request)}", settings.LOGIN_RATE_LIMIT_PER_MINUTE)
    token_hash = hashlib.sha256(payload.token.strip().encode("utf-8")).hexdigest()
    rec = (
        await db.execute(
            select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
        )
    ).scalar_one_or_none()
    now_utc = datetime.now(timezone.utc)
    if not rec or rec.used_at is not None or _as_aware_utc(rec.expires_at) < now_utc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset token.",
        )

    user = (
        await db.execute(select(User).where(User.id == rec.user_id))
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found.")

    new_hash = hash_secret(payload.new_password)
    user.password_hash = new_hash
    user.failed_login_attempts = 0
    user.locked_until = None
    rec.used_at = now_utc

    inst_memberships = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.user_id == user.id,
                InstituteMembership.role == "INSTITUTE_ADMIN",
            )
        )
    ).scalars().all()
    for mem in inst_memberships:
        inst = (await db.execute(select(Institute).where(Institute.id == mem.institute_id))).scalar_one_or_none()
        if inst:
            inst.password_hash = new_hash

    await record_audit_log(
        db,
        action="PASSWORD_RESET_COMPLETED",
        resource_type="user",
        resource_id=user.id,
        actor_user_id=user.id,
        actor_identifier=user.email,
        actor_role=user.global_role,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"status": "password_reset_success"}


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    subject: dict = Depends(get_current_subject),
    db: AsyncSession = Depends(get_db),
):
    user_id = subject.get("user_id")
    inst_id = subject.get("institute_id")
    new_hash = hash_secret(payload.new_password)

    if user_id:
        user = (await db.execute(select(User).where(User.id == int(user_id)))).scalar_one_or_none()
        if not user or not verify_secret(payload.current_password, user.password_hash):
            raise HTTPException(status_code=400, detail="Current password is incorrect.")
        user.password_hash = new_hash
    elif inst_id:
        inst = (await db.execute(select(Institute).where(Institute.id == int(inst_id)))).scalar_one_or_none()
        if not inst or not verify_secret(payload.current_password, inst.password_hash):
            raise HTTPException(status_code=400, detail="Current password is incorrect.")
        inst.password_hash = new_hash
    else:
        raise HTTPException(status_code=400, detail="Password change is not supported for this account type.")

    await record_audit_log(
        db,
        action="PASSWORD_CHANGED",
        resource_type="auth",
        actor_user_id=user_id,
        actor_identifier=str(subject.get("sub") or "user"),
        actor_role=str(subject.get("role") or "user"),
        institute_id=inst_id,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"status": "password_changed"}


@router.post("/change-pin")
async def change_student_pin(
    payload: ChangePinRequest,
    request: Request,
    subject: dict = Depends(require_student),
    db: AsyncSession = Depends(get_db),
):
    student_id = subject.get("student_id")
    student = (await db.execute(select(Student).where(Student.id == int(student_id)))).scalar_one_or_none()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found.")
    if payload.current_pin and student.secret_pin:
        if not verify_secret(payload.current_pin.strip().upper(), student.secret_pin):
            raise HTTPException(status_code=400, detail="Current PIN is incorrect.")

    student.secret_pin = hash_secret(payload.new_pin.strip().upper())
    student.is_pin_used = False
    await record_audit_log(
        db,
        action="STUDENT_PIN_CHANGED",
        resource_type="student",
        resource_id=student.id,
        actor_identifier=student.roll_no or str(student.id),
        actor_role="student",
        institute_id=student.institute_id,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"status": "pin_updated"}


@router.post("/mfa/setup")
async def setup_mfa(
    subject: dict = Depends(get_current_subject),
    db: AsyncSession = Depends(get_db),
):
    user_id = subject.get("user_id")
    if not user_id:
        raise HTTPException(status_code=400, detail="MFA requires a registered user record.")
    user = (await db.execute(select(User).where(User.id == int(user_id)))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    secret_bytes = secrets.token_bytes(20)
    secret_b32 = base64.b32encode(secret_bytes).decode("ascii").rstrip("=")
    user.mfa_secret = secret_b32
    await db.commit()
    otpauth_uri = f"otpauth://totp/ExamGuardAI:{user.email}?secret={secret_b32}&issuer=ExamGuardAI"
    return {"secret": secret_b32, "otpauth_uri": otpauth_uri, "mfa_enabled": bool(user.mfa_enabled)}


class PublicInstituteRegister(BaseModel):
    name: str = Field(..., min_length=2, max_length=180)
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=6, max_length=100)
    contact_person: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=30)
    email: str | None = Field(default=None, max_length=255)


@router.post("/register-institute", status_code=status.HTTP_201_CREATED)
async def register_public_institute(
    payload: PublicInstituteRegister,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _super_admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    """Super-Admin-only institute creation endpoint (public self-registration disabled)."""
    client_ip = get_client_ip(request)
    check_rate_limit(f"register-institute:{client_ip}", 30)

    clean_name = payload.name.strip()
    clean_username = re.sub(r"\s+", "", payload.username.strip().lower())
    if len(clean_username) < 3:
        raise HTTPException(status_code=400, detail="Login username must be at least 3 characters.")

    clean_email = (
        payload.email.strip().lower()
        if payload.email and payload.email.strip()
        else f"{clean_username}@institute.examguard.ai"
    )

    existing_inst = (
        await db.execute(
            select(Institute).where(
                or_(
                    func.lower(Institute.name) == clean_name.lower(),
                    func.lower(Institute.username) == clean_username,
                    func.lower(Institute.email) == clean_email,
                )
            ).limit(1)
        )
    ).scalar_one_or_none()
    if existing_inst:
        raise HTTPException(
            status_code=409,
            detail="An institute with this name, username, or email is already registered.",
        )

    prefix = "".join(ch for ch in clean_name.upper() if ch.isalnum())[:8] or "INST"
    code = f"{prefix}-{secrets.token_hex(2).upper()}"
    while (
        await db.execute(select(Institute.id).where(func.lower(Institute.code) == code.lower()))
    ).scalar_one_or_none():
        code = f"{prefix}-{secrets.token_hex(3).upper()}"

    pw_hash = hash_secret(payload.password)
    inst = Institute(
        name=clean_name,
        code=code,
        username=clean_username,
        password_hash=pw_hash,
        contact_person=payload.contact_person.strip() if payload.contact_person else None,
        phone=payload.phone.strip() if payload.phone else None,
        email=clean_email,
        test_limit=0,
        tests_used=0,
        is_active=True,
        status="ACTIVE",
    )
    db.add(inst)
    await db.flush()
    db.add(InstituteSettings(institute_id=inst.id))

    existing_usr = (
        await db.execute(
            select(User).where(
                or_(
                    func.lower(User.email) == clean_email,
                    func.lower(User.username) == clean_username,
                )
            ).limit(1)
        )
    ).scalar_one_or_none()
    if not existing_usr:
        existing_usr = User(
            email=clean_email,
            username=clean_username,
            full_name=inst.contact_person or inst.name,
            phone=inst.phone,
            password_hash=pw_hash,
            global_role="USER",
            is_active=True,
        )
        db.add(existing_usr)
        await db.flush()
        db.add(
            InstituteMembership(
                institute_id=inst.id,
                user_id=existing_usr.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
        )

    await record_audit_log(
        db,
        action="INSTITUTE_SELF_REGISTERED",
        resource_type="institute",
        resource_id=inst.id,
        actor_identifier=clean_username,
        actor_role="INSTITUTE_ADMIN",
        institute_id=inst.id,
        ip_address=client_ip,
    )
    await db.commit()
    return {
        "id": inst.id,
        "name": inst.name,
        "code": inst.code,
        "username": inst.username,
        "test_limit": inst.test_limit,
        "message": "Institute registered successfully! Sign in under Staff & Admin Portal. Contact Super Admin to activate test credits.",
    }


@router.post("/mfa/toggle")
async def toggle_mfa(
    payload: MfaToggleRequest,
    subject: dict = Depends(get_current_subject),
    db: AsyncSession = Depends(get_db),
):
    user_id = subject.get("user_id")
    if not user_id:
        raise HTTPException(status_code=400, detail="MFA requires a registered user record.")
    user = (await db.execute(select(User).where(User.id == int(user_id)))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    if payload.enable:
        if not user.mfa_secret or not _verify_totp(user.mfa_secret, payload.code):
            raise HTTPException(status_code=400, detail="Valid 6-digit authenticator code required to enable MFA.")
        user.mfa_enabled = True
    else:
        user.mfa_enabled = False
    await db.commit()
    return {"mfa_enabled": bool(user.mfa_enabled)}


