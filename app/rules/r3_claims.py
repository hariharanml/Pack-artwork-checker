"""Claims rules R3.1–R3.3 (pure deterministic functions, no LLM)."""

from __future__ import annotations

import re

from app.extraction.models import ExtractedSpan, ExtractionResult
from app.rules.lexicons import BANNED_ABSOLUTE_TERMS, BANNED_MEDICAL_TERMS
from app.rules.models import ProductRecord, RuleFinding, make_evidence
from app.rules.normalizer import normalize_claim_text, strip_bullet

_NET_QTY_ONLY_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:ml|l|g|kg|oz|mg)$", re.IGNORECASE)
_PANEL_TAG_RE = re.compile(r"\b(?:front|back)\b", re.IGNORECASE)


def _term_pattern(term: str) -> re.Pattern[str]:
    if term.endswith("%"):
        return re.compile(rf"(?<!\w){re.escape(term)}", re.IGNORECASE)
    return re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)


def _extract_front_claim_spans(extraction: ExtractionResult, product: ProductRecord) -> list[ExtractedSpan]:
    """Identify claim lines on the front panel, excluding brand, header tags, title, variant, and net qty."""
    front_spans = [s for s in extraction.spans if s.panel == "front" and s.text.strip()]
    if not front_spans:
        return []

    front_spans.sort(key=lambda s: (s.bbox[1], s.bbox[0]))
    sized = [s for s in front_spans if s.height_px is not None]
    max_h = max((s.height_px for s in sized if s.height_px is not None), default=0.0)

    prod_name_norm = normalize_claim_text(product.product_name)
    variant_norm = normalize_claim_text(product.variant)
    prod_tokens = set(re.findall(r"[a-z0-9%]+", prod_name_norm))

    claims: list[ExtractedSpan] = []
    for span in front_spans:
        raw = strip_bullet(span.text)
        norm = normalize_claim_text(raw)
        if not norm or len(norm) < 4:
            continue
        # Exclude explicit panel tags like "<label> - FRONT" and brand wordmark.
        if _PANEL_TAG_RE.search(raw) and len(raw) <= 24:
            continue
        if norm == "pilgrim":
            continue
        # Exclude standalone net quantity at bottom of front panel.
        if _NET_QTY_ONLY_RE.fullmatch(norm):
            continue
        # Exclude large display product title spans.
        if max_h > 0 and span.height_px is not None and span.height_px >= max_h * 0.72:
            continue
        # Exclude exact product name or variant lines.
        if norm == prod_name_norm or (variant_norm and norm == variant_norm):
            continue
        # Exclude wrapped title fragment (e.g. "Serum", "Oil") that only contains product name tokens.
        span_tokens = set(re.findall(r"[a-z0-9%]+", norm))
        if span_tokens and span_tokens.issubset(prod_tokens) and len(span_tokens) <= 2:
            continue
        # Exclude "with <ingredient>" subtitle lines matching variant.
        if norm.startswith("with ") and variant_norm and norm in variant_norm:
            continue
        claims.append(span)

    return claims


def _find_banned_hits(claim_norm: str, terms: tuple[str, ...], approved_joined: str) -> list[str]:
    """Return deduplicated matched banned terms, skipping any verbatim present in approved_claims."""
    matched: list[str] = []
    for term in terms:
        pat = _term_pattern(term)
        if not pat.search(claim_norm):
            continue
        # Skip if this exact term is permitted verbatim inside the product's approved_claims.
        if pat.search(approved_joined):
            continue
        # Avoid double-counting substrings like "cure" when "cures" already matched.
        if any(term.lower() in existing.lower() and term.lower() != existing.lower() for existing in matched):
            continue
        matched.append(term)
    return matched


