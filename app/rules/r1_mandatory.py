"""Mandatory declaration rules R1.1–R1.12 (pure deterministic functions)."""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher

from app.extraction.models import ExtractedSpan, ExtractionResult
from app.rules.lexicons import CANONICAL_HEADINGS
from app.rules.models import ProductRecord, RuleFinding, make_evidence
from app.rules.normalizer import (
    TextLine,
    collapse_ws,
    format_number_clean,
    group_panel_lines,
    is_net_qty_labeled,
    normalize_heading,
    normalize_mrp_text,
    normalize_net_qty_text,
    parse_mrp_value,
    parse_net_qty,
    split_ingredients,
    unit_class,
)

_BATCH_LABEL_RE = re.compile(r"\bbatch\s*(?:no\.?|number|#)\s*[:\-]?\s*([A-Za-z0-9\-/]+)?", re.IGNORECASE)
_MFG_DATE_LABEL_RE = re.compile(r"\bmfg\.?\s*date\s*[:\-]?\s*(.*)", re.IGNORECASE)
_EXPIRY_LABEL_RE = re.compile(r"\b(?:use\s*before|expiry|exp\.?|best\s*before)\s*[:\-]?\s*(.*)", re.IGNORECASE)
_MONTH_YEAR_RE = re.compile(
    r"\b(?:(0?[1-9]|1[0-2])\s*[/\-]\s*(\d{4}|\d{2})|(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s*[\-/]?\s*(\d{4}|\d{2}))\b",
    re.IGNORECASE,
)
_MFG_BY_RE = re.compile(r"\bmanufactured\s+by\s*[:\-]?\s*(.*)", re.IGNORECASE)
_PIN_RE = re.compile(r"\b(\d{5,7})\b")
_PIN_6_RE = re.compile(r"\b(\d{6})\b")
_LICENCE_RE = re.compile(r"\b(?:mfg\.?\s*)?lic\.?\s*no\.?\s*[:\-]?\s*([A-Za-z0-9/\-]{4,})?", re.IGNORECASE)
_CUSTOMER_CARE_RE = re.compile(r"\bcustomer\s*care\s*[:\-]?\s*(.*)", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+\s*@\s*[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-]{7,}\d)")


def _lines_for(extraction: ExtractionResult, panel: str | None = None) -> list[TextLine]:
    if panel is not None:
        return group_panel_lines(extraction.spans, panel)
    out: list[TextLine] = []
    for p in ("front", "back", "unknown"):
        out.extend(group_panel_lines(extraction.spans, p))
    return out


def _find_section_body(lines: list[TextLine], heading_targets: set[str]) -> tuple[TextLine | None, list[TextLine]]:
    """Locate a section heading line (exact or close fuzzy match) and collect body lines until next heading."""
    for idx, line in enumerate(lines):
        norm = normalize_heading(line.text)
        is_hit = norm in heading_targets
        if not is_hit and norm and len(norm) <= 24:
            for target in heading_targets:
                if SequenceMatcher(None, norm, target).ratio() >= 0.80:
                    is_hit = True
                    break
        if is_hit:
            body: list[TextLine] = []
            for j in range(idx + 1, len(lines)):
                cand = lines[j]
                cnorm = normalize_heading(cand.text)
                if cnorm in CANONICAL_HEADINGS or any(
                    SequenceMatcher(None, cnorm, k).ratio() >= 0.82
                    for k in CANONICAL_HEADINGS
                    if cnorm and len(cnorm) <= 24
                ):
                    break
                if cand.spans and any(s.in_mrp_box for s in cand.spans):
                    break
                if re.search(r"\b(?:manufactured by|mfg\.?\s*lic|marketed by|customer care)\b", cand.text, re.IGNORECASE):
                    break
                body.append(cand)
            return line, body
    return None, []


