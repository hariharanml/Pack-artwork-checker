"""Pure data models for the deterministic rule engine (no DB/UI/LLM dependencies)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.extraction.models import ExtractedSpan


@dataclass(frozen=True)
class ProductRecord:
    """In-memory representation of a product_master.csv row."""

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
class RuleFinding:
    """Single rule finding conforming to the locked finding schema."""

    error_type: str
    rule_ids: list[str]
    message: str  # Human-readable evidence body WITHOUT the rule-ID prefix
    extracted_value: str | None = None
    expected_value: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    review_status: str = "FAIL"  # "PASS" | "FAIL" | "REVIEW_REQUIRED"
    artwork_version_id: str | None = None
    # Internal metadata used only by dedupe.py (never emitted in CSV).
    span_key: str = ""
    root_cause: str = ""
    detail: str = ""
    dedupe_key: str = ""

    def __post_init__(self) -> None:
        self.rule_ids = sorted(set(self.rule_ids), key=_rule_sort_key)
        if not self.detail:
            self.detail = format_detail(self.rule_ids, self.message)
        if not self.dedupe_key:
            self.dedupe_key = self.compute_dedupe_key()

    def compute_dedupe_key(self) -> str:
        panel = str(self.evidence.get("panel") or "")
        raw = f"{panel}|{self.span_key or self.extracted_value or ''}|{self.root_cause or self.error_type}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "artwork_version_id": self.artwork_version_id,
            "error_type": self.error_type,
            "rule_ids": list(self.rule_ids),
            "detail": self.detail,
            "extracted_value": self.extracted_value,
            "expected_value": self.expected_value,
            "evidence": dict(self.evidence),
            "confidence": round(self.confidence, 4) if self.confidence is not None else None,
            "review_status": self.review_status,
            "dedupe_key": self.dedupe_key,
        }


@dataclass
class ValidationOutput:
    """Output of evaluating one ExtractionResult against product master."""

    findings: list[RuleFinding] = field(default_factory=list)
    matched_product_code: str | None = None
    match_status: str = "matched"  # "matched" | "ambiguous" | "unmatched"
    panels_evaluated: list[str] = field(default_factory=list)

    @property
    def actionable_findings(self) -> list[RuleFinding]:
        return [f for f in self.findings if f.review_status != "PASS"]


def _rule_sort_key(rule_id: str) -> tuple[int, int]:
    """Sort 'R1.2' before 'R1.10' and 'R2.1' before 'R3.1'."""
    parts = rule_id.lstrip("Rr").split(".")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return int(parts[0]), int(parts[1])
    return (999, 999)


def format_detail(rule_ids: list[str], message: str) -> str:
    """Format canonical finding detail string citing all rule IDs."""
    ordered = sorted(set(rule_ids), key=_rule_sort_key)
    tag = ", ".join(ordered)
    return f"[{tag}] {message}" if tag else message


def make_evidence(
    span: ExtractedSpan | None,
    *,
    panel: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build standard evidence payload from an ExtractedSpan (or panel-level absence)."""
    ev: dict[str, Any] = {
        "panel": span.panel if span is not None else (panel or "unknown"),
        "bbox": [round(float(v), 2) for v in span.bbox] if span is not None else None,
        "span_text": span.text if span is not None else None,
        "height_px": round(float(span.height_px), 2) if (span is not None and span.height_px is not None) else None,
        "confidence": round(float(span.confidence), 4) if span is not None else None,
        "source": span.source if span is not None else None,
    }
    if extra:
        ev.update(extra)
    return ev
