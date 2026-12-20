"""Deterministic CSV export builder for compliance check results.

Generates CSV rows strictly from DB records (artwork_versions with
include_in_export=True) and finding.rule_ids via the shared format_detail()
helper — zero hardcoded artwork IDs, zero drift between internal rule_ids
and CSV detail text.
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.extraction.models import ExtractedSpan, ExtractionResult
from app.models import (
    Artwork,
    ArtworkVersion,
    Finding,
    Product,
    ReviewStatus,
    ValidationRun,
)
from app.rules import ProductRecord, evaluate_artwork
from app.rules.models import _rule_sort_key, format_detail

CSV_HEADER: tuple[str, str, str] = ("artwork", "error_type", "detail")
CLEAN_DETAIL = "No problems found (rules R1.1-R1.12, R2.1-R2.2, R3.1-R3.3 checked)"


def derive_artwork_label(display_label: str) -> str:
    """Extract concise artwork label from display_label (e.g. stem prefix before first '_')."""
    cleaned = (display_label or "").strip()
    if "_" in cleaned:
        return cleaned.split("_", 1)[0]
    return cleaned


def _product_to_record(product: Product) -> ProductRecord:
    return ProductRecord(
        product_code=product.product_code,
        product_name=product.product_name,
        variant=product.variant,
        net_quantity=product.net_quantity,
        net_qty_value=Decimal(product.net_qty_value),
        net_qty_unit=product.net_qty_unit,
        mrp_inr=Decimal(product.mrp_inr),
        ingredients_in_order=list(product.ingredients_in_order),
        approved_claims=list(product.approved_claims),
    )


def _extraction_from_raw(raw: dict[str, object]) -> ExtractionResult:
    raw_spans = raw.get("spans") or []
    spans: list[ExtractedSpan] = []
    if isinstance(raw_spans, list):
        for s in raw_spans:
            if not isinstance(s, dict):
                continue
            bbox_raw = s.get("bbox") or [0.0, 0.0, 0.0, 0.0]
            spans.append(
                ExtractedSpan(
                    text=str(s.get("text", "")),
                    bbox=(float(bbox_raw[0]), float(bbox_raw[1]), float(bbox_raw[2]), float(bbox_raw[3])),
                    height_px=float(s["height_px"]) if s.get("height_px") is not None else None,
                    cap_height_px=float(s["cap_height_px"]) if s.get("cap_height_px") is not None else None,
                    panel=str(s.get("panel", "unknown")),
                    source=str(s.get("source", "paddleocr")),
                    confidence=float(s.get("confidence", 0.0)),
                    font_name=str(s["font_name"]) if s.get("font_name") else None,
                    in_mrp_box=bool(s.get("in_mrp_box", False)),
                    page_number=int(s.get("page_number", 1)),
                )
            )
    panels = raw.get("panels_detected") or []
    overall = raw.get("overall_ocr_confidence")
    return ExtractionResult(
        spans=spans,
        panels_detected=[str(p) for p in panels] if isinstance(panels, list) else [],
        overall_ocr_confidence=float(overall) if overall is not None else None,
        extraction_method=str(raw.get("extraction_method", "paddleocr")),
        page_count=int(raw.get("page_count", 1)),
        warnings=[str(w) for w in (raw.get("warnings") or [])] if isinstance(raw.get("warnings"), list) else [],
        review_flag=str(raw["review_flag"]) if raw.get("review_flag") else None,
    )


def _format_finding_detail_from_row(finding: Finding) -> str:
    """Guarantee CSV detail cites the exact finding.rule_ids list with no drift."""
    rule_ids = list(finding.rule_ids or [])
    detail = (finding.detail or "").strip()
    if rule_ids:
        # Strip any leading "[...]" tag before re-formatting from finding.rule_ids
        # so the exported rule IDs always reflect finding.rule_ids verbatim.
        body = detail
        if body.startswith("[") and "] " in body:
            body = body.split("] ", 1)[1]
        return format_detail(rule_ids, body)
    return detail


def _ensure_findings_persisted(
    db: Session,
    run: ValidationRun,
    version: ArtworkVersion,
    product: Product,
) -> list[Finding]:
    """Return persisted findings for run; if none exist yet, evaluate rule engine and persist."""
    existing = db.execute(
        select(Finding).where(Finding.validation_run_id == run.id)
    ).scalars().all()
    if existing:
        return list(existing)

    extraction = _extraction_from_raw(run.raw_extraction or {})
    output = evaluate_artwork(
        extraction,
        product=_product_to_record(product),
        artwork_version_id=str(version.id),
    )

    persisted: list[Finding] = []
    for rf in output.findings:
        row = Finding(
            validation_run_id=run.id,
            artwork_version_id=version.id,
            error_type=rf.error_type,
            rule_ids=list(rf.rule_ids),
            detail=format_detail(rf.rule_ids, rf.message),
            extracted_value=rf.extracted_value,
            expected_value=rf.expected_value,
            evidence=dict(rf.evidence),
            confidence=(
                Decimal(str(round(rf.confidence, 3)))
                if rf.confidence is not None
                else None
            ),
            review_status=ReviewStatus(rf.review_status),
            dedupe_key=rf.dedupe_key,
        )
        db.add(row)
        persisted.append(row)
    db.flush()
    return persisted


def build_check_results_rows(
    db: Session,
    *,
    persist_missing: bool = True,
) -> list[tuple[str, str, str]]:
    """Build deterministic (artwork, error_type, detail) rows for all exportable versions.

    Selects only ArtworkVersion rows with include_in_export=True (never hardcodes IDs).
    """
    versions = db.execute(
        select(ArtworkVersion, Artwork, Product)
        .join(Artwork, ArtworkVersion.artwork_id == Artwork.id)
        .join(Product, Artwork.product_id == Product.id)
        .where(ArtworkVersion.include_in_export.is_(True))
        .order_by(Artwork.display_label, ArtworkVersion.version_number)
    ).all()

    rows: list[tuple[str, str, str]] = []
    for version, artwork, product in versions:
        label = derive_artwork_label(artwork.display_label)
        latest_run = db.execute(
            select(ValidationRun)
            .where(ValidationRun.artwork_version_id == version.id)
            .order_by(desc(ValidationRun.started_at))
            .limit(1)
        ).scalar_one_or_none()

        if latest_run is None:
            rows.append((label, "NOT_VALIDATED", "[R1.1] No validation run found for this artwork version"))
            continue

        if persist_missing:
            findings = _ensure_findings_persisted(db, latest_run, version, product)
        else:
            findings = db.execute(
                select(Finding).where(Finding.validation_run_id == latest_run.id)
            ).scalars().all()
            if not findings:
                extraction = _extraction_from_raw(latest_run.raw_extraction or {})
                output = evaluate_artwork(
                    extraction,
                    product=_product_to_record(product),
                    artwork_version_id=str(version.id),
                )
                actionable = [rf for rf in output.findings if rf.review_status != "PASS"]
                if not actionable:
                    rows.append((label, "NONE", CLEAN_DETAIL))
                else:
                    actionable.sort(
                        key=lambda f: (
                            tuple(_rule_sort_key(r) for r in f.rule_ids),
                            f.error_type,
                            f.detail,
                        )
                    )
                    for rf in actionable:
                        rows.append((label, rf.error_type, format_detail(rf.rule_ids, rf.message)))
                continue

        actionable_rows = [f for f in findings if f.review_status != ReviewStatus.PASS]
        if not actionable_rows:
            rows.append((label, "NONE", CLEAN_DETAIL))
            continue

        actionable_rows.sort(
            key=lambda f: (
                tuple(_rule_sort_key(r) for r in (f.rule_ids or [])),
                f.error_type,
                f.detail or "",
            )
        )
        for f in actionable_rows:
            rows.append((label, f.error_type, _format_finding_detail_from_row(f)))

    rows.sort(key=lambda r: (r[0], 0 if r[1] == "NONE" else 1))
    return rows


def render_check_results_csv(rows: list[tuple[str, str, str]]) -> str:
    """Serialize rows to RFC 4180 CSV with exact header artwork,error_type,detail."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    writer.writerows(rows)
    return buf.getvalue()
