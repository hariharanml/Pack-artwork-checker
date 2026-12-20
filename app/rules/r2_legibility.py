"""Legibility & spelling rules R2.1–R2.2 (pure deterministic functions)."""

from __future__ import annotations

from difflib import SequenceMatcher

from app.extraction.models import ExtractionResult
from app.rules.lexicons import CANONICAL_HEADINGS
from app.rules.models import RuleFinding, make_evidence
from app.rules.normalizer import group_panel_lines, is_net_qty_labeled, normalize_heading
from app.rules.r1_mandatory import get_ingredient_body_lines

DEFAULT_CONF_THRESHOLD = 0.70


def _min_ingredient_heights(extraction: ExtractionResult, conf_threshold: float) -> tuple[float | None, float | None]:
    """Return (min_full_height_px, min_cap_height_px) of reliable ingredient list spans."""
    _, body_lines = get_ingredient_body_lines(extraction)
    full_heights: list[float] = []
    cap_heights: list[float] = []
    for line in body_lines:
        for span in line.spans:
            if span.height_px is not None and span.confidence >= conf_threshold:
                full_heights.append(span.height_px)
                if span.cap_height_px is not None:
                    cap_heights.append(span.cap_height_px)
    min_full = min(full_heights) if full_heights else None
    min_cap = min(cap_heights) if cap_heights else None
    return min_full, min_cap


def _has_descender(text: str) -> bool:
    return any(ch in "gjpqy" for ch in (text or ""))


def check_r2_1_font_size(
    extraction: ExtractionResult,
    *,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> list[RuleFinding]:
    """R2.1: MRP and Net Qty text height must be >= ingredient list text height.

    Strict ratio >= 1.0 with NO rounding tolerance:
    - ratio >= 1.0 with reliable conf -> PASS (no finding emitted)
    - ratio < 1.0 with reliable conf  -> MRP_TEXT_TOO_SMALL / NET_QTY_TEXT_TOO_SMALL
    - missing/unmeasurable height or low conf -> FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED

    When both cap_height_px metrics are available and the target string lacks
    descenders (e.g. "MRP Rs 649.00"), compares cap-height against cap-height so
    descenders in the ingredient list do not create false failures.
    """
    findings: list[RuleFinding] = []
    ing_min_full, ing_min_cap = _min_ingredient_heights(extraction, conf_threshold)
    back_lines = group_panel_lines(extraction.spans, "back")

    mrp_lines = [ln for ln in back_lines if "mrp" in ln.text.lower()]
    net_qty_lines = [ln for ln in back_lines if is_net_qty_labeled(ln.text)]

    def _evaluate_target(label: str, error_too_small: str, lines: list, span_key: str) -> None:
        if not lines:
            return  # Absence is reported by R1.2 / R1.3, not R2.1.
        target_line = lines[0]
        rep_span = next(
            (s for s in target_line.spans if label.lower().split()[0] in s.text.lower()),
            target_line.spans[0],
        )

        # Use cap-height comparison when target has no descenders and cap heights exist.
        use_cap = (
            not _has_descender(rep_span.text)
            and rep_span.cap_height_px is not None
            and ing_min_cap is not None
        )
        target_h = rep_span.cap_height_px if use_cap else rep_span.height_px
        ing_ref_h = ing_min_cap if use_cap else ing_min_full
        target_conf = rep_span.confidence

        if ing_ref_h is None or ing_ref_h <= 0 or target_h is None or target_conf < conf_threshold:
            findings.append(
                RuleFinding(
                    error_type="FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED",
                    rule_ids=["R2.1"],
                    message=(
                        f"{label} text height could not be reliably measured against ingredient text "
                        f"(target_h={target_h}, ing_min_h={ing_ref_h}, conf={target_conf:.2f}); manual review required"
                    ),
                    extracted_value=rep_span.text,
                    expected_value=f">= ingredient height ({round(ing_ref_h, 2) if ing_ref_h else 'unknown'} px)",
                    evidence=make_evidence(
                        rep_span,
                        extra={"ing_min_height_px": round(ing_ref_h, 2) if ing_ref_h is not None else None},
                    ),
                    confidence=target_conf,
                    review_status="REVIEW_REQUIRED",
                    span_key=span_key,
                    root_cause=f"font_size:{label.lower()}",
                )
            )
            return

        ratio = target_h / ing_ref_h
        if ratio < 1.0:
            findings.append(
                RuleFinding(
                    error_type=error_too_small,
                    rule_ids=["R2.1"],
                    message=(
                        f"{label} text height ({target_h:.2f} px) is smaller than ingredient text height "
                        f"({ing_ref_h:.2f} px), ratio={ratio:.2f} < 1.0"
                    ),
                    extracted_value=f"{target_h:.2f} px ({rep_span.text})",
                    expected_value=f">= {ing_ref_h:.2f} px",
                    evidence=make_evidence(
                        rep_span,
                        extra={
                            "target_height_px": round(target_h, 2),
                            "ing_min_height_px": round(ing_ref_h, 2),
                            "ratio": round(ratio, 4),
                            "metric": "cap_height_px" if use_cap else "height_px",
                        },
                    ),
                    confidence=target_conf,
                    review_status="FAIL",
                    span_key=span_key,
                    root_cause=f"font_size:{label.lower()}",
                )
            )

    _evaluate_target("MRP", "MRP_TEXT_TOO_SMALL", mrp_lines, "font_size:mrp")
    _evaluate_target("Net Qty", "NET_QTY_TEXT_TOO_SMALL", net_qty_lines, "font_size:net_qty")
    return findings


def check_r2_2_spelling_headings(extraction: ExtractionResult) -> list[RuleFinding]:
    """R2.2: Check spelling of section headings (e.g. 'DIRECTONS' -> 'DIRECTIONS').

    Product-name typos and ingredient typos are emitted with merged rule_ids
    ["R1.1", "R2.2"] and ["R1.11", "R2.2"] in r1_mandatory.py.
    """
    findings: list[RuleFinding] = []
    back_lines = group_panel_lines(extraction.spans, "back")

    for line in back_lines:
        raw_norm = normalize_heading(line.text)
        # Only inspect short uppercase-style heading candidates (skip body sentences).
        if not raw_norm or len(raw_norm) > 22 or len(raw_norm.split()) > 3:
            continue
        if raw_norm in CANONICAL_HEADINGS:
            continue
        # Skip known back-panel metadata lines and header tags.
        if "back" in raw_norm.lower() or "mrp" in raw_norm.lower() or "batch" in raw_norm.lower():
            continue

        best_target: str | None = None
        best_ratio = 0.0
        for canonical in CANONICAL_HEADINGS:
            ratio = SequenceMatcher(None, raw_norm, canonical).ratio()
            if ratio >= 0.78 and ratio > best_ratio:
                best_ratio = ratio
                best_target = canonical

        if best_target is not None:
            rep_span = line.spans[0]
            findings.append(
                RuleFinding(
                    error_type="SPELLING_ERROR",
                    rule_ids=["R2.2"],
                    message=f"Section heading spelling error: extracted '{line.text}' vs expected '{best_target}'",
                    extracted_value=line.text,
                    expected_value=best_target,
                    evidence=make_evidence(rep_span, panel="back"),
                    confidence=line.min_confidence,
                    review_status="FAIL",
                    span_key=f"heading_typo:{raw_norm.lower()}",
                    root_cause=f"heading_spelling:{best_target.lower()}",
                )
            )

    return findings
