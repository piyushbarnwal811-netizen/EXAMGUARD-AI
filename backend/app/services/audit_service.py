from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog

logger = logging.getLogger(__name__)


async def record_audit_log(
    db: AsyncSession,
    *,
    action: str,
    resource_type: str,
    actor_identifier: str,
    actor_role: str,
    resource_id: str | int | None = None,
    institute_id: int | None = None,
    actor_user_id: int | None = None,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
    commit: bool = False,
) -> None:
    """Appends an immutable security/admin audit record without breaking callers on non-fatal errors."""
    try:
        entry = AuditLog(
            institute_id=institute_id,
            actor_user_id=actor_user_id,
            actor_identifier=str(actor_identifier)[:255],
            actor_role=str(actor_role)[:40],
            action=str(action)[:80],
            resource_type=str(resource_type)[:60],
            resource_id=str(resource_id)[:80] if resource_id is not None else None,
            details_json=json.dumps(details, separators=(",", ":")) if details else None,
            ip_address=str(ip_address)[:80] if ip_address else None,
        )
        db.add(entry)
        if commit:
            await db.commit()
    except Exception:
        logger.warning("Failed to persist audit log for action=%s", action, exc_info=True)
