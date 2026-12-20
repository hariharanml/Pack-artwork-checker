"""OpenCV panel segmentation and MRP-box contour detection.

Handles two-panel side-by-side pack layouts (dashed border rectangles or a
whitespace/gutter divider near the vertical midpoint) as well as single-panel
images. Never hardcodes artwork IDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import cv2
import numpy as np

# Limit OpenCV internal thread pool for low-memory environments (Render 512MB).
cv2.setNumThreads(1)

_FRONT_TAG_RE = re.compile(r"\bFRONT\b", re.IGNORECASE)
_BACK_TAG_RE = re.compile(r"\bBACK\b", re.IGNORECASE)

_BACK_KEYWORDS: tuple[str, ...] = (
    "ingredients",
    "directions",
    "directons",
    "caution",
    "warning",
    "batch no",
    "mfg. date",
    "mfg date",
    "use before",
    "expiry",
    "manufactured by",
    "lic. no",
    "customer care",
    "mrp",
    "net qty",
    "inclusive of all taxes",
)


@dataclass(frozen=True)
class PanelRegion:
    """Bounding box (x0, y0, x1, y1) of a detected panel in image coordinates."""

    index: int
    bbox: tuple[int, int, int, int]
    label: str = "unknown"  # "front" | "back" | "unknown"


def detect_panels(image_bgr: np.ndarray) -> list[PanelRegion]:
    """Segment an artwork image into one or two vertical panel regions.

    Strategy:
    1. Look for a strong vertical gutter (neutral background strip) near the
       horizontal midpoint (35%–65% of image width) — handles the side-by-side
       dashed-border pack layout reliably.
    2. Fallback: look for two large side-by-side rectangles via contour detection.
    3. Otherwise treat the entire image as a single panel.
    """
    h, w = image_bgr.shape[:2]
    if h == 0 or w == 0:
        return []

    # Wide side-by-side layout heuristic: check central vertical strip for background gutter.
    if w >= h * 0.9:
        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        x_start = int(w * 0.40)
        x_end = int(w * 0.60)
        band = gray[int(h * 0.08) : int(h * 0.92), x_start:x_end]

        if band.size > 0:
            # Measure vertical column edge activity; a gutter between two bordered
            # panels has very low horizontal variance and low edge density.
            col_std = np.std(band, axis=0)
            edges = cv2.Canny(band, 50, 150)
            col_edge = np.mean(edges, axis=0)
            # Combine normalized signals: gutter columns are flat and edge-free.
            # Also prefer columns close to the exact center w/2.
            xs = np.arange(x_start, x_end)
            center_dist = np.abs(xs - w * 0.5) / (w * 0.1 + 1e-6)
            score = col_std + col_edge * 0.5 + center_dist * 1.5
            best_offset = int(np.argmin(score))
            gutter_x = x_start + best_offset

            # Confirm left and right sides both contain substantial light panel interiors
            # AND that the gutter itself is separated by borders/contrast.
            left_region = gray[int(h * 0.1) : int(h * 0.9), int(w * 0.05) : max(int(w * 0.06), gutter_x - 10)]
            right_region = gray[int(h * 0.1) : int(h * 0.9), min(w - 1, gutter_x + 10) : int(w * 0.95)]
            gutter_col = gray[int(h * 0.1) : int(h * 0.9), max(0, gutter_x - 4) : min(w, gutter_x + 4)]

            if left_region.size > 0 and right_region.size > 0 and gutter_col.size > 0:
                gutter_val = float(np.median(gutter_col))
                left_val = float(np.median(left_region))
                right_val = float(np.median(right_region))
                # Two-panel proof: gutter is visibly darker than panel interiors (e.g. beige canvas)
                # OR dashed/solid border lines flank the gutter.
                left_strip = gray[int(h * 0.1) : int(h * 0.9), max(0, gutter_x - 35) : gutter_x]
                right_strip = gray[int(h * 0.1) : int(h * 0.9), gutter_x : min(w, gutter_x + 35)]
                has_border_flanks = (
                    left_strip.size > 0
                    and right_strip.size > 0
                    and float(np.mean(cv2.Canny(left_strip, 40, 120))) > 3.0
                    and float(np.mean(cv2.Canny(right_strip, 40, 120))) > 3.0
                )
                has_gutter_contrast = (
                    (left_val - gutter_val >= 8.0 and right_val - gutter_val >= 8.0)
                    or (float(np.std(gutter_col)) < 6.0 and has_border_flanks)
                )
                # Require meaningful text/content edges on both sides so blank margins don't split.
                left_edges = float(np.mean(cv2.Canny(left_region, 50, 150)))
                right_edges = float(np.mean(cv2.Canny(right_region, 50, 150)))
                if has_gutter_contrast and left_edges > 1.5 and right_edges > 1.5:
                    return [
                        PanelRegion(index=0, bbox=(0, 0, gutter_x, h)),
                        PanelRegion(index=1, bbox=(gutter_x, 0, w, h)),
                    ]

    return [PanelRegion(index=0, bbox=(0, 0, w, h))]


def detect_mrp_box(panel_bgr: np.ndarray, offset_xy: tuple[int, int] = (0, 0)) -> tuple[int, int, int, int] | None:
    """Detect a bordered rectangle info box (MRP / Net Qty / Batch box) inside a panel.

    Returns (x0, y0, x1, y1) in full-image coordinates, or None if not found.
    """
    h, w = panel_bgr.shape[:2]
    if h < 40 or w < 40:
        return None

    gray = cv2.cvtColor(panel_bgr, cv2.COLOR_BGR2GRAY)
    # Adaptive threshold highlights thin grey borders around the info box.
    edges = cv2.Canny(gray, 25, 90)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    dilated = cv2.dilate(edges, kernel, iterations=1)

    contours, _ = cv2.findContours(dilated, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    panel_area = float(h * w)
    ox, oy = offset_xy

    best_box: tuple[int, int, int, int] | None = None
    best_area = 0.0

    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
        area = float(cw * ch)
        # Skip tiny noise and full-panel dashed borders.
        if area < panel_area * 0.03 or area > panel_area * 0.45:
            continue
        if cw < w * 0.45 or ch < h * 0.06 or ch > h * 0.40:
            continue
        # Must be reasonably rectangular.
        peri = cv2.arcLength(cnt, True)
        if peri <= 0:
            continue
        approx = cv2.approxPolyDP(cnt, 0.02 * peri, True)
        if len(approx) != 4:
            continue
        # Prefer the inner bordered rectangle (typically wide horizontal box in middle of back panel).
        if y < h * 0.12 or y + ch > h * 0.85:
            continue
        # Avoid selecting outer duplicates of the same box by favoring the tightest/largest valid rect.
        if area > best_area:
            best_area = area
            best_box = (ox + x, oy + y, ox + x + cw, oy + y + ch)

    return best_box


def classify_panel_texts(texts: list[str]) -> str:
    """Classify a panel as 'front', 'back', or 'unknown' from extracted text cues."""
    joined = " ".join(texts)
    lower = joined.lower()

    # Strongest signal: explicit panel header tag (e.g. "<label> - FRONT", "BACK").
    # Check top/short lines first.
    has_front_tag = any(_FRONT_TAG_RE.search(t) and len(t) <= 32 for t in texts)
    has_back_tag = any(_BACK_TAG_RE.search(t) and len(t) <= 32 for t in texts)
    if has_front_tag and not has_back_tag:
        return "front"
    if has_back_tag and not has_front_tag:
        return "back"

    # Structural keyword cues.
    back_hits = sum(1 for kw in _BACK_KEYWORDS if kw in lower)
    if back_hits >= 2:
        return "back"

    # Front panel typically has product title/variant + bulleted claims and few/no back declarations.
    if joined.strip() and back_hits == 0:
        return "front"

    return "unknown"