def _extract_candidate_product_name(extraction: ExtractionResult, product: ProductRecord) -> tuple[str | None, ExtractedSpan | None]:
    """Extract the displayed product name phrase from the front panel (no autocorrect)."""
    front_spans = [
        s for s in extraction.spans
        if s.panel == "front" and s.text.strip()
        and "front" not in s.text.lower()
        and s.text.strip().upper() != "PILGRIM"
    ]
    if not front_spans:
        return None, None

    # Sort top-to-bottom.
    front_spans.sort(key=lambda s: (s.bbox[1], s.bbox[0]))

    # Primary heuristic: largest text spans on front panel (title can wrap to 2 adjacent lines).
    sized = [s for s in front_spans if s.height_px is not None]
    if sized:
        max_h = max(s.height_px for s in sized if s.height_px is not None)
        title_spans = [s for s in front_spans if s.height_px is not None and s.height_px >= max_h * 0.72]
        if title_spans:
            title_spans.sort(key=lambda s: (round(s.bbox[1] / 12.0), s.bbox[0]))
            joined = collapse_ws(" ".join(s.text for s in title_spans))
            return joined, title_spans[0]

    # Fallback when font heights are unavailable: best fuzzy match against master product name lines.
    name_lower = product.product_name.lower()
    for span in front_spans:
        if SequenceMatcher(None, span.text.lower(), name_lower).ratio() >= 0.65:
            return collapse_ws(span.text), span
    return collapse_ws(front_spans[0].text), front_spans[0]


def check_r1_1_product_name(extraction: ExtractionResult, product: ProductRecord) -> list[RuleFinding]:
    """R1.1: Product name must match product master (no autocorrect)."""
    extracted, span = _extract_candidate_product_name(extraction, product)
    if not extracted or span is None:
        return [
            RuleFinding(
                error_type="MISSING_PRODUCT_NAME",
                rule_ids=["R1.1"],
                message=f"Product name missing; expected '{product.product_name}'",
                extracted_value=None,
                expected_value=product.product_name,
                evidence=make_evidence(None, panel="front"),
                review_status="FAIL",
                span_key="product_name",
                root_cause="product_name",
            )
        ]

    if collapse_ws(extracted).lower() == collapse_ws(product.product_name).lower():
        return []

    return [
        RuleFinding(
            error_type="PRODUCT_NAME_MISMATCH",
            rule_ids=["R1.1", "R2.2"],
            message=f"Product name '{extracted}' does not match master '{product.product_name}'",
            extracted_value=extracted,
            expected_value=product.product_name,
            evidence=make_evidence(span, panel="front"),
            confidence=span.confidence,
            review_status="FAIL",
            span_key="product_name",
            root_cause="product_name",
        )
    ]


def check_r1_2_net_quantity(extraction: ExtractionResult, product: ProductRecord) -> list[RuleFinding]:
    """R1.2: Net quantity must be present (number + unit) and match master exactly."""
    all_lines = _lines_for(extraction)
    labeled_hits: list[tuple[TextLine, tuple[Decimal, str]]] = []
    unlabeled_hits: list[tuple[TextLine, tuple[Decimal, str]]] = []

    for line in all_lines:
        # Ignore product-name/directions/ingredients lines like "2-3 drops" or "10%".
        norm = normalize_net_qty_text(line.text)
        parsed = parse_net_qty(norm)
        if parsed is None:
            continue
        if is_net_qty_labeled(norm):
            labeled_hits.append((line, parsed))
        elif line.panel == "front" and re.fullmatch(r"\d+(?:\.\d+)?\s*(?:ml|l|g|kg|oz|mg)", norm, re.IGNORECASE):
            unlabeled_hits.append((line, parsed))

    hits = labeled_hits if labeled_hits else unlabeled_hits
    if not hits:
        return [
            RuleFinding(
                error_type="MISSING_NET_QUANTITY",
                rule_ids=["R1.2"],
                message=f"Net quantity declaration missing; expected '{product.net_quantity}'",
                extracted_value=None,
                expected_value=product.net_quantity,
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="net_quantity",
                root_cause="net_quantity",
            )
        ]

    expected_val = Decimal(product.net_qty_value).normalize()
    expected_unit = product.net_qty_unit.lower()
    expected_str = product.net_quantity

    # Report one finding per root cause (prefer back-panel labeled span if present).
    line, (got_val, got_unit) = hits[0]
    got_str = f"{format_number_clean(got_val)} {got_unit}"
    rep_span = line.spans[0]

    if got_unit != expected_unit and unit_class(got_unit) != unit_class(expected_unit):
        return [
            RuleFinding(
                error_type="NET_QUANTITY_WRONG_UNIT",
                rule_ids=["R1.2"],
                message=(
                    f"Net quantity unit mismatch: extracted '{got_str}' ({unit_class(got_unit)}) "
                    f"vs master '{expected_str}' ({unit_class(expected_unit)})"
                ),
                extracted_value=got_str,
                expected_value=expected_str,
                evidence=make_evidence(rep_span),
                confidence=line.min_confidence,
                review_status="FAIL",
                span_key="net_quantity",
                root_cause="net_quantity",
            )
        ]

    if got_val != expected_val or got_unit != expected_unit:
        return [
            RuleFinding(
                error_type="NET_QUANTITY_MISMATCH",
                rule_ids=["R1.2"],
                message=f"Net quantity '{got_str}' does not match master '{expected_str}'",
                extracted_value=got_str,
                expected_value=expected_str,
                evidence=make_evidence(rep_span),
                confidence=line.min_confidence,
                review_status="FAIL",
                span_key="net_quantity",
                root_cause="net_quantity",
            )
        ]

    return []


