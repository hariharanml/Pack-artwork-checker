"""FastAPI dependencies for session lookup, RBAC, and CSRF enforcement."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import constant_time_equals, hash_token
from app.config import get_settings
from app.db import get_db
from app.models import SessionRecord, User, UserRole


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_optional_session(request: Request, db: Session = Depends(get_db)) -> SessionRecord | None:
    """Return the active SessionRecord for the request cookie, or None."""
    settings = get_settings()
    raw_token = request.cookies.get(settings.session_cookie_name)
    if not raw_token:
        return None

    token_hash = hash_token(raw_token)
    session_row = db.execute(
        select(SessionRecord).where(
            SessionRecord.token_hash == token_hash,
            SessionRecord.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if session_row is None:
        return None

    if _as_utc(session_row.expires_at) <= datetime.now(timezone.utc):
        return None
    return session_row


def get_current_session(
    session_row: SessionRecord | None = Depends(get_optional_session),
) -> SessionRecord:
    """Require a valid, non-expired, non-revoked server-side session."""
    if session_row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return session_row


def get_current_user(
    session_row: SessionRecord = Depends(get_current_session),
    db: Session = Depends(get_db),
) -> User:
    """Load the active User bound to the current session."""
    user = db.get(User, session_row.user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


def require_role(*roles: UserRole) -> Callable[[User], User]:
    """Return a dependency that enforces user.role is in the allowed roles."""
    allowed = {r.value if isinstance(r, UserRole) else str(r) for r in roles}

    def _checker(user: User = Depends(get_current_user)) -> User:
        role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
        if role_value not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient role permissions",
            )
        return user

    return _checker


async def verify_csrf(
    request: Request,
    session_row: SessionRecord = Depends(get_current_session),
) -> None:
    """Verify CSRF token on state-changing requests (header or form field)."""
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return

    provided = request.headers.get("X-CSRF-Token") or request.headers.get("x-csrf-token")
    if not provided:
        content_type = request.headers.get("content-type", "").lower()
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            token_val = form.get("csrf_token")
            if isinstance(token_val, str):
                provided = token_val

    if not provided or not constant_time_equals(session_row.csrf_token, provided):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token",
        )
