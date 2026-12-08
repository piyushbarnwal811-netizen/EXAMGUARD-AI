from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.geofence import get_client_ip
from app.core.security import (
    TEACHER_ROLES,
    check_rate_limit,
    get_current_subject,
    get_subject_institute_id,
    is_super_admin_subject,
)
from app.db.models import Institute, PlatformRating, User, utc_now
from app.db.session import get_db
from app.services.audit_service import record_audit_log

router = APIRouter(prefix="/ratings", tags=["ratings"])


class SubmitRatingPayload(BaseModel):
    rating: int = Field(..., ge=1, le=5)
    review_text: str | None = Field(default=None, max_length=800)


def _rater_key_for_subject(subject: dict[str, Any]) -> str:
    raw_user_id = subject.get("user_id")
    if raw_user_id is not None:
        return f"user:{int(raw_user_id)}"
    inst_id = get_subject_institute_id(subject)
    sub = str(subject.get("sub") or "unknown").strip().lower()[:60]
    if inst_id is not None:
        return f"inst:{inst_id}:{sub}"
    return f"sub:{sub}"


def _serialize_rating(row: PlatformRating) -> dict[str, Any]:
    role_label = "Teacher" if row.rater_role == "TEACHER" else "Institute Owner"
    return {
        "id": row.id,
        "rater_name": row.rater_name,
        "rater_role": row.rater_role,
        "role_label": role_label,
        "institute_name": row.institute_name,
        "rating": row.rating,
        "review_text": row.review_text or "",
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def _build_public_summary(db: AsyncSession, limit: int = 30) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(PlatformRating).order_by(
                func.coalesce(PlatformRating.updated_at, PlatformRating.created_at).desc(),
                PlatformRating.id.desc(),
            )
        )
    ).scalars().all()

    total = len(rows)
    distribution = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}
    total_stars = 0
    for r in rows:
        stars = max(1, min(5, int(r.rating or 0)))
        total_stars += stars
        distribution[str(stars)] += 1

    avg = round(total_stars / total, 1) if total > 0 else 0.0
    return {
        "average_rating": avg,
        "total_reviews": total,
        "distribution": distribution,
        "reviews": [_serialize_rating(r) for r in rows[:limit]],
    }


@router.get("/public")
async def get_public_ratings(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Publicly visible platform ratings and verified Teacher / Institute Owner reviews."""
    return await _build_public_summary(db)


@router.get("/me")
async def get_my_rating_status(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(get_current_subject),
) -> dict[str, Any]:
    role = str(subject.get("role") or "").lower()
    is_super = is_super_admin_subject(subject)
    can_rate = role in TEACHER_ROLES

    if not can_rate:
        return {
            "can_rate": False,
            "should_prompt": False,
            "has_rated": False,
            "my_rating": None,
        }

    rater_key = _rater_key_for_subject(subject)
    existing = (
        await db.execute(
            select(PlatformRating).where(PlatformRating.rater_key == rater_key)
        )
    ).scalar_one_or_none()

    return {
        "can_rate": True,
        "should_prompt": (not is_super) and (existing is None),
        "has_rated": existing is not None,
        "my_rating": _serialize_rating(existing) if existing else None,
    }


@router.post("")
async def submit_platform_rating(
    payload: SubmitRatingPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(get_current_subject),
) -> dict[str, Any]:
    role = str(subject.get("role") or "").lower()
    if role not in TEACHER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Institute Owners, Admins, and Teachers can submit platform ratings.",
        )

    rater_key = _rater_key_for_subject(subject)
    check_rate_limit(f"rating:{get_client_ip(request)}:{rater_key}", 20)
    raw_user_id = subject.get("user_id")
    user_id = int(raw_user_id) if raw_user_id is not None else None
    inst_id = get_subject_institute_id(subject)

    inst_row = await db.get(Institute, inst_id) if inst_id is not None else None
    user_row = await db.get(User, user_id) if user_id is not None else None

    inst_name = (
        inst_row.name
        if inst_row
        else (str(subject.get("institute_name") or "").strip() or None)
    )
    if role == "teacher":
        rater_role = "TEACHER"
        rater_name = (
            user_row.full_name
            if user_row and user_row.full_name
            else str(subject.get("sub") or "Teacher")
        )
    else:
        rater_role = "INSTITUTE_OWNER"
        rater_name = (
            (user_row.full_name if user_row and user_row.full_name else None)
            or (inst_row.contact_person if inst_row and inst_row.contact_person else None)
            or inst_name
            or str(subject.get("sub") or "Institute Admin")
        )

    clean_text = (payload.review_text or "").strip() or None

    existing = (
        await db.execute(
            select(PlatformRating).where(PlatformRating.rater_key == rater_key)
        )
    ).scalar_one_or_none()

    if existing:
        existing.rating = int(payload.rating)
        existing.review_text = clean_text
        existing.rater_role = rater_role
        existing.rater_name = rater_name[:140]
        existing.institute_name = inst_name[:180] if inst_name else None
        existing.updated_at = utc_now()
        target = existing
    else:
        target = PlatformRating(
            rater_key=rater_key,
            user_id=user_id,
            institute_id=inst_id,
            rater_role=rater_role,
            rater_name=rater_name[:140],
            institute_name=inst_name[:180] if inst_name else None,
            rating=int(payload.rating),
            review_text=clean_text,
        )
        db.add(target)

    await db.flush()
    await record_audit_log(
        db,
        action="PLATFORM_RATING_SUBMITTED",
        resource_type="platform_rating",
        resource_id=target.id,
        actor_user_id=user_id,
        actor_identifier=str(subject.get("sub") or rater_name),
        actor_role=rater_role,
        institute_id=inst_id,
        details={"rating": payload.rating},
    )
    await db.commit()
    await db.refresh(target)

    summary = await _build_public_summary(db)
    return {
        "status": "saved",
        "my_rating": _serialize_rating(target),
        "summary": summary,
    }