def _find_mrp_lines(extraction: ExtractionResult) -> list[TextLine]:
    back_lines = _lines_for(extraction, "back")
    mrp_lines = [ln for ln in back_lines if "mrp" in ln.text.lower()]
    if mrp_lines:
        return mrp_lines
    return [ln for ln in _lines_for(extraction) if "mrp" in ln.text.lower()]


def check_r1_3_mrp(extraction: ExtractionResult, product: ProductRecord) -> list[RuleFinding]:
    """R1.3: MRP written as 'MRP Rs X' or 'MRP ₹X' (incl. OCR-joined 'MRPRs') matching master."""
    mrp_lines = _find_mrp_lines(extraction)
    expected_val = Decimal(product.mrp_inr).normalize()
    expected_str = f"MRP Rs {format_number_clean(expected_val)}"

    if not mrp_lines:
        return [
            RuleFinding(
                error_type="MISSING_MRP",
                rule_ids=["R1.3"],
                message=f"MRP declaration missing; expected '{expected_str}'",
                extracted_value=None,
                expected_value=expected_str,
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="mrp",
                root_cause="mrp",
            )
        ]

    line = mrp_lines[0]
    has_currency, got_val, norm_text = parse_mrp_value(line.text)
    rep_span = line.spans[0]

    if not has_currency or got_val is None:
        return [
            RuleFinding(
                error_type="MRP_FORMAT_INVALID",
                rule_ids=["R1.3"],
                message=f"MRP format invalid: extracted '{line.text}' (normalized '{norm_text}'); expected 'MRP Rs X' or 'MRP ₹X'",
                extracted_value=line.text,
                expected_value=expected_str,
                evidence=make_evidence(rep_span),
                confidence=line.min_confidence,
                review_status="FAIL",
                span_key="mrp",
                root_cause="mrp",
            )
        ]

    if got_val != expected_val:
        got_clean = format_number_clean(got_val)
        exp_clean = format_number_clean(expected_val)
        return [
            RuleFinding(
                error_type="MRP_MISMATCH",
                rule_ids=["R1.3"],
                message=f"MRP mismatch: extracted Rs {got_clean} ('{line.text}') vs master Rs {exp_clean}",
                extracted_value=f"MRP Rs {got_clean}",
                expected_value=expected_str,
                evidence=make_evidence(rep_span),
                confidence=line.min_confidence,
                review_status="FAIL",
                span_key="mrp",
                root_cause="mrp",
            )
        ]

    return []


