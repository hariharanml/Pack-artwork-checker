"""Authentication routes (HTML + JSON) and minimal protected dashboard stub."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import append_audit_event
from app.auth.deps import (
    get_current_session,
    get_current_user,
    get_optional_session,
    require_role,
    verify_csrf,
)
from app.auth.security import (
    generate_csrf_token,
    generate_opaque_token,
    hash_token,
    verify_password,
)
from app.config import get_settings
from app.db import get_db
from app.models import SessionRecord, User, UserRole

router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

# Deterministic namespace UUID used as entity_id for LOGIN_FAILED when user email is unknown.
_UNKNOWN_USER_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")


def _prefers_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    content_type = request.headers.get("content-type", "")
    return "application/json" not in content_type.lower() and "text/html" in accept.lower()


@router.get("/login", response_class=HTMLResponse, tags=["auth"])
def login_page(request: Request, error: str | None = None) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": error},
    )


@router.post("/auth/login", tags=["auth"])
async def login(request: Request, db: Session = Depends(get_db)) -> Response:
    settings = get_settings()
    content_type = request.headers.get("content-type", "").lower()

    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body")
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        is_form = False
    else:
        form = await request.form()
        email = str(form.get("email", "")).strip().lower()
        password = str(form.get("password", ""))
        is_form = True

    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(user.password_hash, password):
        append_audit_event(
            db,
            event_type="LOGIN_FAILED",
            entity_type="user",
            entity_id=user.id if user is not None else _UNKNOWN_USER_ENTITY_ID,
            actor_id=user.id if user is not None else None,
            payload={"email": email},
        )
        db.commit()
        if is_form and _prefers_html(request):
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": "Invalid email or password."},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password")

    raw_token = generate_opaque_token()
    csrf_token = generate_csrf_token()
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=settings.session_ttl_hours)

    session_row = SessionRecord(
        token_hash=hash_token(raw_token),
        user_id=user.id,
        csrf_token=csrf_token,
        expires_at=expires_at,
        created_at=now,
    )
    db.add(session_row)
    db.flush()

    append_audit_event(
        db,
        event_type="LOGIN_SUCCEEDED",
        entity_type="session",
        entity_id=session_row.id,
        actor_id=user.id,
        payload={"email": user.email, "role": user.role.value if isinstance(user.role, UserRole) else str(user.role)},
    )
    db.commit()

    role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    if is_form and _prefers_html(request):
        resp: Response = RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    else:
        resp = JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "user": {
                    "id": str(user.id),
                    "email": user.email,
                    "full_name": user.full_name,
                    "role": role_value,
                },
                "csrf_token": csrf_token,
                "expires_at": expires_at.isoformat(),
            },
        )

    resp.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
    )
    return resp


@router.post("/auth/logout", dependencies=[Depends(verify_csrf)], tags=["auth"])
def logout(
    request: Request,
    session_row: SessionRecord = Depends(get_current_session),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    settings = get_settings()
    session_row.revoked_at = datetime.now(timezone.utc)
    append_audit_event(
        db,
        event_type="LOGOUT",
        entity_type="session",
        entity_id=session_row.id,
        actor_id=user.id,
        payload={"email": user.email},
    )
    db.commit()

    if _prefers_html(request):
        resp: Response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    else:
        resp = JSONResponse(status_code=status.HTTP_200_OK, content={"status": "logged_out"})

    resp.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
    )
    return resp


@router.get("/auth/me", tags=["auth"])
def me(
    session_row: SessionRecord = Depends(get_current_session),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": role_value,
        "csrf_token": session_row.csrf_token,
    }


@router.get("/admin/users", tags=["admin"])
def list_users_admin(
    _admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    users = db.execute(select(User).order_by(User.email)).scalars().all()
    return {
        "users": [
            {
                "id": str(u.id),
                "email": u.email,
                "full_name": u.full_name,
                "role": u.role.value if isinstance(u.role, UserRole) else str(u.role),
                "is_active": u.is_active,
            }
            for u in users
        ]
    }


@router.get("/dashboard", response_class=HTMLResponse, tags=["ui"])
def dashboard(
    request: Request,
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> Response:
    if session_row is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    user = db.get(User, session_row.user_id)
    if user is None or not user.is_active:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    role_value = user.role.value if isinstance(user.role, UserRole) else str(user.role)
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "user": user,
            "role": role_value,
            "csrf_token": session_row.csrf_token,
        },
    )
