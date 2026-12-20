"""Typed data models for extracted artwork spans and panel metadata."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def normalize_raw_text(text: str) -> str:
    """Apply light whitespace collapse and smart-quote normalization ONLY.

    CRITICAL: Never autocorrect spelling or alter wording. Typos like
    "Niacinamde" or "DIRECTONS" must survive verbatim.
    """
    if not text:
        return ""
    cleaned = (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u00a0", " ")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    return " ".join(cleaned.split())


@dataclass
class ExtractedSpan:
    """Single text span with spatial, typography, and confidence metadata."""

    text: str
    bbox: tuple[float, float, float, float]  # (x0, y0, x1, y1) in original image/page coords
    height_px: float | None  # Glyph height in original px/pt; None when unmeasurable/unreliable
    panel: str  # "front" | "back" | "unknown"
    source: str  # "pymupdf" | "paddleocr" | "paddleocr_box"
    confidence: float  # 1.0 for embedded PDF text layer; [0.0, 1.0] for OCR
    font_name: str | None = None
    in_mrp_box: bool = False
    page_number: int = 1
    cap_height_px: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bbox": [round(float(v), 2) for v in self.bbox],
            "height_px": round(float(self.height_px), 2) if self.height_px is not None else None,
            "cap_height_px": round(float(self.cap_height_px), 2) if self.cap_height_px is not None else None,
            "panel": self.panel,
            "source": self.source,
            "confidence": round(float(self.confidence), 4),
            "font_name": self.font_name,
            "in_mrp_box": self.in_mrp_box,
            "page_number": self.page_number,
        }


@dataclass
class ExtractionResult:
    """Normalized extraction output passed to the deterministic rule engine."""

    spans: list[ExtractedSpan] = field(default_factory=list)
    panels_detected: list[str] = field(default_factory=list)
    overall_ocr_confidence: float | None = None
    extraction_method: str = "paddleocr"  # "pymupdf" | "paddleocr" | "hybrid"
    page_count: int = 1
    mrp_box_bbox: tuple[float, float, float, float] | None = None
    warnings: list[str] = field(default_factory=list)
    review_flag: str | None = None  # e.g. "OCR_UNREADABLE" | "PARTIAL_PANEL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "spans": [s.to_dict() for s in self.spans],
            "panels_detected": list(self.panels_detected),
            "overall_ocr_confidence": (
                round(float(self.overall_ocr_confidence), 4)
                if self.overall_ocr_confidence is not None
                else None
            ),
            "extraction_method": self.extraction_method,
            "page_count": self.page_count,
            "mrp_box_bbox": (
                [round(float(v), 2) for v in self.mrp_box_bbox] if self.mrp_box_bbox is not None else None
            ),
            "warnings": list(self.warnings),
            "review_flag": self.review_flag,
        }

    def full_text(self, panel: str | None = None) -> str:
        """Join extracted spans in panel-grouped reading order, optionally filtered by panel."""
        selected = self.spans if panel is None else [s for s in self.spans if s.panel == panel]
        panel_order = {"front": 0, "back": 1, "unknown": 2}
        ordered = sorted(
            selected,
            key=lambda s: (
                s.page_number,
                panel_order.get(s.panel, 99),
                round(s.bbox[1] / 10.0),
                s.bbox[0],
            ),
        )
        return "\n".join(s.text for s in ordered if s.text)
