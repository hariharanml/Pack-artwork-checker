"""Thin httpx client for Resend email API with bounded retries on 5xx/network errors."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"


@dataclass(frozen=True)
class SendResult:
    ok: bool
    provider_message_id: str | None = None
    error: str | None = None
    attempts: int = 0


def send_resend_email(
    *,
    to_email: str,
    subject: str,
    html: str,
    api_key: str | None = None,
    from_email: str | None = None,
    transport: httpx.BaseTransport | None = None,
    max_retries: int = 2,
    timeout: float = 10.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SendResult:
    """Send an email via Resend HTTP API. Never raises; returns structured SendResult."""
    settings = get_settings()
    key = (settings.resend_api_key if api_key is None else api_key).strip()
    sender = (settings.resend_from_email if from_email is None else from_email).strip()

    if not key:
        logger.warning("RESEND_API_KEY not configured; skipping outbound email to %s", to_email)
        return SendResult(ok=False, error="RESEND_API_KEY not configured", attempts=0)

    payload = {
        "from": sender or "onboarding@resend.dev",
        "to": [to_email],
        "subject": subject,
        "html": html,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    last_error = "unknown error"
    max_attempts = max(1, 1 + max_retries)

    with httpx.Client(timeout=timeout, transport=transport) as client:
        for attempt in range(1, max_attempts + 1):
            try:
                resp = client.post(RESEND_API_URL, json=payload, headers=headers)
            except httpx.RequestError as exc:
                last_error = f"Network error: {exc.__class__.__name__}: {exc}"
                logger.warning("Resend attempt %s/%s failed: %s", attempt, max_attempts, last_error)
                if attempt < max_attempts:
                    sleep_fn(0.5 * (2 ** (attempt - 1)))
                    continue
                return SendResult(ok=False, error=last_error, attempts=attempt)

            if 200 <= resp.status_code < 300:
                msg_id: str | None = None
                try:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("id"):
                        msg_id = str(data["id"])
                except Exception:
                    msg_id = None
                return SendResult(ok=True, provider_message_id=msg_id, error=None, attempts=attempt)

            body_snippet = (resp.text or "")[:240].strip()
            last_error = f"HTTP {resp.status_code}: {body_snippet}" if body_snippet else f"HTTP {resp.status_code}"

            # Do NOT retry 4xx client errors.
            if 400 <= resp.status_code < 500:
                logger.error("Resend non-retryable %s for %s", last_error, to_email)
                return SendResult(ok=False, error=last_error, attempts=attempt)

            logger.warning("Resend attempt %s/%s returned %s", attempt, max_attempts, last_error)
            if attempt < max_attempts:
                sleep_fn(0.5 * (2 ** (attempt - 1)))
                continue

    return SendResult(ok=False, error=last_error, attempts=max_attempts)