def check_r1_4_inclusive_taxes(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.4: 'Inclusive of all taxes' next to MRP.

    MUST run completely independently of R2.1 — an unmeasurable or tiny MRP font
    must NEVER suppress MISSING_INCLUSIVE_OF_TAXES.
    """
    mrp_lines = _find_mrp_lines(extraction)
    all_lines = _lines_for(extraction)
    tax_lines = [ln for ln in all_lines if "inclusive of all taxes" in ln.text.lower()]

    if tax_lines:
        # If MRP line exists, verify proximity (same line or within ~60px vertically on same panel).
        if not mrp_lines:
            return []
        mrp_ln = mrp_lines[0]
        if any(
            tl.panel == mrp_ln.panel and abs(tl.y_center - mrp_ln.y_center) <= 60.0
            for tl in tax_lines
        ):
            return []

    rep_span = mrp_lines[0].spans[0] if mrp_lines else None
    return [
        RuleFinding(
            error_type="MISSING_INCLUSIVE_OF_TAXES",
            rule_ids=["R1.4"],
            message="Missing 'Inclusive of all taxes' next to MRP",
            extracted_value=mrp_lines[0].text if mrp_lines else None,
            expected_value="Inclusive of all taxes",
            evidence=make_evidence(rep_span, panel="back"),
            confidence=mrp_lines[0].min_confidence if mrp_lines else None,
            review_status="FAIL",
            span_key="inclusive_of_taxes",
            root_cause="inclusive_of_taxes",
        )
    ]


def check_r1_5_batch_number(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.5: Batch number labelled 'Batch No.' with non-empty code."""
    for line in _lines_for(extraction, "back") + _lines_for(extraction, "unknown"):
        match = _BATCH_LABEL_RE.search(line.text)
        if match and match.group(1):
            return []
    return [
        RuleFinding(
            error_type="MISSING_BATCH_NUMBER",
            rule_ids=["R1.5"],
            message="Batch number declaration ('Batch No.') missing",
            extracted_value=None,
            expected_value="Batch No. <code >",
            evidence=make_evidence(None, panel="back"),
            review_status="FAIL",
            span_key="batch_number",
            root_cause="batch_number",
        )
    ]


def check_r1_6_mfg_date(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.6: Manufacturing date with month and year."""
    for line in _lines_for(extraction, "back") + _lines_for(extraction, "unknown"):
        match = _MFG_DATE_LABEL_RE.search(line.text)
        if match:
            rest = match.group(1) or ""
            if _MONTH_YEAR_RE.search(rest):
                return []
            return [
                RuleFinding(
                    error_type="MFG_DATE_INCOMPLETE",
                    rule_ids=["R1.6"],
                    message=f"Manufacturing date missing valid month/year: '{line.text}'",
                    extracted_value=line.text,
                    expected_value="MM/YYYY or MMM YYYY",
                    evidence=make_evidence(line.spans[0]),
                    confidence=line.min_confidence,
                    review_status="FAIL",
                    span_key="mfg_date",
                    root_cause="mfg_date",
                )
            ]
    return [
        RuleFinding(
            error_type="MISSING_MFG_DATE",
            rule_ids=["R1.6"],
            message="Manufacturing date declaration missing",
            extracted_value=None,
            expected_value="Mfg. Date: MM/YYYY",
            evidence=make_evidence(None, panel="back"),
            review_status="FAIL",
            span_key="mfg_date",
            root_cause="mfg_date",
        )
    ]


def check_r1_7_expiry(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.7: 'Use before' or 'Expiry' with month and year."""
    for line in _lines_for(extraction, "back") + _lines_for(extraction, "unknown"):
        match = _EXPIRY_LABEL_RE.search(line.text)
        if match:
            rest = match.group(1) or ""
            if _MONTH_YEAR_RE.search(rest):
                return []
            return [
                RuleFinding(
                    error_type="EXPIRY_DATE_INCOMPLETE",
                    rule_ids=["R1.7"],
                    message=f"Expiry/Use before date missing valid month/year: '{line.text}'",
                    extracted_value=line.text,
                    expected_value="MM/YYYY or MMM YYYY",
                    evidence=make_evidence(line.spans[0]),
                    confidence=line.min_confidence,
                    review_status="FAIL",
                    span_key="expiry_date",
                    root_cause="expiry_date",
                )
            ]
    return [
        RuleFinding(
            error_type="MISSING_EXPIRY",
            rule_ids=["R1.7"],
            message="Expiry / 'Use before' declaration missing",
            extracted_value=None,
            expected_value="Use before: MM/YYYY",
            evidence=make_evidence(None, panel="back"),
            review_status="FAIL",
            span_key="expiry_date",
            root_cause="expiry_date",
        )
    ]


def check_r1_8_manufacturer(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.8: Manufacturer name, full address, and 6-digit PIN code ('Marketed by' alone does NOT pass)."""
    lines = _lines_for(extraction, "back") + _lines_for(extraction, "unknown")
    mfg_idx: int | None = None
    mfg_text = ""

    for idx, line in enumerate(lines):
        match = _MFG_BY_RE.search(line.text)
        if match:
            mfg_idx = idx
            mfg_text = match.group(1) or ""
            # Append immediately following continuation line(s) (e.g. state name) if not a new declaration.
            for j in range(idx + 1, min(idx + 3, len(lines))):
                nxt = lines[j].text
                if re.search(r"\b(?:mfg\.?\s*lic|lic\.?\s*no|marketed by|customer care|net qty|mrp|batch)\b", nxt, re.IGNORECASE):
                    break
                mfg_text = collapse_ws(f"{mfg_text} {nxt}")
            break

    if mfg_idx is None:
        return [
            RuleFinding(
                error_type="MISSING_MANUFACTURER_NAME",
                rule_ids=["R1.8"],
                message="Manufacturer name ('Manufactured by') missing",
                extracted_value=None,
                expected_value="Manufactured by: <name>, <address>, <6-digit PIN>",
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="manufacturer_name",
                root_cause="manufacturer_name",
            ),
            RuleFinding(
                error_type="MISSING_MANUFACTURER_ADDRESS",
                rule_ids=["R1.8"],
                message="Manufacturer address and PIN code missing",
                extracted_value=None,
                expected_value="<full address>, <6-digit PIN>",
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="manufacturer_address",
                root_cause="manufacturer_address",
            ),
        ]

    rep_span = lines[mfg_idx].spans[0]
    findings: list[RuleFinding] = []
    if not mfg_text.strip():
        findings.append(
            RuleFinding(
                error_type="MISSING_MANUFACTURER_NAME",
                rule_ids=["R1.8"],
                message="Manufacturer name is empty after 'Manufactured by:'",
                extracted_value=lines[mfg_idx].text,
                expected_value="Manufacturer name",
                evidence=make_evidence(rep_span),
                confidence=lines[mfg_idx].min_confidence,
                review_status="FAIL",
                span_key="manufacturer_name",
                root_cause="manufacturer_name",
            )
        )
        return findings

    if len(mfg_text) < 20 or "," not in mfg_text:
        findings.append(
            RuleFinding(
                error_type="MISSING_MANUFACTURER_ADDRESS",
                rule_ids=["R1.8"],
                message=f"Manufacturer full address missing or incomplete: '{mfg_text}'",
                extracted_value=mfg_text,
                expected_value="Full street address + city/state + 6-digit PIN",
                evidence=make_evidence(rep_span),
                confidence=lines[mfg_idx].min_confidence,
                review_status="FAIL",
                span_key="manufacturer_address",
                root_cause="manufacturer_address",
            )
        )

    pin6 = _PIN_6_RE.search(mfg_text)
    if not pin6:
        bad_pin = _PIN_RE.search(mfg_text)
        if bad_pin:
            findings.append(
                RuleFinding(
                    error_type="PIN_CODE_INVALID",
                    rule_ids=["R1.8"],
                    message=f"Manufacturer PIN code invalid: '{bad_pin.group(1)}' (expected 6 digits)",
                    extracted_value=bad_pin.group(1),
                    expected_value="6-digit PIN code",
                    evidence=make_evidence(rep_span),
                    confidence=lines[mfg_idx].min_confidence,
                    review_status="FAIL",
                    span_key="manufacturer_pin",
                    root_cause="manufacturer_pin",
                )
            )
        else:
            findings.append(
                RuleFinding(
                    error_type="MISSING_PIN_CODE",
                    rule_ids=["R1.8"],
                    message=f"Manufacturer 6-digit PIN code missing in '{mfg_text}'",
                    extracted_value=mfg_text,
                    expected_value="6-digit PIN code",
                    evidence=make_evidence(rep_span),
                    confidence=lines[mfg_idx].min_confidence,
                    review_status="FAIL",
                    span_key="manufacturer_pin",
                    root_cause="manufacturer_pin",
                )
            )
    return findings


def check_r1_9_licence_number(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.9: Manufacturing licence number must be present."""
    for line in _lines_for(extraction, "back") + _lines_for(extraction, "unknown"):
        match = _LICENCE_RE.search(line.text)
        if match and match.group(1):
            return []
    return [
        RuleFinding(
            error_type="MISSING_LICENCE_NUMBER",
            rule_ids=["R1.9"],
            message="Manufacturing licence number ('Mfg. Lic. No.') missing",
            extracted_value=None,
            expected_value="Mfg. Lic. No.: <code>",
            evidence=make_evidence(None, panel="back"),
            review_status="FAIL",
            span_key="licence_number",
            root_cause="licence_number",
        )
    ]


def check_r1_10_customer_care(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.10: Customer care details (email or phone, preferably both)."""
    for line in _lines_for(extraction, "back") + _lines_for(extraction, "unknown"):
        match = _CUSTOMER_CARE_RE.search(line.text)
        if match:
            rest = match.group(1) or ""
            if _EMAIL_RE.search(rest) or _PHONE_RE.search(rest):
                return []
    return [
        RuleFinding(
            error_type="MISSING_CUSTOMER_CARE",
            rule_ids=["R1.10"],
            message="Customer care email or phone number missing",
            extracted_value=None,
            expected_value="Customer care: <email> | <phone>",
            evidence=make_evidence(None, panel="back"),
            review_status="FAIL",
            span_key="customer_care",
            root_cause="customer_care",
        )
    ]


def get_ingredient_body_lines(extraction: ExtractionResult) -> tuple[TextLine | None, list[TextLine]]:
    """Shared helper exposing the INGREDIENTS section heading and body lines."""
    back_lines = _lines_for(extraction, "back")
    return _find_section_body(back_lines, {"INGREDIENTS", "FULL INGREDIENTS"})


def check_r1_11_ingredients(extraction: ExtractionResult, product: ProductRecord) -> list[RuleFinding]:
    """R1.11: Every master ingredient present, in exact order, no duplicates (no autocorrect)."""
    heading, body_lines = get_ingredient_body_lines(extraction)
    expected = [collapse_ws(i) for i in product.ingredients_in_order if collapse_ws(i)]
    expected_lower = [i.lower() for i in expected]

    if heading is None or not body_lines:
        return [
            RuleFinding(
                error_type="MISSING_INGREDIENT",
                rule_ids=["R1.11"],
                message=f"Ingredients section missing or empty; expected {len(expected)} ingredients",
                extracted_value=None,
                expected_value="; ".join(expected),
                evidence=make_evidence(heading.spans[0] if heading else None, panel="back"),
                review_status="FAIL",
                span_key="ingredients_section",
                root_cause="ingredients_section",
            )
        ]

    raw_list_text = collapse_ws(" ".join(ln.text for ln in body_lines))
    extracted = split_ingredients(raw_list_text)
    extracted_lower = [i.lower() for i in extracted]
    rep_span = body_lines[0].spans[0]
    min_conf = min(ln.min_confidence for ln in body_lines)

    findings: list[RuleFinding] = []

    # 1. Duplicate ingredients
    counts = Counter(extracted_lower)
    for item_lower, cnt in counts.items():
        if cnt > 1:
            disp = next(x for x in extracted if x.lower() == item_lower)
            findings.append(
                RuleFinding(
                    error_type="DUPLICATE_INGREDIENT",
                    rule_ids=["R1.11"],
                    message=f"Duplicate ingredient '{disp}' appears {cnt} times",
                    extracted_value=disp,
                    expected_value="1 occurrence",
                    evidence=make_evidence(rep_span),
                    confidence=min_conf,
                    review_status="FAIL",
                    span_key=f"dup_ing:{item_lower}",
                    root_cause=f"duplicate_ingredient:{item_lower}",
                )
            )

    # 2. Missing vs misspelled ingredients (no autocorrect: typos remain flagged!)
    extracted_set = set(extracted_lower)
    unmatched_extracted = [x for x in extracted if x.lower() not in set(expected_lower)]

    for exp_item in expected:
        exp_l = exp_item.lower()
        if exp_l not in extracted_set:
            # Check if an unmatched extracted token is a close typo for this expected ingredient.
            typo_match: str | None = None
            best_ratio = 0.0
            for ext_item in unmatched_extracted:
                ratio = SequenceMatcher(None, exp_l, ext_item.lower()).ratio()
                if ratio >= 0.78 and ratio > best_ratio:
                    best_ratio = ratio
                    typo_match = ext_item
            if typo_match is not None:
                unmatched_extracted.remove(typo_match)
                findings.append(
                    RuleFinding(
                        error_type="SPELLING_ERROR",
                        rule_ids=["R1.11", "R2.2"],
                        message=f"Ingredient spelling error: extracted '{typo_match}' vs master '{exp_item}'",
                        extracted_value=typo_match,
                        expected_value=exp_item,
                        evidence=make_evidence(rep_span),
                        confidence=min_conf,
                        review_status="FAIL",
                        span_key=f"ing_typo:{typo_match.lower()}",
                        root_cause=f"ingredient_spelling:{exp_l}",
                    )
                )
            else:
                findings.append(
                    RuleFinding(
                        error_type="MISSING_INGREDIENT",
                        rule_ids=["R1.11"],
                        message=f"Missing ingredient '{exp_item}' from ingredient list",
                        extracted_value=raw_list_text,
                        expected_value=exp_item,
                        evidence=make_evidence(rep_span),
                        confidence=min_conf,
                        review_status="FAIL",
                        span_key=f"missing_ing:{exp_l}",
                        root_cause=f"missing_ingredient:{exp_l}",
                    )
                )

    # 3. Order mismatch among ingredients that matched cleanly
    common_exp = [e for e in expected_lower if e in extracted_set]
    common_ext = [x for x in extracted_lower if x in set(expected_lower)]
    # Deduplicate preserving first occurrence for order check.
    seen_ext: set[str] = set()
    common_ext_unique = [x for x in common_ext if not (x in seen_ext or seen_ext.add(x))]
    if common_exp and common_ext_unique != common_exp:
        findings.append(
            RuleFinding(
                error_type="INGREDIENT_ORDER_MISMATCH",
                rule_ids=["R1.11"],
                message=(
                    f"Ingredient order mismatch: extracted [{', '.join(common_ext_unique)}] "
                    f"vs master [{', '.join(common_exp)}]"
                ),
                extracted_value="; ".join(extracted),
                expected_value="; ".join(expected),
                evidence=make_evidence(rep_span),
                confidence=min_conf,
                review_status="FAIL",
                span_key="ingredient_order",
                root_cause="ingredient_order",
            )
        )

    return findings


def check_r1_12_directions_cautions(extraction: ExtractionResult) -> list[RuleFinding]:
    """R1.12: Directions for use and cautions must both be present."""
    back_lines = _lines_for(extraction, "back")
    findings: list[RuleFinding] = []

    dir_head, dir_body = _find_section_body(back_lines, {"DIRECTIONS", "DIRECTIONS FOR USE", "HOW TO USE"})
    if dir_head is None or not dir_body:
        findings.append(
            RuleFinding(
                error_type="MISSING_DIRECTIONS",
                rule_ids=["R1.12"],
                message="Directions for use section missing or empty",
                extracted_value=None,
                expected_value="DIRECTIONS section with usage instructions",
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="directions_section",
                root_cause="directions_section",
            )
        )

    cau_head, cau_body = _find_section_body(back_lines, {"CAUTION", "CAUTIONS", "WARNING", "WARNINGS"})
    if cau_head is None or not cau_body:
        findings.append(
            RuleFinding(
                error_type="MISSING_CAUTIONS",
                rule_ids=["R1.12"],
                message="Cautions/warnings section missing or empty",
                extracted_value=None,
                expected_value="CAUTION section with safety warnings",
                evidence=make_evidence(None, panel="back"),
                review_status="FAIL",
                span_key="cautions_section",
                root_cause="cautions_section",
            )
        )

    return findings
