"""Product master API routes: list and admin-only CSRF-protected CSV import."""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import append_audit_event
from app.auth.deps import get_current_user, require_role, verify_csrf
from app.db import get_db
from app.models import Product, User, UserRole
from app.products.loader import ProductCSVError, parse_product_master_csv, upsert_products

router = APIRouter(prefix="/products", tags=["products"])

_DEFAULT_MASTER_CSV = Path(__file__).resolve().parent.parent.parent / "data" / "product_master.csv"
_SYSTEM_IMPORT_ENTITY_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _serialize_product(p: Product) -> dict[str, object]:
    mrp = Decimal(p.mrp_inr)
    return {
        "id": str(p.id),
        "product_code": p.product_code,
        "product_name": p.product_name,
        "variant": p.variant,
        "net_quantity": p.net_quantity,
        "net_qty_value": float(p.net_qty_value) if Decimal(p.net_qty_value) % 1 else int(p.net_qty_value),
        "net_qty_unit": p.net_qty_unit,
        "mrp_inr": float(mrp) if mrp % 1 else int(mrp),
        "ingredients_in_order": p.ingredients_in_order,
        "approved_claims": p.approved_claims,
    }


@router.get("")
def list_products(
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    products = db.execute(select(Product).order_by(Product.product_code)).scalars().all()
    return {"products": [_serialize_product(p) for p in products]}


@router.post("/import", dependencies=[Depends(verify_csrf)])
async def import_products(
    request: Request,
    file: UploadFile | None = File(default=None),
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Import/upsert product_master.csv (admin only, CSRF-protected).

    Accepts an uploaded CSV file or falls back to data/product_master.csv when no
    file is provided. Rejects malformed CSVs with HTTP 422 and structured errors.
    """
    if file is not None:
        raw_bytes = await file.read()
        try:
            csv_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Uploaded CSV must be valid UTF-8",
            ) from exc
        source = file.filename or "uploaded.csv"
    else:
        if not _DEFAULT_MASTER_CSV.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Default data/product_master.csv not found",
            )
        csv_text = _DEFAULT_MASTER_CSV.read_text(encoding="utf-8-sig")
        source = "data/product_master.csv"

    try:
        parsed, errors = parse_product_master_csv(csv_text)
    except ProductCSVError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": str(exc), "errors": exc.errors},
        ) from exc

    if errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"message": f"CSV contains {len(errors)} malformed row(s)", "errors": errors},
        )

    summary = upsert_products(db, parsed)
    append_audit_event(
        db,
        event_type="PRODUCTS_IMPORTED",
        entity_type="product_master",
        entity_id=_SYSTEM_IMPORT_ENTITY_ID,
        actor_id=admin.id,
        payload={
            "source": source,
            "inserted": summary.inserted,
            "updated": summary.updated,
            "unchanged": summary.unchanged,
            "total": summary.total,
        },
    )
    db.commit()

    return {
        "source": source,
        "inserted": summary.inserted,
        "updated": summary.updated,
        "unchanged": summary.unchanged,
        "total": summary.total,
    }
