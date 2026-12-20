"""Durable notification_outbox writer, renderer, and flush helpers."""

from __future__ import annotations

import html
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
from sqlalchemy import asc, select
from sqlalchemy.orm import Session

from app.models import NotificationOutbox, NotificationStatus
from app.notifications.resend_client import send_resend_email

logger = logging.getLogger(__name__)


def render_notification_html(template_key: str, payload: dict[str, Any]) -> str:
    """Render a simple HTML email body with escaped fields."""
    label = html.escape(str(payload.get("display_label", "Artwork")))
    version = html.escape(str(payload.get("version_number", "?")))
    stage_name = html.escape(str(payload.get("stage_name", "")))
    action = html.escape(str(payload.get("action", template_key)))
    comment_raw = payload.get("comment")
    comment_html = (
        f"<p><strong>Comment:</strong> {html.escape(str(comment_raw))}</p>"
        if comment_raw
        else ""
    )
    next_step = payload.get("next_stage_name")
    next_html = (
        f"<p><strong>Next step:</strong> {html.escape(str(next_step))} approval required.</p>"
        if next_step
        else ""
    )
    return (
        "<div style=\"font-family:system-ui,sans-serif;line-height:1.5;color:#1f2328;\">"
        f"<h2>Pack Artwork Checker — {action}</h2>"
        f"<p><strong>Artwork:</strong> {label} (v{version})</p>"
        f"<p><strong>Stage:</strong> {stage_name}</p>"
        f"{next_html}"
        f"{comment_html}"
        "</div>"
    )


def enqueue_notification(
    db: Session,
    *,
    audit_event_id: int | None,
    recipient_email: str,
    subject: str,
    template_key: str,
    payload: dict[str, Any],
) -> NotificationOutbox:
    """Insert a PENDING row into notification_outbox inside the caller's transaction."""
    row = NotificationOutbox(
        audit_event_id=audit_event_id,
        recipient_email=recipient_email,
        subject=subject,
        template_key=template_key,
        payload=payload,
        status=NotificationStatus.PENDING,
        attempts=0,
    )
    db.add(row)
    db.flush()
    return row


def flush_outbox(
    db: Session,
    *,
    api_key: str | None = None,
    from_email: str | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Send all PENDING outbox rows via Resend. Never re-sends SENT rows."""
    pending_rows = db.execute(
        select(NotificationOutbox)
        .where(NotificationOutbox.status == NotificationStatus.PENDING)
        .order_by(asc(NotificationOutbox.created_at))
    ).scalars().all()

    sent = 0
    failed = 0

    for row in pending_rows:
        body_html = render_notification_html(row.template_key, row.payload or {})
        result = send_resend_email(
            to_email=row.recipient_email,
            subject=row.subject,
            html=body_html,
            api_key=api_key,
            from_email=from_email,
            transport=transport,
            sleep_fn=sleep_fn,
        )
        row.attempts = int(row.attempts or 0) + max(1, result.attempts)
        if result.ok:
            row.status = NotificationStatus.SENT
            row.provider_message_id = result.provider_message_id
            row.last_error = None
            row.sent_at = datetime.now(timezone.utc)
            sent += 1
        else:
            row.status = NotificationStatus.FAILED
            row.last_error = result.error
            failed += 1

    db.commit()
    return {"processed": len(pending_rows), "sent": sent, "failed": failed}


def retry_failed_notifications(
    db: Session,
    *,
    api_key: str | None = None,
    from_email: str | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Reset FAILED outbox rows back to PENDING and flush them."""
    failed_rows = db.execute(
        select(NotificationOutbox).where(NotificationOutbox.status == NotificationStatus.FAILED)
    ).scalars().all()
    for row in failed_rows:
        row.status = NotificationStatus.PENDING
        row.last_error = None
    db.commit()

    stats = flush_outbox(
        db,
        api_key=api_key,
        from_email=from_email,
        transport=transport,
        sleep_fn=sleep_fn,
    )
    stats["requeued"] = len(failed_rows)
    return stats
