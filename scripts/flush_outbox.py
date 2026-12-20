"""CLI script to flush PENDING notification_outbox rows via Resend API.

Usage:
    python scripts/flush_outbox.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import SessionLocal
from app.notifications.outbox import flush_outbox


def main() -> int:
    with SessionLocal() as db:
        stats = flush_outbox(db)
    print(f"Outbox flushed: processed={stats['processed']} sent={stats['sent']} failed={stats['failed']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
