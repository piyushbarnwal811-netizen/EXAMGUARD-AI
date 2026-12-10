from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import AliasChoices, BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.geofence import get_client_ip
from app.core.security import hash_secret, require_super_admin
from app.db.models import (
    Announcement,
    AuditLog,
    Exam,
    ExamSession,
    Institute,
    InstituteMembership,
    InstituteSettings,
    InstituteSubscription,
    Invoice,
    PaymentTransaction,
    PlatformSettings,
    Student,
    SubscriptionPlan,
    SupportTicket,
    User,
)
from app.db.session import get_db
from app.services.audit_service import record_audit_log
from app.services.credit_service import (
    apply_credit_management,
    serialize_institute_credit_usage,
)
from app.services.notification_service import create_notification

router = APIRouter(prefix="/super-admin", tags=["super-admin"])
settings = get_settings()


class SuperInstituteCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=180)
    username: str = Field(..., min_length=3, max_length=100)
    password: str = Field(..., min_length=4, max_length=100)
    contact_person: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=30)
    email: str | None = Field(default=None, max_length=255)
    address: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=255)
    plan_id: int | None = None


class SuperInstituteUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    contact_person: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=30)
    email: str | None = Field(default=None, max_length=255)
    address: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=255)
    max_students: int | None = Field(default=None, ge=1, le=500000)
    max_teachers: int | None = Field(default=None, ge=1, le=50000)
    max_exams: int | None = Field(default=None, ge=1, le=50000)


class InstituteStatusChange(BaseModel):
    status: str = Field(..., pattern=r"^(ACTIVE|SUSPENDED|DEACTIVATED)$")


class AdminResetPasswordPayload(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=128)


class PlanCreateUpdate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    code: str = Field(..., min_length=2, max_length=40)
    description: str | None = None
    price_monthly: float = Field(default=0.0, ge=0.0)
    price_quarterly: float = Field(default=0.0, ge=0.0)
    price_annual: float = Field(default=0.0, ge=0.0)
    max_students: int = Field(default=100, ge=1)
    max_teachers: int = Field(default=10, ge=1)
    max_exams: int = Field(default=25, ge=1)
    storage_limit_mb: int = Field(default=1024, ge=10)
    is_active: bool = True


class AssignSubscriptionRequest(BaseModel):
    plan_id: int
    billing_cycle: str = Field(default="MONTHLY", pattern=r"^(MONTHLY|QUARTERLY|ANNUAL|TRIAL)$")
    status: str = Field(default="ACTIVE", pattern=r"^(ACTIVE|TRIAL|PAST_DUE|EXPIRED|CANCELLED)$")
    amount_paid_inr: float = Field(default=0.0, ge=0.0)
    notes: str | None = None


class AnnouncementCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    message: str = Field(..., min_length=2, max_length=3000)
    target_role: str = Field(default="ALL", max_length=30)
    institute_id: int | None = None
    is_active: bool = True


class SupportTicketUpdate(BaseModel):
    status: str = Field(..., pattern=r"^(OPEN|IN_PROGRESS|RESOLVED|CLOSED)$")
    resolution_notes: str | None = None


class PlatformSettingsUpdate(BaseModel):
    platform_name: str | None = Field(default=None, min_length=2, max_length=120)
    maintenance_mode: bool | None = None
    maintenance_message: str | None = None
    support_email: str | None = None
    feature_flags: dict[str, bool] | None = None


class RazorpayOrderRequest(BaseModel):
    institute_id: int
    plan_id: int
    billing_cycle: str = Field(default="MONTHLY", pattern=r"^(MONTHLY|QUARTERLY|ANNUAL)$")


class RazorpayVerifyRequest(BaseModel):
    transaction_id: int
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def _plan_price(plan: SubscriptionPlan, cycle: str) -> float:
    if cycle == "QUARTERLY":
        return float(plan.price_quarterly)
    if cycle == "ANNUAL":
        return float(plan.price_annual)
    if cycle == "TRIAL":
        return 0.0
    return float(plan.price_monthly)


def _cycle_days(cycle: str) -> int:
    if cycle == "TRIAL":
        return 14
    if cycle == "QUARTERLY":
        return 90
    if cycle == "ANNUAL":
        return 365
    return 30


