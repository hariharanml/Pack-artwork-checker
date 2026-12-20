"""Audit chain verification and read-only event feed endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import asc, desc, select
from sqlalchemy.orm import Session

from app.audit import verify_audit_chain
from app.auth.deps import require_role
from app.db import get_db
from app.models import AuditEvent, User, UserRole

router = APIRouter(prefix="/audit", tags=["audit"])

_AUDIT_ROLES = (UserRole.REGULATORY, UserRole.QUALITY, UserRole.ADMIN)


@router.get("/verify")
def verify_audit(
    _user: User = Depends(require_role(*_AUDIT_ROLES)),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Recompute the entire audit_events SHA-256 chain from genesis seq=1."""
    return verify_audit_chain(db)


@router.get("/events")
def list_audit_events(
    entity_id: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    order: str = Query(default="desc"),
    _user: User = Depends(require_role(*_AUDIT_ROLES)),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Return filtered JSON feed of audit_events (regulatory, quality, admin only)."""
    stmt = select(AuditEvent)
    if entity_id:
        try:
            parsed_id = uuid.UUID(entity_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="entity_id must be a valid UUID",
            ) from exc
        stmt = stmt.where(AuditEvent.entity_id == parsed_id)
    if event_type:
        stmt = stmt.where(AuditEvent.event_type == event_type)

    stmt = stmt.order_by(asc(AuditEvent.seq) if order.lower() == "asc" else desc(AuditEvent.seq)).limit(limit)
    rows = db.execute(stmt).scalars().all()
    return {
        "events": [
            {
                "seq": r.seq,
                "event_type": r.event_type,
                "entity_type": r.entity_type,
                "entity_id": str(r.entity_id),
                "actor_id": str(r.actor_id) if r.actor_id else None,
                "payload": r.payload,
                "prev_hash": r.prev_hash,
                "this_hash": r.this_hash,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }
