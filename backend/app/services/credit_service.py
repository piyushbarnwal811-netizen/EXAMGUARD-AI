from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Institute

CREDIT_BLOCK_MESSAGE = "Test limit reached or plan expired. Please contact your institute."
LOW_CREDIT_WARNING_MESSAGE = (
    "Your test credits are running low. Please contact ExamGuard AI Support for a recharge."
)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def as_aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_plan_expiry_input(raw_value: datetime | str | None) -> datetime | None:
    """Validates and normalizes ISO date/datetime plan expiry strings into aware UTC."""
    if raw_value is None:
        return None
    if isinstance(raw_value, datetime):
        return as_aware_utc(raw_value)
    text = str(raw_value).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid plan_expiry date format. Use YYYY-MM-DD or ISO-8601 datetime.",
            ) from exc
        return dt.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid plan_expiry format. Use YYYY-MM-DD or ISO-8601 datetime.",
        ) from exc
    return as_aware_utc(dt)


def calculate_credit_status(
    test_limit: int,
    tests_used: int,
    plan_expiry: datetime | None,
    now: datetime | None = None,
) -> str:
    now_utc = as_aware_utc(now) or datetime.now(timezone.utc)
    exp = as_aware_utc(plan_expiry)
    if exp is not None and exp <= now_utc:
        return "Expired"
    if int(test_limit or 0) <= 0 or int(tests_used or 0) >= int(test_limit or 0):
        return "Limit Reached"
    return "Active"


def serialize_institute_credit_usage(
    inst: Institute,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = as_aware_utc(now) or datetime.now(timezone.utc)
    limit = max(0, int(inst.test_limit or 0))
    used = max(0, int(inst.tests_used or 0))
    remaining = max(0, limit - used)
    usage_pct = min(100.0, round((used / limit) * 100.0, 1)) if limit > 0 else (100.0 if used > 0 else 0.0)
    remaining_pct = round((remaining / limit) * 100.0, 1) if limit > 0 else 0.0
    exp = as_aware_utc(inst.plan_expiry)
    credit_status = calculate_credit_status(limit, used, exp, now=now_utc)

    if credit_status == "Expired":
        warning_level = "EXPIRED"
        warning_message = "Your plan has expired. Please contact ExamGuard AI Support for a recharge."
    elif remaining <= 0:
        warning_level = "EXHAUSTED"
        warning_message = LOW_CREDIT_WARNING_MESSAGE
    elif limit > 0 and remaining_pct <= 15.0:
        warning_level = "LOW"
        warning_message = LOW_CREDIT_WARNING_MESSAGE
    else:
        warning_level = "NORMAL"
        warning_message = None

    exp_iso = exp.isoformat() if exp else None
    return {
        "coaching_id": inst.id,
        "coachingId": inst.id,
        "coaching_name": inst.name,
        "coachingName": inst.name,
        "code": inst.code,
        "username": inst.username,
        "test_limit": limit,
        "testLimit": limit,
        "tests_used": used,
        "testsUsed": used,
        "remaining_credits": remaining,
        "remainingCredits": remaining,
        "usage_percent": usage_pct,
        "usagePercent": usage_pct,
        "remaining_percent": remaining_pct,
        "remainingPercent": remaining_pct,
        "plan_expiry": exp_iso,
        "planExpiry": exp_iso,
        "status": credit_status,
        "credit_status": credit_status,
        "account_status": inst.status,
        "is_active": bool(inst.is_active),
        "warning_level": warning_level,
        "warningLevel": warning_level,
        "warning_message": warning_message,
        "warningMessage": warning_message,
    }


async def consume_institute_credit_atomic(
    db: AsyncSession,
    institute_id: int | None,
) -> bool:
    """Atomically verifies expiry & limit and increments tests_used by 1 within the active transaction.

    Returns True if a credit was consumed, False if institute_id is unset or Super Admin internal.
    Raises HTTP 403 if the institute's test limit is reached or plan has expired.
    """
    if institute_id is None:
        return False

    inst_id = int(institute_id)
    inst = await db.get(Institute, inst_id)
    if not inst:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Associated coaching institute was not found.",
        )

    if inst.code and inst.code.upper() == "SUPER-ADMIN":
        return False

    if not inst.is_active or inst.status in {"SUSPENDED", "ARCHIVED", "DEACTIVATED"} or inst.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This coaching institute's portal is currently inactive.",
        )

    now_utc = datetime.now(timezone.utc)
    exp = as_aware_utc(inst.plan_expiry)
    if exp is not None and exp <= now_utc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=CREDIT_BLOCK_MESSAGE,
        )

    # Atomic SQL conditional update prevents race conditions across simultaneous starts
    stmt = (
        update(Institute)
        .where(
            Institute.id == inst_id,
            Institute.is_active.is_(True),
            Institute.test_limit > 0,
            Institute.tests_used < Institute.test_limit,
            or_(Institute.plan_expiry.is_(None), Institute.plan_expiry > now_utc),
        )
        .values(tests_used=Institute.tests_used + 1)
        .execution_options(synchronize_session=False)
    )
    res = await db.execute(stmt)
    if res.rowcount != 1:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=CREDIT_BLOCK_MESSAGE,
        )

    db.expire(inst, ["tests_used", "test_limit", "plan_expiry"])
    return True


async def apply_credit_management(
    db: AsyncSession,
    inst: Institute,
    operation: str,
    *,
    amount: int | None = None,
    test_limit: int | None = None,
    plan_expiry: datetime | str | None = None,
    clear_expiry: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    op = operation.strip().upper()
    before_state = {
        "test_limit": int(inst.test_limit or 0),
        "tests_used": int(inst.tests_used or 0),
        "plan_expiry": inst.plan_expiry.isoformat() if inst.plan_expiry else None,
    }

    if op == "ADD_CREDITS":
        if amount is None or int(amount) <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="amount must be a positive integer when adding credits.",
            )
        add_val = int(amount)
        await db.execute(
            update(Institute)
            .where(Institute.id == inst.id)
            .values(test_limit=Institute.test_limit + add_val)
            .execution_options(synchronize_session=False)
        )
    elif op == "SET_LIMIT":
        if test_limit is None or int(test_limit) < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="test_limit cannot be negative.",
            )
        new_limit = int(test_limit)
        await db.execute(
            update(Institute)
            .where(Institute.id == inst.id)
            .values(test_limit=new_limit)
            .execution_options(synchronize_session=False)
        )
    elif op == "UPDATE_EXPIRY":
        parsed_exp = None if clear_expiry else parse_plan_expiry_input(plan_expiry)
        await db.execute(
            update(Institute)
            .where(Institute.id == inst.id)
            .values(plan_expiry=parsed_exp)
            .execution_options(synchronize_session=False)
        )
    elif op == "RESET_USAGE":
        if not confirm:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Usage reset requires explicit confirmation (confirm=true).",
            )
        await db.execute(
            update(Institute)
            .where(Institute.id == inst.id)
            .values(tests_used=0)
            .execution_options(synchronize_session=False)
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid credit operation. Expected ADD_CREDITS, SET_LIMIT, UPDATE_EXPIRY, or RESET_USAGE.",
        )

    await db.refresh(inst)
    after_state = {
        "test_limit": int(inst.test_limit or 0),
        "tests_used": int(inst.tests_used or 0),
        "plan_expiry": inst.plan_expiry.isoformat() if inst.plan_expiry else None,
    }
    return {"before": before_state, "after": after_state}