@router.get("/dashboard")
async def get_super_admin_dashboard(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    month_start = now_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    expiring_cutoff = now_utc + timedelta(days=14)

    tenant_inst_filter = func.upper(Institute.code) != "SUPER-ADMIN"
    total_institutes = (await db.execute(select(func.count(Institute.id)).where(tenant_inst_filter))).scalar_one()
    active_institutes = (
        await db.execute(
            select(func.count(Institute.id)).where(
                tenant_inst_filter, Institute.is_active.is_(True), Institute.status == "ACTIVE"
            )
        )
    ).scalar_one()
    suspended_institutes = (
        await db.execute(
            select(func.count(Institute.id)).where(
                tenant_inst_filter, or_(Institute.is_active.is_(False), Institute.status == "SUSPENDED")
            )
        )
    ).scalar_one()

    total_students = (await db.execute(select(func.count(Student.id)).where(Student.deleted_at.is_(None)))).scalar_one()
    total_teachers = (
        await db.execute(
            select(func.count(InstituteMembership.id)).where(
                InstituteMembership.role == "TEACHER", InstituteMembership.is_active.is_(True)
            )
        )
    ).scalar_one()
    total_invigilators = (
        await db.execute(
            select(func.count(InstituteMembership.id)).where(
                InstituteMembership.role == "INVIGILATOR", InstituteMembership.is_active.is_(True)
            )
        )
    ).scalar_one()
    total_exams = (await db.execute(select(func.count(Exam.id)))).scalar_one()
    completed_exams = (
        await db.execute(select(func.count(Exam.id)).where(Exam.status == "ENDED"))
    ).scalar_one()
    upcoming_exams = (
        await db.execute(select(func.count(Exam.id)).where(Exam.status.in_(["DRAFT", "SCHEDULED"])))
    ).scalar_one()
    live_exams = (
        await db.execute(select(func.count(Exam.id)).where(Exam.status == "LIVE"))
    ).scalar_one()
    total_attempts = (await db.execute(select(func.count(ExamSession.id)))).scalar_one()

    total_revenue = (
        await db.execute(
            select(func.coalesce(func.sum(PaymentTransaction.amount_inr), 0.0)).where(
                PaymentTransaction.status == "PAID"
            )
        )
    ).scalar_one()
    monthly_revenue = (
        await db.execute(
            select(func.coalesce(func.sum(PaymentTransaction.amount_inr), 0.0)).where(
                PaymentTransaction.status == "PAID",
                PaymentTransaction.created_at >= month_start,
            )
        )
    ).scalar_one()

    active_subscriptions = (
        await db.execute(
            select(func.count(InstituteSubscription.id)).where(
                InstituteSubscription.status.in_(["ACTIVE", "TRIAL"])
            )
        )
    ).scalar_one()
    expiring_subscriptions = (
        await db.execute(
            select(func.count(InstituteSubscription.id)).where(
                InstituteSubscription.status.in_(["ACTIVE", "TRIAL"]),
                InstituteSubscription.expires_at.is_not(None),
                InstituteSubscription.expires_at <= expiring_cutoff,
            )
        )
    ).scalar_one()

    # Growth charts grouped by YYYY-MM
    insts = (
        await db.execute(select(Institute).where(tenant_inst_filter).order_by(Institute.created_at.asc()))
    ).scalars().all()
    students = (
        await db.execute(select(Student.created_at).where(Student.deleted_at.is_(None)))
    ).scalars().all()
    exams = (await db.execute(select(Exam.created_at))).scalars().all()
    txns = (
        await db.execute(
            select(PaymentTransaction.created_at, PaymentTransaction.amount_inr).where(
                PaymentTransaction.status == "PAID"
            )
        )
    ).all()

    def _bucket_months(dates: list[datetime | None]) -> dict[str, int]:
        out: dict[str, int] = {}
        for dt in dates:
            if not dt:
                continue
            key = dt.strftime("%Y-%m")
            out[key] = out.get(key, 0) + 1
        return out

    reg_by_month = _bucket_months([i.created_at for i in insts])
    stu_by_month = _bucket_months(list(students))
    ex_by_month = _bucket_months(list(exams))
    rev_by_month: dict[str, float] = {}
    for dt, amt in txns:
        if dt:
            key = dt.strftime("%Y-%m")
            rev_by_month[key] = round(rev_by_month.get(key, 0.0) + float(amt or 0.0), 2)

    # Plan distribution
    plan_dist_rows = (
        await db.execute(
            select(SubscriptionPlan.name, func.count(InstituteSubscription.id))
            .join(InstituteSubscription, InstituteSubscription.plan_id == SubscriptionPlan.id)
            .group_by(SubscriptionPlan.name)
        )
    ).all()

    # Institute usage table (aggregate metrics only - no student answers/recordings)
    stu_counts = dict(
        (
            await db.execute(
                select(Student.institute_id, func.count(Student.id))
                .where(Student.deleted_at.is_(None), Student.institute_id.is_not(None))
                .group_by(Student.institute_id)
            )
        ).all()
    )
    exam_counts = dict(
        (
            await db.execute(
                select(Exam.institute_id, func.count(Exam.id))
                .where(Exam.institute_id.is_not(None))
                .group_by(Exam.institute_id)
            )
        ).all()
    )
    attempt_counts = dict(
        (
            await db.execute(
                select(ExamSession.institute_id, func.count(ExamSession.id))
                .where(ExamSession.institute_id.is_not(None))
                .group_by(ExamSession.institute_id)
            )
        ).all()
    )

    inst_usage = [
        {
            "id": inst.id,
            "name": inst.name,
            "code": inst.code,
            "status": inst.status,
            "students_count": int(stu_counts.get(inst.id, 0)),
            "max_students": inst.max_students,
            "exams_count": int(exam_counts.get(inst.id, 0)),
            "max_exams": inst.max_exams,
            "attempts_count": int(attempt_counts.get(inst.id, 0)),
        }
        for inst in insts
    ]

    return {
        "kpis": {
            "total_institutes": int(total_institutes or 0),
            "active_institutes": int(active_institutes or 0),
            "suspended_institutes": int(suspended_institutes or 0),
            "total_students": int(total_students or 0),
            "total_teachers": int(total_teachers or 0),
            "total_invigilators": int(total_invigilators or 0),
            "total_exams": int(total_exams or 0),
            "completed_exams": int(completed_exams or 0),
            "upcoming_exams": int(upcoming_exams or 0),
            "live_exams": int(live_exams or 0),
            "total_exam_attempts": int(total_attempts or 0),
            "total_revenue_inr": round(float(total_revenue or 0.0), 2),
            "monthly_revenue_inr": round(float(monthly_revenue or 0.0), 2),
            "active_subscriptions": int(active_subscriptions or 0),
            "expiring_subscriptions": int(expiring_subscriptions or 0),
        },
        "charts": {
            "monthly_institutes": reg_by_month,
            "monthly_revenue": rev_by_month,
            "monthly_exams": ex_by_month,
            "monthly_students": stu_by_month,
            "subscription_distribution": [
                {"plan": name, "count": int(cnt)} for name, cnt in plan_dist_rows
            ],
        },
        "institute_usage": inst_usage,
    }


@router.get("/institutes")
async def list_platform_institutes(
    search: str | None = Query(default=None),
    status_filter: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    stmt = select(Institute).where(func.upper(Institute.code) != "SUPER-ADMIN").order_by(Institute.id.desc())
    if status_filter:
        stmt = stmt.where(Institute.status == status_filter.strip().upper())
    institutes = (await db.execute(stmt)).scalars().all()
    if search:
        term = search.strip().lower()
        institutes = [
            i for i in institutes
            if term in i.name.lower() or term in i.code.lower() or (i.email and term in i.email.lower())
        ]

    plans_by_id = {p.id: p.name for p in (await db.execute(select(SubscriptionPlan))).scalars().all()}
    subs_by_inst = {}
    for s in (await db.execute(select(InstituteSubscription).order_by(InstituteSubscription.id.desc()))).scalars().all():
        if s.institute_id not in subs_by_inst:
            subs_by_inst[s.institute_id] = s

    stu_counts = dict(
        (
            await db.execute(
                select(Student.institute_id, func.count(Student.id))
                .where(Student.deleted_at.is_(None), Student.institute_id.is_not(None))
                .group_by(Student.institute_id)
            )
        ).all()
    )
    teacher_counts = dict(
        (
            await db.execute(
                select(InstituteMembership.institute_id, func.count(InstituteMembership.id))
                .where(InstituteMembership.role == "TEACHER", InstituteMembership.is_active.is_(True))
                .group_by(InstituteMembership.institute_id)
            )
        ).all()
    )
    exam_counts = dict(
        (
            await db.execute(
                select(Exam.institute_id, func.count(Exam.id))
                .where(Exam.institute_id.is_not(None))
                .group_by(Exam.institute_id)
            )
        ).all()
    )

    out = []
    for inst in institutes:
        sub = subs_by_inst.get(inst.id)
        out.append(
            {
                "id": inst.id,
                "name": inst.name,
                "code": inst.code,
                "username": inst.username,
                "contact_person": inst.contact_person,
                "phone": inst.phone,
                "email": inst.email,
                "address": inst.address,
                "website": inst.website,
                "status": inst.status,
                "is_active": bool(inst.is_active),
                "max_students": inst.max_students,
                "max_teachers": inst.max_teachers,
                "max_exams": inst.max_exams,
                "students_count": int(stu_counts.get(inst.id, 0)),
                "teachers_count": int(teacher_counts.get(inst.id, 0)),
                "exams_count": int(exam_counts.get(inst.id, 0)),
                "subscription_plan": plans_by_id.get(sub.plan_id, "Free Trial") if sub else "Unassigned",
                "subscription_status": sub.status if sub else "NONE",
                "subscription_expires_at": sub.expires_at.isoformat() if sub and sub.expires_at else None,
                "created_at": inst.created_at.isoformat() if inst.created_at else None,
            }
        )
    return out


@router.get("/institutes/{institute_id}")
async def get_platform_institute_detail(
    institute_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    if not inst:
        raise HTTPException(status_code=404, detail="Institute not found.")

    iset = (
        await db.execute(select(InstituteSettings).where(InstituteSettings.institute_id == institute_id))
    ).scalar_one_or_none()
    sub = (
        await db.execute(
            select(InstituteSubscription)
            .where(InstituteSubscription.institute_id == institute_id)
            .order_by(InstituteSubscription.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    plan = await db.get(SubscriptionPlan, sub.plan_id) if sub else None

    students_cnt = (
        await db.execute(
            select(func.count(Student.id)).where(Student.institute_id == institute_id, Student.deleted_at.is_(None))
        )
    ).scalar_one()
    teachers_cnt = (
        await db.execute(
            select(func.count(InstituteMembership.id)).where(
                InstituteMembership.institute_id == institute_id,
                InstituteMembership.role == "TEACHER",
            )
        )
    ).scalar_one()
    exams_cnt = (
        await db.execute(select(func.count(Exam.id)).where(Exam.institute_id == institute_id))
    ).scalar_one()
    attempts_cnt = (
        await db.execute(select(func.count(ExamSession.id)).where(ExamSession.institute_id == institute_id))
    ).scalar_one()

    staff_rows = (
        await db.execute(
            select(User.id, User.full_name, User.email, InstituteMembership.role, InstituteMembership.is_active)
            .join(InstituteMembership, InstituteMembership.user_id == User.id)
            .where(InstituteMembership.institute_id == institute_id)
        )
    ).all()

    exams = (
        await db.execute(
            select(Exam.id, Exam.title, Exam.status, Exam.exam_mode, Exam.starts_at)
            .where(Exam.institute_id == institute_id)
            .order_by(Exam.id.desc())
            .limit(25)
        )
    ).all()

    await record_audit_log(
        db,
        action="SUPER_ADMIN_VIEW_INSTITUTE_PROFILE",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
        commit=True,
    )

    return {
        "profile": {
            "id": inst.id,
            "name": inst.name,
            "code": inst.code,
            "username": inst.username,
            "contact_person": inst.contact_person,
            "phone": inst.phone,
            "email": inst.email,
            "address": inst.address,
            "website": inst.website,
            "status": inst.status,
            "is_active": bool(inst.is_active),
            "max_students": inst.max_students,
            "max_teachers": inst.max_teachers,
            "max_exams": inst.max_exams,
            "logo_url": iset.logo_url if iset else None,
            "created_at": inst.created_at.isoformat() if inst.created_at else None,
        },
        "usage": {
            "students_count": int(students_cnt or 0),
            "teachers_count": int(teachers_cnt or 0),
            "exams_count": int(exams_cnt or 0),
            "attempts_count": int(attempts_cnt or 0),
        },
        "subscription": {
            "plan_id": plan.id if plan else None,
            "plan_name": plan.name if plan else None,
            "billing_cycle": sub.billing_cycle if sub else None,
            "status": sub.status if sub else "NONE",
            "expires_at": sub.expires_at.isoformat() if sub and sub.expires_at else None,
        },
        "staff": [
            {"user_id": r[0], "full_name": r[1], "email": r[2], "role": r[3], "is_active": bool(r[4])}
            for r in staff_rows
        ],
        "recent_exams": [
            {
                "id": e[0],
                "title": e[1],
                "status": e[2],
                "exam_mode": e[3],
                "starts_at": e[4].isoformat() if e[4] else None,
            }
            for e in exams
        ],
    }


@router.post("/institutes", status_code=status.HTTP_201_CREATED)
async def create_platform_institute(
    payload: SuperInstituteCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    clean_name = payload.name.strip()
    clean_username = payload.username.strip().lower()
    clean_email = payload.email.strip().lower() if payload.email and payload.email.strip() else f"{clean_username}@institute.examguard.ai"

    dup_inst = (
        await db.execute(
            select(Institute).where(
                (func.lower(Institute.name) == clean_name.lower())
                | (func.lower(Institute.username) == clean_username)
            )
        )
    ).scalar_one_or_none()
    if dup_inst:
        raise HTTPException(
            status_code=409,
            detail="An institute with this name or login username already exists.",
        )

    code_prefix = "".join(ch for ch in clean_name.upper() if ch.isalnum())[:6] or "INST"
    clean_code = f"{code_prefix}-{int(datetime.now(timezone.utc).timestamp()) % 10000}-{secrets.token_hex(2).upper()}"
    while (
        await db.execute(select(Institute.id).where(func.lower(Institute.code) == clean_code.lower()))
    ).scalar_one_or_none():
        clean_code = f"{code_prefix}-{secrets.token_hex(3).upper()}"

    plan = await db.get(SubscriptionPlan, payload.plan_id) if payload.plan_id else None
    if not plan:
        plan = (await db.execute(select(SubscriptionPlan).where(SubscriptionPlan.code == "STARTER"))).scalar_one_or_none()

    pw_hash = hash_secret(payload.password)
    inst = Institute(
        name=clean_name,
        code=clean_code,
        username=clean_username,
        password_hash=pw_hash,
        contact_person=payload.contact_person.strip() if payload.contact_person else None,
        phone=payload.phone.strip() if payload.phone else None,
        email=clean_email,
        address=payload.address.strip() if payload.address else None,
        website=payload.website.strip() if payload.website else None,
        max_students=plan.max_students if plan else 500,
        max_teachers=plan.max_teachers if plan else 25,
        max_exams=plan.max_exams if plan else 100,
        is_active=True,
        status="ACTIVE",
    )
    db.add(inst)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Institute name, code, or username already exists.") from exc

    db.add(InstituteSettings(institute_id=inst.id))

    existing_usr = (
        await db.execute(
            select(User).where(
                (func.lower(User.email) == clean_email)
                | (func.lower(User.username) == clean_username)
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
    else:
        existing_usr.password_hash = pw_hash
        existing_usr.is_active = True

    existing_mem = (
        await db.execute(
            select(InstituteMembership).where(
                InstituteMembership.institute_id == inst.id,
                InstituteMembership.user_id == existing_usr.id,
            )
        )
    ).scalar_one_or_none()
    if not existing_mem:
        db.add(
            InstituteMembership(
                institute_id=inst.id,
                user_id=existing_usr.id,
                role="INSTITUTE_ADMIN",
                is_active=True,
            )
        )
    if plan:
        now_utc = datetime.now(timezone.utc)
        db.add(
            InstituteSubscription(
                institute_id=inst.id,
                plan_id=plan.id,
                billing_cycle="MONTHLY",
                status="ACTIVE" if plan.price_monthly == 0 else "TRIAL",
                started_at=now_utc,
                expires_at=now_utc + timedelta(days=30),
            )
        )

    await record_audit_log(
        db,
        action="SUPER_ADMIN_CREATED_INSTITUTE",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
    )
    await db.commit()
    return {"id": inst.id, "name": inst.name, "code": inst.code, "username": inst.username}


@router.patch("/institutes/{institute_id}")
async def update_platform_institute(
    institute_id: int,
    payload: SuperInstituteUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    if not inst or inst.code == "SUPER-ADMIN":
        raise HTTPException(status_code=404, detail="Institute not found.")

    for field in ["name", "contact_person", "phone", "email", "address", "website", "max_students", "max_teachers", "max_exams"]:
        val = getattr(payload, field)
        if val is not None:
            setattr(inst, field, val.strip() if isinstance(val, str) else val)

    await record_audit_log(
        db,
        action="SUPER_ADMIN_UPDATED_INSTITUTE",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
    )
    await db.commit()
    return {"id": inst.id, "name": inst.name, "status": inst.status}


@router.post("/institutes/{institute_id}/status")
async def change_platform_institute_status(
    institute_id: int,
    payload: InstituteStatusChange,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    if not inst or inst.code == "SUPER-ADMIN":
        raise HTTPException(status_code=404, detail="Institute not found.")

    inst.status = payload.status
    inst.is_active = payload.status == "ACTIVE"
    await create_notification(
        db,
        institute_id=inst.id,
        target_role="INSTITUTE_ADMIN",
        title=f"Institute Account Status: {inst.status}",
        message=f"Platform administration updated {inst.name} status to {inst.status}.",
        category="PLATFORM",
    )
    await record_audit_log(
        db,
        action=f"INSTITUTE_STATUS_{payload.status}",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"id": inst.id, "status": inst.status, "is_active": inst.is_active}


@router.post("/institutes/{institute_id}/reset-admin-access")
async def reset_institute_admin_access(
    institute_id: int,
    payload: AdminResetPasswordPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    if not inst or inst.code == "SUPER-ADMIN":
        raise HTTPException(status_code=404, detail="Institute not found.")

    new_hash = hash_secret(payload.new_password)
    inst.password_hash = new_hash
    admin_users = (
        await db.execute(
            select(User)
            .join(InstituteMembership, InstituteMembership.user_id == User.id)
            .where(
                InstituteMembership.institute_id == inst.id,
                InstituteMembership.role == "INSTITUTE_ADMIN",
            )
        )
    ).scalars().all()
    for usr in admin_users:
        usr.password_hash = new_hash
        usr.failed_login_attempts = 0
        usr.locked_until = None

    await record_audit_log(
        db,
        action="SUPER_ADMIN_RESET_INSTITUTE_ACCESS",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
        commit=True,
    )
    return {"status": "access_reset", "institute_id": inst.id}


@router.get("/plans")
async def list_plans(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    plans = (await db.execute(select(SubscriptionPlan).order_by(SubscriptionPlan.price_monthly.asc()))).scalars().all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "code": p.code,
            "description": p.description,
            "price_monthly": p.price_monthly,
            "price_quarterly": p.price_quarterly,
            "price_annual": p.price_annual,
            "max_students": p.max_students,
            "max_teachers": p.max_teachers,
            "max_exams": p.max_exams,
            "storage_limit_mb": p.storage_limit_mb,
            "is_active": bool(p.is_active),
        }
        for p in plans
    ]


@router.post("/plans", status_code=status.HTTP_201_CREATED)
async def create_plan(
    payload: PlanCreateUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    plan = SubscriptionPlan(
        name=payload.name.strip(),
        code=payload.code.strip().upper(),
        description=payload.description,
        price_monthly=payload.price_monthly,
        price_quarterly=payload.price_quarterly,
        price_annual=payload.price_annual,
        max_students=payload.max_students,
        max_teachers=payload.max_teachers,
        max_exams=payload.max_exams,
        storage_limit_mb=payload.storage_limit_mb,
        is_active=payload.is_active,
    )
    db.add(plan)
    try:
        await db.commit()
        await db.refresh(plan)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Subscription plan name or code already exists.") from exc
    return {"id": plan.id, "name": plan.name, "code": plan.code}


@router.patch("/plans/{plan_id}")
async def update_plan(
    plan_id: int,
    payload: PlanCreateUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    plan = await db.get(SubscriptionPlan, plan_id)
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found.")
    for field in [
        "name",
        "code",
        "description",
        "price_monthly",
        "price_quarterly",
        "price_annual",
        "max_students",
        "max_teachers",
        "max_exams",
        "storage_limit_mb",
        "is_active",
    ]:
        setattr(plan, field, getattr(payload, field))
    plan.code = plan.code.strip().upper()
    await db.commit()
    return {"id": plan.id, "name": plan.name, "code": plan.code}


@router.post("/institutes/{institute_id}/subscription")
async def assign_institute_subscription(
    institute_id: int,
    payload: AssignSubscriptionRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    plan = await db.get(SubscriptionPlan, payload.plan_id)
    if not inst or not plan:
        raise HTTPException(status_code=404, detail="Institute or Plan not found.")

    now_utc = datetime.now(timezone.utc)
    sub = (
        await db.execute(
            select(InstituteSubscription)
            .where(InstituteSubscription.institute_id == institute_id)
            .order_by(InstituteSubscription.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    expires = now_utc + timedelta(days=_cycle_days(payload.billing_cycle))
    if sub:
        sub.plan_id = plan.id
        sub.billing_cycle = payload.billing_cycle
        sub.status = payload.status
        sub.started_at = now_utc
        sub.expires_at = expires
    else:
        sub = InstituteSubscription(
            institute_id=inst.id,
            plan_id=plan.id,
            billing_cycle=payload.billing_cycle,
            status=payload.status,
            started_at=now_utc,
            expires_at=expires,
        )
        db.add(sub)
        await db.flush()

    inst.max_students = plan.max_students
    inst.max_teachers = plan.max_teachers
    inst.max_exams = plan.max_exams

    amount = payload.amount_paid_inr if payload.amount_paid_inr > 0 else _plan_price(plan, payload.billing_cycle)
    tx = PaymentTransaction(
        institute_id=inst.id,
        subscription_id=sub.id,
        plan_id=plan.id,
        amount_inr=amount,
        gateway="MANUAL",
        status="PAID" if amount == 0 or payload.amount_paid_inr > 0 else "ISSUED",
        notes=payload.notes or f"Assigned {plan.name} ({payload.billing_cycle})",
    )
    db.add(tx)
    await db.flush()

    inv_no = f"INV-{inst.id}-{int(now_utc.timestamp())}"
    db.add(
        Invoice(
            invoice_number=inv_no,
            institute_id=inst.id,
            transaction_id=tx.id,
            amount_inr=amount,
            status="PAID" if tx.status == "PAID" else "ISSUED",
            due_at=now_utc + timedelta(days=7),
            details_json=json.dumps({"plan": plan.name, "cycle": payload.billing_cycle}),
        )
    )
    await record_audit_log(
        db,
        action="SUBSCRIPTION_ASSIGNED",
        resource_type="institute_subscription",
        resource_id=sub.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        ip_address=get_client_ip(request),
    )
    await db.commit()
    return {
        "subscription_id": sub.id,
        "plan_name": plan.name,
        "status": sub.status,
        "expires_at": sub.expires_at.isoformat() if sub.expires_at else None,
        "invoice_number": inv_no,
    }


@router.get("/billing/summary")
async def get_billing_summary(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    txns = (
        await db.execute(
            select(PaymentTransaction, Institute.name)
            .join(Institute, Institute.id == PaymentTransaction.institute_id)
            .order_by(PaymentTransaction.created_at.desc())
            .limit(100)
        )
    ).all()
    invoices = (
        await db.execute(
            select(Invoice, Institute.name)
            .join(Institute, Institute.id == Invoice.institute_id)
            .order_by(Invoice.issued_at.desc())
            .limit(100)
        )
    ).all()
    razorpay_configured = bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)
    return {
        "razorpay_configured": razorpay_configured,
        "razorpay_status": "READY" if razorpay_configured else "CONFIGURATION_REQUIRED",
        "transactions": [
            {
                "id": t.id,
                "institute_id": t.institute_id,
                "institute_name": inst_name,
                "amount_inr": t.amount_inr,
                "currency": t.currency,
                "gateway": t.gateway,
                "gateway_order_id": t.gateway_order_id,
                "status": t.status,
                "notes": t.notes,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t, inst_name in txns
        ],
        "invoices": [
            {
                "id": inv.id,
                "invoice_number": inv.invoice_number,
                "institute_name": inst_name,
                "amount_inr": inv.amount_inr,
                "status": inv.status,
                "issued_at": inv.issued_at.isoformat() if inv.issued_at else None,
            }
            for inv, inst_name in invoices
        ],
    }


@router.post("/billing/razorpay/order")
async def create_razorpay_order(
    payload: RazorpayOrderRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Razorpay configuration required: set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in backend environment.",
        )
    import httpx

    inst = await db.get(Institute, payload.institute_id)
    plan = await db.get(SubscriptionPlan, payload.plan_id)
    if not inst or not plan:
        raise HTTPException(status_code=404, detail="Institute or Plan not found.")

    amount_inr = _plan_price(plan, payload.billing_cycle)
    amount_paise = int(round(amount_inr * 100))
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            "https://api.razorpay.com/v1/orders",
            auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
            json={"amount": amount_paise, "currency": "INR", "receipt": f"inst_{inst.id}_plan_{plan.id}"},
        )
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Razorpay order creation failed: {resp.text}")
    order_data = resp.json()
    tx = PaymentTransaction(
        institute_id=inst.id,
        plan_id=plan.id,
        amount_inr=amount_inr,
        gateway="RAZORPAY",
        gateway_order_id=order_data.get("id"),
        status="CREATED",
    )
    db.add(tx)
    await db.commit()
    await db.refresh(tx)
    return {"transaction_id": tx.id, "order": order_data, "key_id": settings.RAZORPAY_KEY_ID}


@router.post("/billing/razorpay/verify")
async def verify_razorpay_payment(
    payload: RazorpayVerifyRequest,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    if not settings.RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=501, detail="RAZORPAY_KEY_SECRET is not configured.")
    tx = await db.get(PaymentTransaction, payload.transaction_id)
    if not tx or tx.gateway_order_id != payload.razorpay_order_id:
        raise HTTPException(status_code=404, detail="Transaction order not found.")
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode("utf-8"),
        f"{payload.razorpay_order_id}|{payload.razorpay_payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, payload.razorpay_signature):
        tx.status = "FAILED"
        await db.commit()
        raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature.")
    tx.gateway_payment_id = payload.razorpay_payment_id
    tx.gateway_signature = payload.razorpay_signature
    tx.status = "PAID"
    await db.commit()
    return {"status": "verified", "transaction_id": tx.id}


@router.get("/announcements")
async def list_announcements(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    rows = (await db.execute(select(Announcement).order_by(Announcement.created_at.desc()))).scalars().all()
    return [
        {
            "id": a.id,
            "institute_id": a.institute_id,
            "title": a.title,
            "message": a.message,
            "target_role": a.target_role,
            "is_active": bool(a.is_active),
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in rows
    ]


@router.post("/announcements", status_code=status.HTTP_201_CREATED)
async def create_announcement(
    payload: AnnouncementCreate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    ann = Announcement(
        institute_id=payload.institute_id,
        created_by_user_id=admin.get("user_id"),
        title=payload.title.strip(),
        message=payload.message.strip(),
        target_role=payload.target_role.strip().upper(),
        is_active=payload.is_active,
    )
    db.add(ann)
    await db.commit()
    await db.refresh(ann)
    return {"id": ann.id, "title": ann.title, "target_role": ann.target_role}


@router.get("/support-tickets")
async def list_support_tickets(
    status_filter: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    stmt = (
        select(SupportTicket, Institute.name)
        .outerjoin(Institute, Institute.id == SupportTicket.institute_id)
        .order_by(SupportTicket.created_at.desc())
    )
    if status_filter:
        stmt = stmt.where(SupportTicket.status == status_filter.strip().upper())
    rows = (await db.execute(stmt)).all()
    return [
        {
            "id": t.id,
            "institute_id": t.institute_id,
            "institute_name": inst_name or "Platform",
            "category": t.category,
            "priority": t.priority,
            "subject": t.subject,
            "description": t.description,
            "status": t.status,
            "resolution_notes": t.resolution_notes,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
        for t, inst_name in rows
    ]


@router.patch("/support-tickets/{ticket_id}")
async def update_support_ticket(
    ticket_id: int,
    payload: SupportTicketUpdate,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    ticket = await db.get(SupportTicket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Support ticket not found.")
    ticket.status = payload.status
    ticket.resolution_notes = payload.resolution_notes
    if payload.status in {"RESOLVED", "CLOSED"}:
        ticket.resolved_by_user_id = admin.get("user_id")
        ticket.resolved_at = datetime.now(timezone.utc)
    if ticket.created_by_user_id:
        await create_notification(
            db,
            institute_id=ticket.institute_id,
            user_id=ticket.created_by_user_id,
            title=f"Support Ticket #{ticket.id} {ticket.status}",
            message=payload.resolution_notes or f"Ticket '{ticket.subject}' updated to {ticket.status}.",
            category="SUPPORT",
        )
    await db.commit()
    return {"id": ticket.id, "status": ticket.status}


@router.get("/platform-settings")
async def get_platform_settings(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    pset = (await db.execute(select(PlatformSettings).where(PlatformSettings.id == 1))).scalar_one_or_none()
    if not pset:
        pset = PlatformSettings(id=1)
        db.add(pset)
        await db.commit()
        await db.refresh(pset)
    flags = {}
    if pset.feature_flags_json:
        try:
            flags = json.loads(pset.feature_flags_json)
        except Exception:
            flags = {}
    return {
        "platform_name": pset.platform_name,
        "maintenance_mode": bool(pset.maintenance_mode),
        "maintenance_message": pset.maintenance_message,
        "support_email": pset.support_email,
        "feature_flags": flags,
    }


@router.patch("/platform-settings")
async def update_platform_settings(
    payload: PlatformSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    pset = (await db.execute(select(PlatformSettings).where(PlatformSettings.id == 1))).scalar_one_or_none()
    if not pset:
        pset = PlatformSettings(id=1)
        db.add(pset)
    if payload.platform_name is not None:
        pset.platform_name = payload.platform_name.strip()
    if payload.maintenance_mode is not None:
        pset.maintenance_mode = payload.maintenance_mode
    if payload.maintenance_message is not None:
        pset.maintenance_message = payload.maintenance_message.strip()
    if payload.support_email is not None:
        pset.support_email = payload.support_email.strip()
    if payload.feature_flags is not None:
        pset.feature_flags_json = json.dumps(payload.feature_flags)

    await record_audit_log(
        db,
        action="PLATFORM_SETTINGS_UPDATED",
        resource_type="platform_settings",
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        ip_address=get_client_ip(request),
    )
    await db.commit()
    return {"status": "updated", "maintenance_mode": bool(pset.maintenance_mode)}


@router.get("/security-health")
async def get_platform_security_health(
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    await db.execute(select(1))
    now_utc = datetime.now(timezone.utc)
    day_ago = now_utc - timedelta(hours=24)

    failed_logins_24h = (
        await db.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "LOGIN_FAILED", AuditLog.created_at >= day_ago
            )
        )
    ).scalar_one()
    locked_users = (
        await db.execute(
            select(func.count(User.id)).where(User.locked_until.is_not(None), User.locked_until > now_utc)
        )
    ).scalar_one()
    active_sessions = (
        await db.execute(select(func.count(ExamSession.id)).where(ExamSession.end_time.is_(None)))
    ).scalar_one()
    recent_audits = (
        await db.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(50))
    ).scalars().all()

    return {
        "database_status": "HEALTHY",
        "environment": settings.ENVIRONMENT,
        "failed_logins_24h": int(failed_logins_24h or 0),
        "locked_accounts": int(locked_users or 0),
        "active_live_sessions": int(active_sessions or 0),
        "smtp_configured": bool(settings.SMTP_USER and settings.SMTP_PASSWORD),
        "gemini_configured": bool(settings.GEMINI_API_KEY),
        "razorpay_configured": bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET),
        "recent_audit_logs": [
            {
                "id": log.id,
                "action": log.action,
                "actor_identifier": log.actor_identifier,
                "actor_role": log.actor_role,
                "institute_id": log.institute_id,
                "resource_type": log.resource_type,
                "ip_address": log.ip_address,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in recent_audits
        ],
    }


@router.get("/users")
async def list_platform_users(
    role: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> list[dict[str, Any]]:
    stmt = (
        select(User, InstituteMembership.role, Institute.name)
        .join(InstituteMembership, InstituteMembership.user_id == User.id)
        .join(Institute, Institute.id == InstituteMembership.institute_id)
        .order_by(User.id.desc())
        .limit(200)
    )
    if role:
        stmt = stmt.where(InstituteMembership.role == role.strip().upper())
    rows = (await db.execute(stmt)).all()
    return [
        {
            "id": u.id,
            "full_name": u.full_name,
            "email": u.email,
            "phone": u.phone,
            "role": m_role,
            "institute_name": inst_name,
            "is_active": bool(u.is_active),
            "mfa_enabled": bool(u.mfa_enabled),
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        }
        for u, m_role, inst_name in rows
    ]


class CreditManagePayload(BaseModel):
    operation: str = Field(
        ...,
        pattern=r"^(ADD_CREDITS|SET_LIMIT|UPDATE_EXPIRY|RESET_USAGE)$",
    )
    amount: int | None = Field(default=None, ge=1, le=1000000)
    test_limit: int | None = Field(
        default=None,
        ge=0,
        le=10000000,
        validation_alias=AliasChoices("test_limit", "testLimit"),
    )
    plan_expiry: datetime | str | None = Field(
        default=None,
        validation_alias=AliasChoices("plan_expiry", "planExpiry"),
    )
    clear_expiry: bool = Field(default=False, validation_alias=AliasChoices("clear_expiry", "clearExpiry"))
    confirm: bool = False
    notes: str | None = Field(default=None, max_length=500)


@router.get("/coaching-usage")
async def get_all_coaching_usage(
    search: str | None = Query(default=None),
    status_filter: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    stmt = (
        select(Institute)
        .where(
            Institute.deleted_at.is_(None),
            func.upper(Institute.code) != "SUPER-ADMIN",
        )
        .order_by(Institute.id.desc())
    )
    if search and search.strip():
        q = f"%{search.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(Institute.name).like(q),
                func.lower(Institute.code).like(q),
                func.lower(Institute.username).like(q),
            )
        )
    rows = (await db.execute(stmt)).scalars().all()
    now_utc = datetime.now(timezone.utc)
    serialized = [serialize_institute_credit_usage(inst, now=now_utc) for inst in rows]
    if status_filter and status_filter.strip():
        sf = status_filter.strip().lower()
        serialized = [item for item in serialized if item["status"].lower() == sf]

    return {
        "summary": {
            "total_institutes": len(serialized),
            "active_count": sum(1 for x in serialized if x["status"] == "Active"),
            "limit_reached_count": sum(1 for x in serialized if x["status"] == "Limit Reached"),
            "expired_count": sum(1 for x in serialized if x["status"] == "Expired"),
            "total_credits_allocated": sum(x["test_limit"] for x in serialized),
            "total_tests_used": sum(x["tests_used"] for x in serialized),
            "total_remaining_credits": sum(x["remaining_credits"] for x in serialized),
        },
        "institutes": serialized,
    }


async def _handle_manage_coaching_credits(
    institute_id: int,
    payload: CreditManagePayload,
    request: Request,
    db: AsyncSession,
    admin: dict[str, Any],
) -> dict[str, Any]:
    inst = await db.get(Institute, institute_id)
    if not inst or inst.deleted_at is not None or (inst.code and inst.code.upper() == "SUPER-ADMIN"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Coaching institute not found.")

    diff = await apply_credit_management(
        db,
        inst,
        payload.operation,
        amount=payload.amount,
        test_limit=payload.test_limit,
        plan_expiry=payload.plan_expiry,
        clear_expiry=payload.clear_expiry,
        confirm=payload.confirm,
    )
    await record_audit_log(
        db,
        action=f"SUPER_ADMIN_CREDIT_{payload.operation}",
        resource_type="institute",
        resource_id=inst.id,
        actor_user_id=admin.get("user_id"),
        actor_identifier=str(admin.get("sub") or "superadmin"),
        actor_role="SUPER_ADMIN",
        institute_id=inst.id,
        details={"before": diff["before"], "after": diff["after"], "notes": payload.notes},
        ip_address=get_client_ip(request),
    )
    await create_notification(
        db,
        institute_id=inst.id,
        target_role="INSTITUTE_ADMIN",
        title="Test Credits Updated",
        message=(
            f"Platform Super Admin updated your test credits ({payload.operation.replace('_', ' ')}): "
            f"{diff['after']['tests_used']}/{diff['after']['test_limit']} used."
        ),
        category="CREDITS",
    )
    await db.commit()
    await db.refresh(inst)
    return {
        "status": "updated",
        "operation": payload.operation,
        "institute": serialize_institute_credit_usage(inst),
    }


@router.patch("/institutes/{institute_id}/credits")
async def patch_manage_coaching_credits(
    institute_id: int,
    payload: CreditManagePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    return await _handle_manage_coaching_credits(institute_id, payload, request, db, admin)


@router.put("/institutes/{institute_id}/credits")
async def put_manage_coaching_credits(
    institute_id: int,
    payload: CreditManagePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: dict[str, Any] = Depends(require_super_admin),
) -> dict[str, Any]:
    return await _handle_manage_coaching_credits(institute_id, payload, request, db, admin)
