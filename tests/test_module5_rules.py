"""Module 5 unit tests: deterministic rule engine R1.1–R1.12, R2.1–R2.2, R3.1–R3.3 + dedupe."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from app.extraction.models import ExtractedSpan, ExtractionResult
from app.products.loader import parse_product_master_csv
from app.rules import ProductRecord, evaluate_artwork
from app.rules.normalizer import (
    format_number_clean,
    normalize_mrp_text,
    normalize_net_qty_text,
    parse_mrp_value,
    parse_net_qty,
)

MASTER_CSV = Path(__file__).resolve().parent.parent / "data" / "product_master.csv"
LOCAL_DB = Path(__file__).resolve().parent.parent / "local_dev.db"


def _load_master_products() -> dict[str, ProductRecord]:
    parsed, errors = parse_product_master_csv(MASTER_CSV.read_text(encoding="utf-8-sig"))
    assert errors == []
    return {
        p.product_code: ProductRecord(
            product_code=p.product_code,
            product_name=p.product_name,
            variant=p.variant,
            net_quantity=p.net_quantity,
            net_qty_value=p.net_qty_value,
            net_qty_unit=p.net_qty_unit,
            mrp_inr=p.mrp_inr,
            ingredients_in_order=p.ingredients_in_order,
            approved_claims=p.approved_claims,
        )
        for p in parsed
    }


def _make_standard_pack(
    product: ProductRecord,
    *,
    product_name: str | None = None,
    claims: list[str] | None = None,
    front_net_qty: str | None = None,
    back_net_qty: str | None = None,
    include_net_qty: bool = True,
    mrp_line: str | None = None,
    include_tax_phrase: bool = True,
    include_batch: bool = True,
    include_mfg_date: bool = True,
    include_expiry: bool = True,
    include_mfg_by: bool = True,
    include_licence: bool = True,
    include_customer_care: bool = True,
    directions_heading: str = "DIRECTIONS",
    ingredients_override: list[str] | None = None,
    mrp_height: float | None = 12.0,
    mrp_cap_height: float | None = 11.0,
    net_qty_height: float | None = 13.0,
    ing_height: float | None = 13.0,
    ing_cap_height: float | None = 10.0,
    mrp_conf: float = 0.99,
) -> ExtractionResult:
    spans: list[ExtractedSpan] = [
        ExtractedSpan("FRONT", (10, 10, 80, 25), 10.0, "front", "pymupdf", 1.0),
        ExtractedSpan("PILGRIM", (10, 35, 120, 60), 20.0, "front", "pymupdf", 1.0),
        ExtractedSpan(product_name or product.product_name, (10, 120, 400, 165), 42.0, "front", "pymupdf", 1.0),
        ExtractedSpan(product.variant, (10, 175, 300, 195), 18.0, "front", "pymupdf", 1.0),
    ]
    y = 220.0
    for claim in (claims if claims is not None else product.approved_claims):
        spans.append(ExtractedSpan(f"• {claim}", (10, y, 320, y + 20), 18.0, "front", "pymupdf", 1.0))
        y += 30.0
    if include_net_qty:
        spans.append(ExtractedSpan(front_net_qty or product.net_quantity, (10, 500, 80, 520), 18.0, "front", "pymupdf", 1.0))

    ings = ingredients_override if ingredients_override is not None else product.ingredients_in_order
    spans.extend(
        [
            ExtractedSpan("BACK", (510, 10, 580, 25), 10.0, "back", "pymupdf", 1.0),
            ExtractedSpan(directions_heading, (510, 50, 620, 65), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Apply daily on clean skin.", (510, 75, 750, 90), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("INGREDIENTS", (510, 105, 620, 120), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan(", ".join(ings) + ".", (510, 130, 850, 145), ing_height, "back", "pymupdf", 1.0, cap_height_px=ing_cap_height),
            ExtractedSpan("CAUTION", (510, 165, 600, 180), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("For external use only.", (510, 190, 720, 205), 12.0, "back", "pymupdf", 1.0),
        ]
    )
    by = 230.0
    if include_net_qty:
        spans.append(
            ExtractedSpan(f"Net Qty: {back_net_qty or product.net_quantity}", (520, by, 680, by + 16), net_qty_height, "back", "pymupdf", 1.0, in_mrp_box=True, cap_height_px=net_qty_height)
        )
        by += 22.0
    mrp_val_str = format_number_clean(product.mrp_inr)
    mrp_text = mrp_line if mrp_line is not None else f"MRP Rs {mrp_val_str}.00"
    if include_tax_phrase:
        mrp_text = f"{mrp_text} (Inclusive of all taxes)"
    spans.append(
        ExtractedSpan(mrp_text, (520, by, 760, by + 16), mrp_height, "back", "pymupdf", mrp_conf, in_mrp_box=True, cap_height_px=mrp_cap_height)
    )
    by += 22.0
    if include_batch:
        spans.append(ExtractedSpan("Batch No.: PGB2611A", (520, by, 700, by + 16), 12.0, "back", "pymupdf", 1.0, in_mrp_box=True))
        by += 22.0
    if include_mfg_date:
        spans.append(ExtractedSpan("Mfg. Date: 11/2026", (520, by, 700, by + 16), 12.0, "back", "pymupdf", 1.0, in_mrp_box=True))
        by += 22.0
    if include_expiry:
        spans.append(ExtractedSpan("Use before: 10/2028", (520, by, 700, by + 16), 12.0, "back", "pymupdf", 1.0, in_mrp_box=True))
        by += 22.0
    if include_mfg_by:
        spans.append(ExtractedSpan("Manufactured by: Sunline Cosmetics Pvt. Ltd., Plot 14, Taloja, Raigad 410208, Maharashtra", (510, 380, 900, 396), 11.0, "back", "pymupdf", 1.0))
    if include_licence:
        spans.append(ExtractedSpan("Mfg. Lic. No.: MH/COS/2024/1187", (510, 405, 760, 421), 11.0, "back", "pymupdf", 1.0))
    spans.append(ExtractedSpan("Marketed by: Pilgrim (mock), Andheri East, Mumbai 400069", (510, 430, 860, 446), 11.0, "back", "pymupdf", 1.0))
    if include_customer_care:
        spans.append(ExtractedSpan("Customer care: care@example.com | 1800-000-0000", (510, 455, 820, 471), 11.0, "back", "pymupdf", 1.0))

    return ExtractionResult(spans=spans, panels_detected=["front", "back"], overall_ocr_confidence=0.99, extraction_method="pymupdf")


# --- Normalizer tests ---

def test_mrp_normalizer_variants() -> None:
    assert normalize_mrp_text("MRPRs 649.00") == "MRP Rs 649.00"
    assert parse_mrp_value("MRP Rs 649") == (True, Decimal("649"), "MRP Rs 649")
    assert parse_mrp_value("MRP Rs. 649.00") == (True, Decimal("649"), "MRP Rs. 649.00")
    assert parse_mrp_value("MRP ₹649") == (True, Decimal("649"), "MRP ₹649")
    assert parse_mrp_value("MRP ₹ 649.00") == (True, Decimal("649"), "MRP ₹ 649.00")
    assert parse_mrp_value("MRPRs 649.00") == (True, Decimal("649"), "MRP Rs 649.00")
    assert parse_mrp_value("MRP 649.00") == (False, Decimal("649"), "MRP 649.00")


def test_net_qty_normalizer_variants() -> None:
    assert normalize_net_qty_text("30ml") == "30 ml"
    assert normalize_net_qty_text("30 mL") == "30 ml"
    assert parse_net_qty("30ml") == (Decimal("30"), "ml")
    assert parse_net_qty("30 ml") == (Decimal("30"), "ml")
    assert parse_net_qty("200 g") == (Decimal("200"), "g")


# --- Fixture-driven ground truth (A01–A12 + A02_v2) ---

def test_ground_truth_a01_a08_a12_clean() -> None:
    prods = _load_master_products()
    for code in ("P1", "P6", "P8"):
        res = evaluate_artwork(_make_standard_pack(prods[code]), product=prods[code])
        assert res.findings == []


def test_ground_truth_a02_mrp_mismatch_and_v2_clean() -> None:
    prods = _load_master_products()
    p2 = prods["P2"]
    v1 = evaluate_artwork(_make_standard_pack(p2, mrp_line="MRP Rs 499.00"), product=p2)
    assert [(f.error_type, f.rule_ids) for f in v1.findings] == [("MRP_MISMATCH", ["R1.3"])]
    assert "499" in v1.findings[0].detail and "449" in v1.findings[0].detail

    v2 = evaluate_artwork(_make_standard_pack(p2, mrp_line="MRP Rs 449.00"), product=p2)
    assert v2.findings == []


def test_ground_truth_a03_missing_net_quantity() -> None:
    prods = _load_master_products()
    res = evaluate_artwork(_make_standard_pack(prods["P3"], include_net_qty=False), product=prods["P3"])
    assert [(f.error_type, f.rule_ids) for f in res.findings] == [("MISSING_NET_QUANTITY", ["R1.2"])]


def test_ground_truth_a04_banned_claims_dedupe_with_r3_1() -> None:
    prods = _load_master_products()
    p7 = prods["P7"]
    claims = list(p7.approved_claims) + ["Cures hair fall in 2 weeks", "100% guaranteed results"]
    res = evaluate_artwork(_make_standard_pack(p7, claims=claims), product=p7)
    assert len(res.findings) == 2
    by_type = {f.error_type: f for f in res.findings}
    assert set(by_type.keys()) == {"BANNED_MEDICAL_CLAIM", "BANNED_ABSOLUTE_CLAIM"}
    assert by_type["BANNED_MEDICAL_CLAIM"].rule_ids == ["R3.1", "R3.2"]
    assert by_type["BANNED_ABSOLUTE_CLAIM"].rule_ids == ["R3.1", "R3.3"]
    # Both banned absolute tokens cited in ONE finding, not split.
    abs_detail = by_type["BANNED_ABSOLUTE_CLAIM"].detail.lower()
    assert "100%" in abs_detail and "guaranteed" in abs_detail


def test_ground_truth_a05_missing_ingredient() -> None:
    prods = _load_master_products()
    p8 = prods["P8"]
    short_list = [i for i in p8.ingredients_in_order if i != "Ascorbyl Glucoside"]
    res = evaluate_artwork(_make_standard_pack(p8, ingredients_override=short_list), product=p8)
    assert [(f.error_type, f.rule_ids) for f in res.findings] == [("MISSING_INGREDIENT", ["R1.11"])]
    assert "Ascorbyl Glucoside" in res.findings[0].detail


def test_ground_truth_a06_missing_batch_and_expiry() -> None:
    prods = _load_master_products()
    res = evaluate_artwork(
        _make_standard_pack(prods["P4"], include_batch=False, include_expiry=False),
        product=prods["P4"],
    )
    assert {(f.error_type, tuple(f.rule_ids)) for f in res.findings} == {
        ("MISSING_BATCH_NUMBER", ("R1.5",)),
        ("MISSING_EXPIRY", ("R1.7",)),
    }


def test_ground_truth_a07_three_distinct_defects_no_autocorrect() -> None:
    prods = _load_master_products()
    p3 = prods["P3"]
    ings_with_typo = [
        "Niacinamde" if ing == "Niacinamide" else ing
        for ing in p3.ingredients_in_order
    ]
    res = evaluate_artwork(
        _make_standard_pack(
            p3,
            product_name="10% Niacinamde Face Serum",
            directions_heading="DIRECTONS",
            ingredients_override=ings_with_typo,
        ),
        product=p3,
    )
    assert len(res.findings) == 3
    by_rules = {tuple(f.rule_ids): f for f in res.findings}
    assert set(by_rules.keys()) == {("R1.1", "R2.2"), ("R1.11", "R2.2"), ("R2.2",)}

    name_finding = by_rules[("R1.1", "R2.2")]
    assert name_finding.error_type == "PRODUCT_NAME_MISMATCH"
    assert "Niacinamde" in name_finding.detail

    ing_finding = by_rules[("R1.11", "R2.2")]
    assert ing_finding.error_type == "SPELLING_ERROR"
    assert "Niacinamde" in ing_finding.detail

    heading_finding = by_rules[("R2.2",)]
    assert heading_finding.error_type == "SPELLING_ERROR"
    assert "DIRECTONS" in heading_finding.detail


def test_ground_truth_a09_wrong_unit() -> None:
    prods = _load_master_products()
    p2 = prods["P2"]
    res = evaluate_artwork(_make_standard_pack(p2, front_net_qty="200 g", back_net_qty="200 g"), product=p2)
    assert [(f.error_type, f.rule_ids) for f in res.findings] == [("NET_QUANTITY_WRONG_UNIT", ["R1.2"])]


def test_ground_truth_a10_four_missing_rows() -> None:
    prods = _load_master_products()
    res = evaluate_artwork(
        _make_standard_pack(
            prods["P5"],
            include_mfg_by=False,
            include_licence=False,
            include_customer_care=False,
        ),
        product=prods["P5"],
    )
    assert len(res.findings) == 4
    assert {f.error_type for f in res.findings} == {
        "MISSING_MANUFACTURER_NAME",
        "MISSING_MANUFACTURER_ADDRESS",
        "MISSING_LICENCE_NUMBER",
        "MISSING_CUSTOMER_CARE",
    }


def test_ground_truth_a11_r1_4_independent_of_r2_1() -> None:
    prods = _load_master_products()
    p1 = prods["P1"]
    # Measurably small MRP + missing tax phrase -> BOTH findings emitted.
    res = evaluate_artwork(
        _make_standard_pack(
            p1,
            mrp_line="MRPRs 649.00",
            include_tax_phrase=False,
            mrp_height=5.0,
            mrp_cap_height=5.0,
        ),
        product=p1,
    )
    assert {(f.error_type, tuple(f.rule_ids)) for f in res.findings} == {
        ("MISSING_INCLUSIVE_OF_TAXES", ("R1.4",)),
        ("MRP_TEXT_TOO_SMALL", ("R2.1",)),
    }

    # Unmeasurable MRP height (None) MUST NOT suppress MISSING_INCLUSIVE_OF_TAXES.
    res_unm = evaluate_artwork(
        _make_standard_pack(
            p1,
            mrp_line="MRPRs 649.00",
            include_tax_phrase=False,
            mrp_height=None,
            mrp_cap_height=None,
        ),
        product=p1,
    )
    assert {(f.error_type, tuple(f.rule_ids), f.review_status) for f in res_unm.findings} == {
        ("MISSING_INCLUSIVE_OF_TAXES", ("R1.4",), "FAIL"),
        ("FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED", ("R2.1",), "REVIEW_REQUIRED"),
    }


# --- Boundary, edge-case, and approved_claims tests ---

def test_r2_1_strict_ratio_boundary() -> None:
    prods = _load_master_products()
    p1 = prods["P1"]

    # ratio == 1.0 -> PASS
    ok = evaluate_artwork(_make_standard_pack(p1, mrp_height=10.0, mrp_cap_height=10.0, ing_cap_height=10.0), product=p1)
    assert ok.findings == []

    # ratio == 0.99 -> FAIL (no rounding tolerance!)
    fail = evaluate_artwork(_make_standard_pack(p1, mrp_height=9.9, mrp_cap_height=9.9, ing_cap_height=10.0), product=p1)
    assert [(f.error_type, f.review_status) for f in fail.findings] == [("MRP_TEXT_TOO_SMALL", "FAIL")]

    # height None -> REVIEW_REQUIRED
    rev = evaluate_artwork(_make_standard_pack(p1, mrp_height=None, mrp_cap_height=None, ing_cap_height=10.0), product=p1)
    assert [(f.error_type, f.review_status) for f in rev.findings] == [
        ("FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED", "REVIEW_REQUIRED")
    ]


def test_ingredient_order_and_duplicate_are_distinct() -> None:
    prods = _load_master_products()
    p2 = prods["P2"]
    swapped = list(p2.ingredients_in_order)
    swapped[0], swapped[1] = swapped[1], swapped[0]
    res_order = evaluate_artwork(_make_standard_pack(p2, ingredients_override=swapped), product=p2)
    assert [f.error_type for f in res_order.findings] == ["INGREDIENT_ORDER_MISMATCH"]

    duped = list(p2.ingredients_in_order) + ["Biotin"]
    res_dup = evaluate_artwork(_make_standard_pack(p2, ingredients_override=duped), product=p2)
    assert [f.error_type for f in res_dup.findings] == ["DUPLICATE_INGREDIENT"]


def test_approved_claim_exempts_banned_word() -> None:
    custom = ProductRecord(
        product_code="PX",
        product_name="Test Lotion",
        variant="with Oat",
        net_quantity="100 ml",
        net_qty_value=Decimal("100"),
        net_qty_unit="ml",
        mrp_inr=Decimal("299"),
        ingredients_in_order=["Aqua", "Oat Extract"],
        approved_claims=["Clinically proven hydration"],
    )
    res = evaluate_artwork(_make_standard_pack(custom, claims=["Clinically proven hydration"]), product=custom)
    assert res.findings == []


def test_ambiguous_product_match_returns_review_required() -> None:
    p_a = ProductRecord("PA", "Glow Face Serum", "", "30 ml", Decimal("30"), "ml", Decimal("499"), ["Aqua"], ["Mild"])
    p_b = ProductRecord("PB", "Glow Face Serum", "", "30 ml", Decimal("30"), "ml", Decimal("599"), ["Aqua"], ["Mild"])
    ext = _make_standard_pack(p_a)
    res = evaluate_artwork(ext, products=[p_a, p_b])
    assert res.match_status == "ambiguous"
    assert [(f.error_type, f.review_status) for f in res.findings] == [("PRODUCT_MATCH_AMBIGUOUS", "REVIEW_REQUIRED")]


def test_partial_panel_skips_absent_panel_rules() -> None:
    prods = _load_master_products()
    p1 = prods["P1"]
    ext = ExtractionResult(
        spans=[
            ExtractedSpan("FRONT", (10, 10, 80, 25), 10.0, "front", "pymupdf", 1.0),
            ExtractedSpan(p1.product_name, (10, 120, 400, 165), 42.0, "front", "pymupdf", 1.0),
            ExtractedSpan(p1.approved_claims[0], (10, 220, 300, 240), 18.0, "front", "pymupdf", 1.0),
        ],
        panels_detected=["front"],
        overall_ocr_confidence=1.0,
        extraction_method="pymupdf",
        review_flag="PARTIAL_PANEL",
    )
    res = evaluate_artwork(ext, product=p1)
    assert [f.error_type for f in res.findings] == ["PARTIAL_PANEL"]
    assert res.findings[0].review_status == "REVIEW_REQUIRED"


@pytest.mark.skipif(not LOCAL_DB.exists(), reason="local_dev.db not populated")
def test_real_extracted_artworks_from_local_db() -> None:
    """Smoke check against the real OCR extractions produced in Module 4."""
    prods = _load_master_products()
    conn = sqlite3.connect(LOCAL_DB)
    try:
        rows = conn.execute(
            "SELECT a.display_label, v.version_number, p.product_code, r.raw_extraction "
            "FROM validation_runs r "
            "JOIN artwork_versions v ON r.artwork_version_id = v.id "
            "JOIN artworks a ON v.artwork_id = a.id "
            "JOIN products p ON a.product_id = p.id "
            "ORDER BY a.display_label, v.version_number"
        ).fetchall()
    finally:
        conn.close()

    by_key: dict[tuple[str, int], list[tuple[str, list[str]]]] = {}
    for label, ver, pc, raw in rows:
        d = json.loads(raw)
        spans = [
            ExtractedSpan(
                text=s["text"],
                bbox=tuple(s["bbox"]),
                height_px=s["height_px"],
                cap_height_px=s.get("cap_height_px"),
                panel=s["panel"],
                source=s["source"],
                confidence=s["confidence"],
                font_name=s.get("font_name"),
                in_mrp_box=s.get("in_mrp_box", False),
                page_number=s.get("page_number", 1),
            )
            for s in d["spans"]
        ]
        res = evaluate_artwork(
            ExtractionResult(
                spans=spans,
                panels_detected=d["panels_detected"],
                overall_ocr_confidence=d["overall_ocr_confidence"],
                extraction_method=d["extraction_method"],
            ),
            product=prods[pc],
        )
        by_key[(label[:3], ver)] = [(f.error_type, f.rule_ids) for f in res.findings]

    assert by_key[("A01", 1)] == []
    assert by_key[("A02", 1)] == [("MRP_MISMATCH", ["R1.3"])]
    assert by_key[("A02", 2)] == []
    assert by_key[("A03", 1)] == [("MISSING_NET_QUANTITY", ["R1.2"])]
    assert set(t for t, _ in by_key[("A04", 1)]) == {"BANNED_MEDICAL_CLAIM", "BANNED_ABSOLUTE_CLAIM"}
    assert by_key[("A05", 1)] == [("MISSING_INGREDIENT", ["R1.11"])]
    assert set(t for t, _ in by_key[("A06", 1)]) == {"MISSING_BATCH_NUMBER", "MISSING_EXPIRY"}
    assert by_key[("A07", 1)] == [
        ("PRODUCT_NAME_MISMATCH", ["R1.1", "R2.2"]),
        ("SPELLING_ERROR", ["R1.11", "R2.2"]),
        ("SPELLING_ERROR", ["R2.2"]),
    ]
    assert by_key[("A08", 1)] == []
    assert by_key[("A09", 1)] == [("NET_QUANTITY_WRONG_UNIT", ["R1.2"])]
    assert set(t for t, _ in by_key[("A10", 1)]) == {
        "MISSING_MANUFACTURER_NAME",
        "MISSING_MANUFACTURER_ADDRESS",
        "MISSING_LICENCE_NUMBER",
        "MISSING_CUSTOMER_CARE",
    }
    assert set(t for t, _ in by_key[("A11", 1)]) == {"MISSING_INCLUSIVE_OF_TAXES", "MRP_TEXT_TOO_SMALL"}
    assert by_key[("A12", 1)] == []
