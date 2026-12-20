"""Deterministic rule engine orchestrator (R1.1–R1.12, R2.1–R2.2, R3.1–R3.3).

Pure function API: zero DB, zero UI, zero network, zero LLM, zero artwork IDs.
"""

from __future__ import annotations

from app.extraction.models import ExtractionResult
from app.rules.dedupe import deduplicate_findings
from app.rules.matcher import match_product
from app.rules.models import ProductRecord, RuleFinding, ValidationOutput, make_evidence
from app.rules.r1_mandatory import (
    check_r1_1_product_name,
    check_r1_2_net_quantity,
    check_r1_3_mrp,
    check_r1_4_inclusive_taxes,
    check_r1_5_batch_number,
    check_r1_6_mfg_date,
    check_r1_7_expiry,
    check_r1_8_manufacturer,
    check_r1_9_licence_number,
    check_r1_10_customer_care,
    check_r1_11_ingredients,
    check_r1_12_directions_cautions,
)
from app.rules.r2_legibility import (
    DEFAULT_CONF_THRESHOLD,
    check_r2_1_font_size,
    check_r2_2_spelling_headings,
)
from app.rules.r3_claims import check_r3_claims


def evaluate_artwork(
    extraction: ExtractionResult,
    *,
    product: ProductRecord | None = None,
    products: list[ProductRecord] | None = None,
    artwork_version_id: str | None = None,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> ValidationOutput:
    """Evaluate extracted artwork text/layout deterministically against master data and rules."""
    panels = list(extraction.panels_detected)
    findings: list[RuleFinding] = []

    # Unreadable/empty extraction -> REVIEW_REQUIRED immediately, never silent PASS.
    if extraction.review_flag == "OCR_UNREADABLE" or not extraction.spans:
        f = RuleFinding(
            error_type="OCR_UNREADABLE",
            rule_ids=["R1.1"],
            message="Extraction quality insufficient or no text detected; manual review required",
            extracted_value=None,
            expected_value="Readable artwork text",
            evidence=make_evidence(None, panel="unknown", extra={"warnings": extraction.warnings}),
            confidence=extraction.overall_ocr_confidence,
            review_status="REVIEW_REQUIRED",
            artwork_version_id=artwork_version_id,
            span_key="ocr_unreadable",
            root_cause="ocr_unreadable",
        )
        return ValidationOutput(
            findings=[f],
            matched_product_code=None,
            match_status="unmatched",
            panels_evaluated=panels,
        )

    has_front = "front" in panels
    has_back = "back" in panels
    is_partial = bool(panels) and (not has_front or not has_back)

    if is_partial:
        missing_panels = [p for p in ("front", "back") if p not in panels]
        findings.append(
            RuleFinding(
                error_type="PARTIAL_PANEL",
                rule_ids=["R1.1"],
                message=(
                    f"Partial panel detected ({', '.join(panels)}); missing {', '.join(missing_panels)} "
                    f"panel(s). Checks for absent panel(s) skipped to avoid false MISSING_* findings."
                ),
                extracted_value=",".join(panels),
                expected_value="front,back",
                evidence=make_evidence(None, panel=panels[0], extra={"panels_detected": panels}),
                confidence=extraction.overall_ocr_confidence,
                review_status="REVIEW_REQUIRED",
                artwork_version_id=artwork_version_id,
                span_key="partial_panel",
                root_cause="partial_panel",
            )
        )

    # Resolve master product if caller did not supply one explicitly.
    match_status = "matched"
    if product is None:
        if products:
            match_res = match_product(extraction, products)
            match_status = match_res.status
            if match_res.product is None:
                err_type = "PRODUCT_MATCH_AMBIGUOUS"
                msg = (
                    f"Unable to unambiguously match artwork to product master "
                    f"(status={match_res.status}, candidates={match_res.candidates}); manual review required"
                )
                findings.append(
                    RuleFinding(
                        error_type=err_type,
                        rule_ids=["R1.1"],
                        message=msg,
                        extracted_value=extraction.full_text("front") or None,
                        expected_value=", ".join(match_res.candidates) if match_res.candidates else "Master SKU",
                        evidence=make_evidence(
                            None,
                            panel="front",
                            extra={"match_status": match_res.status, "candidates": match_res.candidates},
                        ),
                        confidence=extraction.overall_ocr_confidence,
                        review_status="REVIEW_REQUIRED",
                        artwork_version_id=artwork_version_id,
                        span_key="product_match",
                        root_cause="product_match",
                    )
                )
                deduped = deduplicate_findings(findings)
                for f in deduped:
                    f.artwork_version_id = artwork_version_id
                return ValidationOutput(
                    findings=deduped,
                    matched_product_code=None,
                    match_status=match_status,
                    panels_evaluated=panels,
                )
            product = match_res.product
        else:
            match_status = "unmatched"

    # --- Front-panel rules (run when front panel is present, or non-partial) ---
    if (has_front or not is_partial) and product is not None:
        findings.extend(check_r1_1_product_name(extraction, product))
        findings.extend(check_r3_claims(extraction, product))

    # --- Back-panel rules (run when back panel is present, or non-partial) ---
    if has_back or not is_partial:
        if product is not None:
            findings.extend(check_r1_2_net_quantity(extraction, product))
            findings.extend(check_r1_3_mrp(extraction, product))
        # R1.4 MUST always run independently of R2.1!
        findings.extend(check_r1_4_inclusive_taxes(extraction))
        findings.extend(check_r1_5_batch_number(extraction))
        findings.extend(check_r1_6_mfg_date(extraction))
        findings.extend(check_r1_7_expiry(extraction))
        findings.extend(check_r1_8_manufacturer(extraction))
        findings.extend(check_r1_9_licence_number(extraction))
        findings.extend(check_r1_10_customer_care(extraction))
        if product is not None:
            findings.extend(check_r1_11_ingredients(extraction, product))
        findings.extend(check_r1_12_directions_cautions(extraction))
        findings.extend(check_r2_1_font_size(extraction, conf_threshold=conf_threshold))
        findings.extend(check_r2_2_spelling_headings(extraction))

    deduped = deduplicate_findings(findings)
    for finding in deduped:
        finding.artwork_version_id = artwork_version_id

    return ValidationOutput(
        findings=deduped,
        matched_product_code=product.product_code if product is not None else None,
        match_status=match_status,
        panels_evaluated=panels,
    )
