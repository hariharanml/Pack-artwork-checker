"""Robust CSV parser and idempotent DB upsert for product_master.csv."""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Product

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS: tuple[str, ...] = (
    "product_code",
    "product_name",
    "variant",
    "net_quantity",
    "mrp_inr",
    "ingredients_in_order",
    "approved_claims",
)

ALLOWED_NET_QTY_UNITS: frozenset[str] = frozenset({"ml", "l", "g", "kg"})

_NET_QTY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]+)\s*$")


class ProductCSVError(ValueError):
    """Raised when product_master.csv has structural or row-level errors."""

    def __init__(self, message: str, errors: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.errors: list[dict[str, object]] = errors or []


@dataclass(frozen=True)
class ParsedProduct:
    product_code: str
    product_name: str
    variant: str
    net_quantity: str
    net_qty_value: Decimal
    net_qty_unit: str
    mrp_inr: Decimal
    ingredients_in_order: list[str]
    approved_claims: list[str]


@dataclass
class ImportSummary:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    total: int = 0
    errors: list[dict[str, object]] = field(default_factory=list)


def split_semicolon_list(raw: str | None) -> list[str]:
    """Split a semicolon-delimited field into trimmed items, preserving internal commas."""
    if raw is None:
        return []
    return [item.strip() for item in raw.split(";") if item.strip()]


def parse_net_quantity(raw: str) -> tuple[Decimal, str, str]:
    """Parse net quantity string into (value, normalized_unit, normalized_label)."""
    match = _NET_QTY_RE.match(raw or "")
    if not match:
        raise ValueError(f"Invalid net_quantity format: {raw!r}")
    raw_value, raw_unit = match.group(1), match.group(2).lower()
    if raw_unit not in ALLOWED_NET_QTY_UNITS:
        raise ValueError(
            f"Invalid net_quantity unit {raw_unit!r}; expected one of {sorted(ALLOWED_NET_QTY_UNITS)}"
        )
    try:
        value = Decimal(raw_value)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric net_quantity value: {raw_value!r}") from exc
    if value <= 0:
        raise ValueError(f"net_quantity must be positive: {raw!r}")

    # Normalize label: strip trailing zeros for integer values (e.g. 30.00 -> "30 ml").
    value_str = format(value.normalize(), "f") if value == value.to_integral_value() else str(value.normalize())
    if "." in value_str:
        value_str = value_str.rstrip("0").rstrip(".")
    normalized_label = f"{value_str} {raw_unit}"
    return value, raw_unit, normalized_label


def parse_mrp(raw: str) -> Decimal:
    """Parse mrp_inr string into a positive Decimal normalized to 2 decimal places."""
    cleaned = (raw or "").strip().replace(",", "")
    if not cleaned:
        raise ValueError("mrp_inr is empty")
    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid mrp_inr value: {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"mrp_inr must be positive: {raw!r}")
    return value.quantize(Decimal("0.01"))


def parse_product_master_csv(csv_text: str) -> tuple[list[ParsedProduct], list[dict[str, object]]]:
    """Parse CSV content using Python's csv module.

    Handles UTF-8 BOM, CRLF line endings, and quoted commas inside fields.
    Returns (valid_products, row_errors). Raises ProductCSVError if required
    headers are missing.
    """
    # Strip optional UTF-8 BOM if caller passed decoded text directly.
    cleaned_text = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned_text, newline=""))

    if reader.fieldnames is None:
        raise ProductCSVError("CSV file is empty or missing header row")

    normalized_headers = [h.strip() for h in reader.fieldnames if h is not None]
    missing_cols = [col for col in REQUIRED_COLUMNS if col not in normalized_headers]
    if missing_cols:
        raise ProductCSVError(
            f"Missing required columns: {', '.join(missing_cols)}",
            errors=[{"row": 1, "error": f"Missing required columns: {', '.join(missing_cols)}"}],
        )

    reader.fieldnames = normalized_headers
    parsed: list[ParsedProduct] = []
    errors: list[dict[str, object]] = []
    seen_codes: set[str] = set()

    for row_num, row in enumerate(reader, start=2):
        # Skip completely blank lines (common with trailing CRLF).
        if not any((v or "").strip() for v in row.values() if isinstance(v, str)):
            continue

        product_code = (row.get("product_code") or "").strip()
        product_name = (row.get("product_name") or "").strip()
        variant = (row.get("variant") or "").strip()
        raw_net_qty = (row.get("net_quantity") or "").strip()
        raw_mrp = (row.get("mrp_inr") or "").strip()
        ingredients = split_semicolon_list(row.get("ingredients_in_order"))
        approved_claims = split_semicolon_list(row.get("approved_claims"))

        row_errs: list[str] = []
        if not product_code:
            row_errs.append("product_code is empty")
        elif product_code in seen_codes:
            row_errs.append(f"duplicate product_code: {product_code}")

        if not product_name:
            row_errs.append("product_name is empty")

        net_qty_value: Decimal | None = None
        net_qty_unit = ""
        normalized_net_qty = ""
        try:
            net_qty_value, net_qty_unit, normalized_net_qty = parse_net_quantity(raw_net_qty)
        except ValueError as exc:
            row_errs.append(str(exc))

        mrp_value: Decimal | None = None
        try:
            mrp_value = parse_mrp(raw_mrp)
        except ValueError as exc:
            row_errs.append(str(exc))

        if row_errs:
            err_entry: dict[str, object] = {
                "row": row_num,
                "product_code": product_code or None,
                "error": "; ".join(row_errs),
            }
            errors.append(err_entry)
            logger.warning("Skipping malformed product row %s: %s", row_num, err_entry["error"])
            continue

        seen_codes.add(product_code)
        assert net_qty_value is not None and mrp_value is not None
        parsed.append(
            ParsedProduct(
                product_code=product_code,
                product_name=product_name,
                variant=variant,
                net_quantity=normalized_net_qty,
                net_qty_value=net_qty_value,
                net_qty_unit=net_qty_unit,
                mrp_inr=mrp_value,
                ingredients_in_order=ingredients,
                approved_claims=approved_claims,
            )
        )

    return parsed, errors


