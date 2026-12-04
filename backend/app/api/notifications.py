from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    get_current_subject,
    get_subject_institute_id,
    is_super_admin_subject,
)
from app.db.models import Announcement, Notification
from app.db.session import get_db

router = APIRouter(prefix="/notifications", tags=["notifications"])

JWT_TO_ANNOUNCEMENT_ROLE = {
    "admin": "SUPER_ADMIN",
    "coaching_admin": "INSTITUTE_ADMIN",
    "institute_admin": "INSTITUTE_ADMIN",
    "teacher": "TEACHER",
    "invigilator": "INVIGILATOR",
    "student": "STUDENT",
    "parent": "PARENT",
}


def _notification_visibility_filter(subject: dict[str, Any]):
    role = str(subject.get("role") or "")
    target_role = JWT_TO_ANNOUNCEMENT_ROLE.get(role, role.upper())
    inst_id = get_subject_institute_id(subject)
    user_id = subject.get("user_id")
    student_id = subject.get("student_id")

    clauses = []
    if user_id is not None:
        clauses.append(Notification.user_id == int(user_id))
    if student_id is not None:
        clauses.append(Notification.student_id == int(student_id))

    if is_super_admin_subject(subject):
        clauses.append(
            and_(
                Notification.user_id.is_(None),
                Notification.student_id.is_(None),
                Notification.target_role.in_(["SUPER_ADMIN", "ALL"]),
            )
        )
    elif inst_id is not None:
        clauses.append(
            and_(
                Notification.institute_id == int(inst_id),
                Notification.user_id.is_(None),
                Notification.student_id.is_(None),
                or_(Notification.target_role == target_role, Notification.target_role == "ALL"),
            )
        )
    if not clauses:
        return Notification.id == -1
    return or_(*clauses)


@router.get("")
async def list_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=40, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(get_current_subject),
) -> dict[str, Any]:
    vis = _notification_visibility_filter(subject)
    stmt = select(Notification).where(vis)
    if unread_only:
        stmt = stmt.where(Notification.is_read.is_(False))
    rows = (
        await db.execute(stmt.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit))
    ).scalars().all()

    unread_count = (
        await db.execute(
            select(func.count(Notification.id)).where(vis, Notification.is_read.is_(False))
        )
    ).scalar_one()

    role = str(subject.get("role") or "")
    ann_role = JWT_TO_ANNOUNCEMENT_ROLE.get(role, "ALL")
    inst_id = get_subject_institute_id(subject)
    ann_stmt = select(Announcement).where(
        Announcement.is_active.is_(True),
        or_(Announcement.target_role == "ALL", Announcement.target_role == ann_role),
    )
    if inst_id is not None:
        ann_stmt = ann_stmt.where(
            or_(Announcement.institute_id.is_(None), Announcement.institute_id == int(inst_id))
        )
    announcements = (
        await db.execute(ann_stmt.order_by(Announcement.created_at.desc()).limit(10))
    ).scalars().all()

    return {
        "unread_count": int(unread_count or 0),
        "notifications": [
            {
                "id": n.id,
                "title": n.title,
                "message": n.message,
                "category": n.category,
                "link_url": n.link_url,
                "is_read": bool(n.is_read),
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in rows
        ],
        "announcements": [
            {
                "id": a.id,
                "title": a.title,
                "message": a.message,
                "target_role": a.target_role,
                "institute_id": a.institute_id,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in announcements
        ],
    }


@router.patch("/{notification_id}/read")
async def mark_notification_read(
    notification_id: int,
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(get_current_subject),
) -> dict[str, Any]:
    vis = _notification_visibility_filter(subject)
    notif = (
        await db.execute(
            select(Notification).where(Notification.id == notification_id, vis)
        )
    ).scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found.")
    notif.is_read = True
    notif.read_at = datetime.now(timezone.utc)
    await db.commit()
    return {"id": notif.id, "is_read": True}


@router.post("/read-all")
async def mark_all_notifications_read(
    db: AsyncSession = Depends(get_db),
    subject: dict[str, Any] = Depends(get_current_subject),
) -> dict[str, Any]:
    vis = _notification_visibility_filter(subject)
    rows = (
        await db.execute(select(Notification).where(vis, Notification.is_read.is_(False)))
    ).scalars().all()
    now_utc = datetime.now(timezone.utc)
    for row in rows:
        row.is_read = True
        row.read_at = now_utc
    await db.commit()
    return {"marked_read": len(rows)}
