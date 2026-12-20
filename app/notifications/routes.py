"""Admin notification outbox routes (RBAC + CSRF)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth.deps import require_role, verify_csrf
from app.db import get_db
from app.models import User, UserRole
from app.notifications.outbox import retry_failed_notifications

router = APIRouter(prefix="/admin/notifications", tags=["notifications"])


@router.post("/retry", dependencies=[Depends(verify_csrf)])
def retry_notifications_endpoint(
    _admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    """Re-enqueue FAILED notification_outbox rows as PENDING and flush via Resend."""
    return retry_failed_notifications(db)