def _token_overlap(a: str, b: str) -> float:
    ta = set(re.findall(r"[a-z0-9]+", a))
    tb = set(re.findall(r"[a-z0-9]+", b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def check_r3_claims(extraction: ExtractionResult, product: ProductRecord) -> list[RuleFinding]:
    """R3.1–R3.3: Check claims against approved_claims and banned medical/absolute lexicons.

    Dedupe contract enforced directly at emission:
    - One finding per banned claim phrase (all matched tokens cited in detail/evidence).
    - Unapproved claim (R3.1) merges into BANNED_MEDICAL_CLAIM ([R3.1, R3.2]) or
      BANNED_ABSOLUTE_CLAIM ([R3.1, R3.3]) when on the same claim phrase.
    - Non-banned paraphrase with high token overlap -> UNAPPROVED_CLAIM with
      REVIEW_REQUIRED / REQUIRES_HUMAN_LEGAL_REVIEW advisory.
    """
    approved_norm = [normalize_claim_text(c) for c in product.approved_claims if normalize_claim_text(c)]
    approved_joined = " ; ".join(approved_norm)
    approved_set = set(approved_norm)

    findings: list[RuleFinding] = []
    claim_spans = _extract_front_claim_spans(extraction, product)

    for span in claim_spans:
        claim_raw = strip_bullet(span.text)
        claim_norm = normalize_claim_text(claim_raw)
        if claim_norm in approved_set:
            continue

        is_unapproved = True
        medical_hits = _find_banned_hits(claim_norm, BANNED_MEDICAL_TERMS, approved_joined)
        absolute_hits = _find_banned_hits(claim_norm, BANNED_ABSOLUTE_TERMS, approved_joined)

        if medical_hits:
            rule_ids = ["R3.1", "R3.2"] if is_unapproved else ["R3.2"]
            tokens_str = ", ".join(f"'{t}'" for t in medical_hits)
            findings.append(
                RuleFinding(
                    error_type="BANNED_MEDICAL_CLAIM",
                    rule_ids=rule_ids,
                    message=f"Claim '{claim_raw}' contains banned medical term(s) {tokens_str} and is not in approved_claims",
                    extracted_value=claim_raw,
                    expected_value="; ".join(product.approved_claims),
                    evidence=make_evidence(span, panel="front", extra={"matched_tokens": medical_hits}),
                    confidence=span.confidence,
                    review_status="FAIL",
                    span_key=f"claim:{claim_norm}",
                    root_cause=f"banned_medical:{claim_norm}",
                )
            )

        if absolute_hits:
            rule_ids = ["R3.1", "R3.3"] if is_unapproved else ["R3.3"]
            tokens_str = ", ".join(f"'{t}'" for t in absolute_hits)
            findings.append(
                RuleFinding(
                    error_type="BANNED_ABSOLUTE_CLAIM",
                    rule_ids=rule_ids,
                    message=f"Claim '{claim_raw}' contains banned absolute/guarantee term(s) {tokens_str} and is not in approved_claims",
                    extracted_value=claim_raw,
                    expected_value="; ".join(product.approved_claims),
                    evidence=make_evidence(span, panel="front", extra={"matched_tokens": absolute_hits}),
                    confidence=span.confidence,
                    review_status="FAIL",
                    span_key=f"claim:{claim_norm}",
                    root_cause=f"banned_absolute:{claim_norm}",
                )
            )

        if not medical_hits and not absolute_hits:
            # Advisory semantic equivalence check (deterministic token overlap only — NO LLM).
            best_overlap = max((_token_overlap(claim_norm, a) for a in approved_norm), default=0.0)
            if best_overlap >= 0.45:
                findings.append(
                    RuleFinding(
                        error_type="UNAPPROVED_CLAIM",
                        rule_ids=["R3.1"],
                        message=(
                            f"Claim '{claim_raw}' is not an exact match in approved_claims "
                            f"(closest token overlap={best_overlap:.2f}); REQUIRES_HUMAN_LEGAL_REVIEW"
                        ),
                        extracted_value=claim_raw,
                        expected_value="; ".join(product.approved_claims),
                        evidence=make_evidence(
                            span,
                            panel="front",
                            extra={"advisory": "REQUIRES_HUMAN_LEGAL_REVIEW", "token_overlap": round(best_overlap, 3)},
                        ),
                        confidence=span.confidence,
                        review_status="REVIEW_REQUIRED",
                        span_key=f"claim:{claim_norm}",
                        root_cause=f"unapproved_claim:{claim_norm}",
                    )
                )
            else:
                findings.append(
                    RuleFinding(
                        error_type="UNAPPROVED_CLAIM",
                        rule_ids=["R3.1"],
                        message=f"Unapproved claim '{claim_raw}' is not listed in approved_claims",
                        extracted_value=claim_raw,
                        expected_value="; ".join(product.approved_claims),
                        evidence=make_evidence(span, panel="front"),
                        confidence=span.confidence,
                        review_status="FAIL",
                        span_key=f"claim:{claim_norm}",
                        root_cause=f"unapproved_claim:{claim_norm}",
                    )
                )

    return findings
