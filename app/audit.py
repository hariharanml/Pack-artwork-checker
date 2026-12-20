"""Append-only SHA-256 hash-chained audit event helper.

Built as a minimal core helper in Module 2 so LOGIN_FAILED, LOGIN_SUCCEEDED,
and LOGOUT are genuinely hash-chained from day one. Module 7 extends this
module with full chain verification endpoints and workflow event helpers.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import asc, desc, select, text
from sqlalchemy.orm import Session

from app.models import AuditEvent

GENESIS_HASH = "0" * 64
# Fixed 64-bit advisory lock key used on PostgreSQL to serialize seq assignment.
_AUDIT_CHAIN_LOCK_KEY = 420817263549


def compute_event_hash(
    *,
    prev_hash: str,
    seq: int,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    payload: dict[str, Any],
    created_at: datetime,
) -> str:
    """Compute canonical SHA-256 hash for an audit event row."""
    ts = created_at.astimezone(timezone.utc) if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    material = (
        f"{prev_hash}|{seq}|{event_type}|{entity_type}|{entity_id}|"
        f"{actor_id or ''}|{canonical_payload}|{ts.isoformat()}"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_audit_event(
    db: Session,
    *,
    event_type: str,
    entity_type: str,
    entity_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    payload: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append a new hash-chained row to audit_events within the caller's transaction."""
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _AUDIT_CHAIN_LOCK_KEY})

    last = db.execute(
        select(AuditEvent.seq, AuditEvent.this_hash).order_by(desc(AuditEvent.seq)).limit(1)
    ).first()
    if last is None:
        next_seq = 1
        prev_hash = GENESIS_HASH
    else:
        next_seq = int(last[0]) + 1
        prev_hash = str(last[1])

    created_at = datetime.now(timezone.utc)
    body = payload or {}
    this_hash = compute_event_hash(
        prev_hash=prev_hash,
        seq=next_seq,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        payload=body,
        created_at=created_at,
    )

    event_row = AuditEvent(
        seq=next_seq,
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_id=actor_id,
        payload=body,
        prev_hash=prev_hash,
        this_hash=this_hash,
        created_at=created_at,
    )
    db.add(event_row)
    db.flush()
    return event_row


def verify_audit_chain(db: Session) -> dict[str, object]:
    """Verify full SHA-256 hash chain integrity from genesis (seq=1).

    Detects:
    - modified hash or payload fields (recomputed this_hash mismatch)
    - broken prev_hash links
    - deleted events (seq gap)
    - reordered events (seq mismatch / prev_hash mismatch)
    """
    rows = db.execute(select(AuditEvent).order_by(asc(AuditEvent.seq))).scalars().all()
    expected_prev = GENESIS_HASH
    expected_seq = 1

    for row in rows:
        if row.seq != expected_seq:
            return {
                "valid": False,
                "checked_count": expected_seq - 1,
                "broken_at_seq": row.seq,
                "reason": f"Sequence gap/reorder: expected seq={expected_seq}, got seq={row.seq}",
            }
        if row.prev_hash != expected_prev:
            return {
                "valid": False,
                "checked_count": expected_seq - 1,
                "broken_at_seq": row.seq,
                "reason": f"prev_hash mismatch at seq={row.seq}",
            }
        recomputed = compute_event_hash(
            prev_hash=row.prev_hash,
            seq=row.seq,
            event_type=row.event_type,
            entity_type=row.entity_type,
            entity_id=row.entity_id,
            actor_id=row.actor_id,
            payload=row.payload or {},
            created_at=row.created_at,
        )
        if row.this_hash != recomputed:
            return {
                "valid": False,
                "checked_count": expected_seq - 1,
                "broken_at_seq": row.seq,
                "reason": f"this_hash mismatch at seq={row.seq}",
            }
        expected_prev = row.this_hash
        expected_seq += 1

    return {
        "valid": True,
        "checked_count": len(rows),
        "broken_at_seq": None,
    }
