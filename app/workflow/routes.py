"""CSRF-protected workflow API endpoints (JSON and form)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth.deps import get_current_user, verify_csrf
from app.db import get_db
from app.models import ArtworkVersion, User
from app.notifications.outbox import flush_outbox
from app.workflow.service import (
    WorkflowError,
    approve_stage,
    reject_stage,
    submit_version,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/versions", tags=["workflow"])


def _safe_flush_outbox(bind: Any) -> None:
    """Post-commit outbox flush. Never raises into the request lifecycle."""
    try:
        with Session(bind=bind) as bg_db:
            flush_outbox(bg_db)
    except Exception:
        logger.exception("Background outbox flush failed (workflow state unaffected)")


def _parse_version_uuid(version_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(version_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid version_id UUID",
        ) from exc


async def _parse_payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
            return body if isinstance(body, dict) else {}
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body") from exc
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        return {k: v for k, v in form.items()}
    return {}


def _serialize_version(v: ArtworkVersion) -> dict[str, object]:
    return {
        "id": str(v.id),
        "artwork_id": str(v.artwork_id),
        "version_number": v.version_number,
        "status": v.status.value,
        "current_stage": v.current_stage,
        "lock_version": v.lock_version,
        "include_in_export": v.include_in_export,
    }


def _handle_workflow_error(exc: WorkflowError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.code, "detail": exc.message},
    )


@router.post("/{version_id}/submit", dependencies=[Depends(verify_csrf)])
async def submit_version_endpoint(
    version_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    vid = _parse_version_uuid(version_id)
    body = await _parse_payload(request)
    try:
        lock_ver = int(body["lock_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Integer lock_version is required",
        ) from exc

    try:
        updated = submit_version(db, version_id=vid, actor=user, expected_lock_version=lock_ver)
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        return _handle_workflow_error(exc)

    return _serialize_version(updated)


@router.post("/{version_id}/approve", dependencies=[Depends(verify_csrf)])
async def approve_stage_endpoint(
    version_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    vid = _parse_version_uuid(version_id)
    body = await _parse_payload(request)
    try:
        lock_ver = int(body["lock_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Integer lock_version is required",
        ) from exc

    raw_stage = body.get("stage")
    expected_stage: int | None = None
    if raw_stage is not None and str(raw_stage).strip() != "":
        try:
            expected_stage = int(raw_stage)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="stage must be an integer between 1 and 5",
            ) from exc

    comment = str(body.get("comment")) if body.get("comment") is not None else None
    try:
        updated = approve_stage(
            db,
            version_id=vid,
            actor=user,
            expected_lock_version=lock_ver,
            comment=comment,
            expected_stage=expected_stage,
        )
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        return _handle_workflow_error(exc)

    background_tasks.add_task(_safe_flush_outbox, db.get_bind())
    return _serialize_version(updated)


@router.post("/{version_id}/reject", dependencies=[Depends(verify_csrf)])
async def reject_stage_endpoint(
    version_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    vid = _parse_version_uuid(version_id)
    body = await _parse_payload(request)
    try:
        lock_ver = int(body["lock_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Integer lock_version is required",
        ) from exc

    comment = str(body.get("comment")) if body.get("comment") is not None else None
    try:
        updated = reject_stage(
            db,
            version_id=vid,
            actor=user,
            expected_lock_version=lock_ver,
            comment=comment,
        )
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        return _handle_workflow_error(exc)

    background_tasks.add_task(_safe_flush_outbox, db.get_bind())
    return _serialize_version(updated)