def upsert_products(db: Session, products: list[ParsedProduct]) -> ImportSummary:
    """Idempotently upsert parsed products by product_code."""
    summary = ImportSummary(total=len(products))

    for item in products:
        existing = db.execute(
            select(Product).where(Product.product_code == item.product_code)
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                Product(
                    product_code=item.product_code,
                    product_name=item.product_name,
                    variant=item.variant,
                    net_quantity=item.net_quantity,
                    net_qty_value=item.net_qty_value,
                    net_qty_unit=item.net_qty_unit,
                    mrp_inr=item.mrp_inr,
                    ingredients_in_order=item.ingredients_in_order,
                    approved_claims=item.approved_claims,
                )
            )
            summary.inserted += 1
        else:
            changed = (
                existing.product_name != item.product_name
                or existing.variant != item.variant
                or existing.net_quantity != item.net_quantity
                or Decimal(existing.net_qty_value) != item.net_qty_value
                or existing.net_qty_unit != item.net_qty_unit
                or Decimal(existing.mrp_inr) != item.mrp_inr
                or existing.ingredients_in_order != item.ingredients_in_order
                or existing.approved_claims != item.approved_claims
            )
            if changed:
                existing.product_name = item.product_name
                existing.variant = item.variant
                existing.net_quantity = item.net_quantity
                existing.net_qty_value = item.net_qty_value
                existing.net_qty_unit = item.net_qty_unit
                existing.mrp_inr = item.mrp_inr
                existing.ingredients_in_order = item.ingredients_in_order
                existing.approved_claims = item.approved_claims
                summary.updated += 1
            else:
                summary.unchanged += 1

    db.flush()
    return summary


def load_product_master_file(
    db: Session,
    csv_path: Path,
    *,
    strict: bool = True,
) -> ImportSummary:
    """Read, validate, and upsert a product_master.csv file.

    When strict=True, any row-level error raises ProductCSVError before any writes commit.
    """
    raw_text = csv_path.read_text(encoding="utf-8-sig")
    parsed, errors = parse_product_master_csv(raw_text)
    if strict and errors:
        raise ProductCSVError(
            f"Product CSV validation failed with {len(errors)} error(s)",
            errors=errors,
        )
    summary = upsert_products(db, parsed)
    summary.errors = errors
    return summary
