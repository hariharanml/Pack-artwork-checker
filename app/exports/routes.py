"""Authenticated CSV export endpoint."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.audit import append_audit_event
from app.auth.deps import get_current_user
from app.db import get_db
from app.exports.csv_export import build_check_results_rows, render_check_results_csv
from app.models import User

router = APIRouter(prefix="/exports", tags=["exports"])

_EXPORT_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


@router.get("/check-results.csv")
def export_check_results_csv(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Stream deterministic check_results.csv for all exportable artwork versions."""
    rows = build_check_results_rows(db, persist_missing=True)
    csv_text = render_check_results_csv(rows)

    append_audit_event(
        db,
        event_type="CSV_EXPORTED",
        entity_type="export",
        entity_id=_EXPORT_ENTITY_ID,
        actor_id=user.id,
        payload={"row_count": len(rows), "artworks_count": len({r[0] for r in rows})},
    )
    db.commit()

    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="check_results.csv"'},
    )
