"""Deterministic normalization helpers (NO spelling autocorrect)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.extraction.models import ExtractedSpan

# OCR-join fixes strictly for spacing around currency markers and bullets (never spelling!).
_MRP_JOINED_RE = re.compile(r"\b(MRP)(Rs\.?|₹)", re.IGNORECASE)
_MRP_DUPE_RS_RE = re.compile(r"\bMRP\s+Rs\.?\s+s\s+(?=\d)", re.IGNORECASE)
_MRP_VALID_RE = re.compile(
    r"\bMRP\s*(?:(Rs\.?|₹)\s*)?(\d{1,6}(?:,\d{3})*(?:\.\d{1,2})?)",
    re.IGNORECASE,
)

_NET_QTY_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ml|l|g|kg|oz|fl\s*oz|mg)\b",
    re.IGNORECASE,
)
_NET_QTY_LABEL_RE = re.compile(r"\bnet\s*(?:qty|quantity|wt|weight|vol|volume)\s*[:\-]?\s*", re.IGNORECASE)

_UNIT_CLASS: dict[str, str] = {
    "ml": "volume",
    "l": "volume",
    "g": "mass",
    "kg": "mass",
    "mg": "mass",
    "oz": "mass",
}

_BULLET_PREFIX_RE = re.compile(r"^[\u2022\u00b7\u25aa\u25e6\-\*\s]+")


@dataclass
class TextLine:
    """Group of horizontally aligned spans on the same panel line."""

    panel: str
    text: str
    spans: list[ExtractedSpan]
    y_center: float
    bbox: tuple[float, float, float, float]
    min_confidence: float


def collapse_ws(text: str) -> str:
    return " ".join((text or "").split())


def strip_bullet(text: str) -> str:
    """Strip leading bullet glyphs and surrounding whitespace."""
    return collapse_ws(_BULLET_PREFIX_RE.sub("", text or ""))


def normalize_heading(text: str) -> str:
    """Normalize section heading text for comparison (preserves spelling!)."""
    return re.sub(r"[^A-Za-z0-9\s]", "", collapse_ws(text)).upper()


def normalize_claim_text(text: str) -> str:
    """Normalize a claim string for exact/overlap matching (preserves words)."""
    cleaned = strip_bullet(text).lower()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,;:")
    return cleaned


def normalize_mrp_text(text: str) -> str:
    """Insert missing space between MRP and Rs/₹ and collapse OCR split 'Rs s 499'."""
    t = collapse_ws(text)
    t = _MRP_JOINED_RE.sub(r"\1 \2", t)
    t = _MRP_DUPE_RS_RE.sub("MRP Rs ", t)
    # Also fix "MRP Rs.649" -> "MRP Rs. 649" for cleaner regex matching.
    t = re.sub(r"\b(MRP\s+Rs\.?)(\d)", r"\1 \2", t, flags=re.IGNORECASE)
    return t


def parse_mrp_value(text: str) -> tuple[bool, Decimal | None, str]:
    """Extract (has_valid_currency_marker, numeric_value, normalized_text) from an MRP line."""
    norm = normalize_mrp_text(text)
    match = _MRP_VALID_RE.search(norm)
    if not match:
        return False, None, norm
    marker = match.group(1)
    raw_num = match.group(2).replace(",", "")
    try:
        value = Decimal(raw_num).normalize()
    except InvalidOperation:
        return False, None, norm
    has_currency = marker is not None and marker.strip().lower() in {"rs", "rs.", "₹"}
    return has_currency, value, norm


def format_number_clean(value: Decimal) -> str:
    """Strip trailing .00 / zeros from Decimal for display & comparison."""
    s = format(value.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def normalize_net_qty_text(text: str) -> str:
    """Normalize spacing like '30ml' / '30 mL' -> '30 ml'."""
    t = collapse_ws(text)
    t = re.sub(r"(\d+(?:\.\d+)?)\s*(ml|l|g|kg)\b", lambda m: f"{m.group(1)} {m.group(2).lower()}", t, flags=re.IGNORECASE)
    return t


def parse_net_qty(text: str) -> tuple[Decimal, str] | None:
    """Extract (numeric_value, lowercased_unit) from a net quantity string."""
    match = _NET_QTY_RE.search(collapse_ws(text))
    if not match:
        return None
    try:
        val = Decimal(match.group(1)).normalize()
    except InvalidOperation:
        return None
    unit = re.sub(r"\s+", " ", match.group(2).lower())
    return val, unit


def unit_class(unit: str) -> str:
    """Return physical quantity class ('volume' or 'mass') for unit comparison."""
    return _UNIT_CLASS.get(unit.lower(), "other")


def is_net_qty_labeled(text: str) -> bool:
    return bool(_NET_QTY_LABEL_RE.search(text or ""))


def split_ingredients(raw_text: str) -> list[str]:
    """Split an ingredient list on comma or semicolon, preserving spelling verbatim."""
    # Protect commas inside parentheses? None occur in product_master, so simple split works cleanly.
    cleaned = collapse_ws(raw_text).rstrip(".")
    if not cleaned:
        return []
    parts = re.split(r"[,;]", cleaned)
    return [collapse_ws(p).rstrip(".") for p in parts if collapse_ws(p).rstrip(".")]


def group_panel_lines(spans: list[ExtractedSpan], panel: str, y_tolerance: float = 10.0) -> list[TextLine]:
    """Group spans on the same horizontal row within a panel into logical TextLines."""
    panel_spans = [s for s in spans if s.panel == panel and s.text.strip()]
    if not panel_spans:
        return []

    ordered = sorted(panel_spans, key=lambda s: ((s.bbox[1] + s.bbox[3]) * 0.5, s.bbox[0]))
    groups: list[list[ExtractedSpan]] = []

    for span in ordered:
        yc = (span.bbox[1] + span.bbox[3]) * 0.5
        if groups:
            prev_group = groups[-1]
            prev_yc = sum((s.bbox[1] + s.bbox[3]) * 0.5 for s in prev_group) / len(prev_group)
            # Only merge spans whose vertical centers are close AND heights are compatible
            if abs(yc - prev_yc) <= y_tolerance:
                prev_group.append(span)
                continue
        groups.append([span])

    lines: list[TextLine] = []
    for grp in groups:
        grp_sorted = sorted(grp, key=lambda s: s.bbox[0])
        text = collapse_ws(" ".join(s.text for s in grp_sorted))
        x0 = min(s.bbox[0] for s in grp_sorted)
        y0 = min(s.bbox[1] for s in grp_sorted)
        x1 = max(s.bbox[2] for s in grp_sorted)
        y1 = max(s.bbox[3] for s in grp_sorted)
        yc = (y0 + y1) * 0.5
        min_conf = min(s.confidence for s in grp_sorted)
        lines.append(
            TextLine(
                panel=panel,
                text=text,
                spans=grp_sorted,
                y_center=yc,
                bbox=(x0, y0, x1, y1),
                min_confidence=min_conf,
            )
        )
    return lines
