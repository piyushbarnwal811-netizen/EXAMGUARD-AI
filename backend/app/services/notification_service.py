from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Notification


async def create_notification(
    db: AsyncSession,
    *,
    title: str,
    message: str,
    institute_id: int | None = None,
    user_id: int | None = None,
    student_id: int | None = None,
    target_role: str | None = None,
    category: str = "GENERAL",
    link_url: str | None = None,
    commit: bool = False,
) -> Notification:
    """Persists an in-app notification row targeted by user, student, or institute role."""
    notif = Notification(
        institute_id=institute_id,
        user_id=user_id,
        student_id=student_id,
        target_role=target_role,
        title=title.strip()[:200],
        message=message.strip(),
        category=category.strip().upper()[:40],
        link_url=link_url,
    )
    db.add(notif)
    if commit:
        await db.commit()
    return notif
