"""Module 4 tests: PyMuPDF text layer, OpenCV panel/box detection, lazy PaddleOCR, and real artwork checks."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.extraction.extractor import extract_artwork
from app.extraction.models import normalize_raw_text
from app.extraction.ocr import is_ocr_loaded
from app.extraction.panels import detect_mrp_box, detect_panels

ARTWORKS_DIR = Path(__file__).resolve().parent.parent / "data" / "artworks"


def _find_artwork(prefix: str) -> Path:
    matches = sorted(p for p in ARTWORKS_DIR.iterdir() if p.name.startswith(prefix) and p.suffix == ".png")
    assert matches, f"Expected artwork fixture starting with {prefix}"
    return matches[0]


def test_normalize_raw_text_preserves_typos() -> None:
    assert normalize_raw_text("10%  Niacinamde\u00a0Face   Serum") == "10% Niacinamde Face Serum"
    assert normalize_raw_text("DIRECTONS") == "DIRECTONS"
    assert normalize_raw_text("\u201cInclusive of all taxes\u201d") == '"Inclusive of all taxes"'


def test_pymupdf_extracts_text_pdf_without_loading_ocr(tmp_path: Path) -> None:
    import fitz

    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page(width=800, height=600)
    # Left (front) panel text
    page.insert_text((40, 80), "FRONT", fontsize=10)
    page.insert_text((40, 180), "10% Niacinamde Face Serum", fontsize=22)
    page.insert_text((40, 230), "with Zinc", fontsize=12)
    # Right (back) panel text
    page.insert_text((440, 80), "BACK", fontsize=10)
    page.insert_text((440, 130), "DIRECTONS", fontsize=11)
    page.insert_text((440, 160), "INGREDIENTS", fontsize=11)
    page.insert_text((440, 185), "Aqua, Niacinamide, Zinc PCA", fontsize=10)
    page.insert_text((440, 240), "MRP Rs 549.00 (Inclusive of all taxes)", fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    res = extract_artwork(pdf_path)
    assert res.extraction_method == "pymupdf"
    assert res.panels_detected == ["front", "back"]
    assert res.overall_ocr_confidence == 1.0
    assert not is_ocr_loaded(), "PaddleOCR must NOT be loaded for text-layer PDFs"

    text = res.full_text()
    assert "Niacinamde" in text, "Extractor must NOT autocorrect typos"
    assert "DIRECTONS" in text, "Extractor must NOT autocorrect headings"
    assert all(s.source == "pymupdf" and s.height_px and s.height_px > 0 for s in res.spans)


def test_panel_and_mrp_box_detection_on_two_panel_png() -> None:
    a01_path = _find_artwork("A01_")
    img = cv2.imread(str(a01_path), cv2.IMREAD_COLOR)
    assert img is not None

    panels = detect_panels(img)
    assert len(panels) == 2

    # Back panel is the right panel; it must contain the bordered MRP info box.
    bx0, by0, bx1, by1 = panels[1].bbox
    back_crop = img[by0:by1, bx0:bx1]
    mrp_box = detect_mrp_box(back_crop, offset_xy=(bx0, by0))
    assert mrp_box is not None
    mx0, my0, mx1, my1 = mrp_box
    assert mx1 > mx0 and my1 > my0
    assert mx0 >= bx0


def test_blank_image_returns_ocr_unreadable_without_crash(tmp_path: Path) -> None:
    blank_path = tmp_path / "blank.png"
    img = np.full((300, 300, 3), 255, dtype=np.uint8)
    cv2.imwrite(str(blank_path), img)

    res = extract_artwork(blank_path)
    assert res.review_flag == "OCR_UNREADABLE"
    assert res.spans == []


def test_a01_real_artwork_extraction() -> None:
    res = extract_artwork(_find_artwork("A01_"))
    assert res.panels_detected == ["front", "back"]
    assert res.mrp_box_bbox is not None
    text = res.full_text()
    lower = text.lower()
    assert "red vine face serum" in lower
    assert "30 ml" in lower
    assert "mrp" in lower and "649" in lower
    assert "inclusive of all taxes" in lower
    assert "batch" in lower
    assert "ingredients" in lower


def test_a03_extraction_shows_no_net_qty_line() -> None:
    res = extract_artwork(_find_artwork("A03_"))
    assert res.panels_detected == ["front", "back"]
    lower = " ".join(res.full_text("back").lower().split())
    assert "mrp" in lower and "549" in lower
    assert "batch" in lower
    assert "mfg" in lower
    assert "use" in lower and "before" in lower and "10/2028" in lower
    assert "net qty" not in lower


def test_a11_tiny_mrp_box_captured_and_no_inclusive_taxes() -> None:
    res = extract_artwork(_find_artwork("A11_"))
    assert res.panels_detected == ["front", "back"]
    assert res.mrp_box_bbox is not None
    lower = res.full_text().lower()
    assert "inclusive of all taxes" not in lower

    mrp_spans = [s for s in res.spans if "mrp" in s.text.lower() or "649" in s.text]
    ing_spans = [s for s in res.spans if "aqua" in s.text.lower() or "glycerin" in s.text.lower()]
    assert ing_spans, "Expected ingredient spans on A11"

    # If MRP span was extracted, its height must be smaller than ingredients OR None (unmeasurable).
    # Never silently pass as equal/larger.
    if mrp_spans:
        ing_heights = [s.height_px for s in ing_spans if s.height_px is not None]
        if ing_heights:
            median_ing = sorted(ing_heights)[len(ing_heights) // 2]
            mrp_heights = [s.height_px for s in mrp_spans if s.height_px is not None]
            assert (not mrp_heights) or max(mrp_heights) < median_ing


def test_partial_panel_front_only_image(tmp_path: Path) -> None:
    # Build a synthetic single front-only portrait panel.
    img = Image.new("RGB", (600, 900), (250, 248, 245))
    draw = ImageDraw.Draw(img)
    try:
        font_lg = ImageFont.truetype("arial.ttf", 44)
        font_md = ImageFont.truetype("arial.ttf", 24)
    except OSError:
        font_lg = ImageFont.load_default()
        font_md = ImageFont.load_default()

    draw.text((40, 40), "FRONT", fill=(90, 90, 90), font=font_md)
    draw.text((40, 220), "Sample Glow Serum", fill=(20, 20, 20), font=font_lg)
    draw.text((40, 320), "Boosts radiance", fill=(40, 40, 40), font=font_md)
    out = tmp_path / "front_only.png"
    img.save(out)

    res = extract_artwork(out)
    assert res.panels_detected == ["front"]
    assert res.review_flag == "PARTIAL_PANEL"


def test_synthetic_no_autocorrect_typo(tmp_path: Path) -> None:
    img = Image.new("RGB", (900, 300), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 52)
    except OSError:
        font = ImageFont.load_default()
    draw.text((40, 100), "Niacinamde Face Serum", fill=(0, 0, 0), font=font)
    out = tmp_path / "typo.png"
    img.save(out)

    res = extract_artwork(out)
    text = res.full_text()
    assert "Niacinamde" in text or "niacinamde" in text.lower()
    assert "Niacinamide" not in text
