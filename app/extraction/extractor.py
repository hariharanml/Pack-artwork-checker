"""Main extraction orchestrator: PyMuPDF text layer first, OpenCV + PaddleOCR fallback."""

from __future__ import annotations

import logging
from pathlib import Path

import cv2
import numpy as np

from app.extraction.models import ExtractedSpan, ExtractionResult, normalize_raw_text
from app.extraction.ocr import DEFAULT_CONF_THRESHOLD, measure_ink_heights, run_ocr_on_crop
from app.extraction.panels import classify_panel_texts, detect_mrp_box, detect_panels

cv2.setNumThreads(1)
logger = logging.getLogger(__name__)


def _weighted_confidence(spans: list[ExtractedSpan]) -> float | None:
    if not spans:
        return None
    total_chars = sum(max(1, len(s.text)) for s in spans)
    weighted = sum(s.confidence * max(1, len(s.text)) for s in spans)
    return weighted / total_chars


def _bbox_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0 = max(ax0, bx0)
    iy0 = max(ay0, by0)
    ix1 = min(ax1, bx1)
    iy1 = min(ay1, by1)
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, (ax1 - ax0) * (ay1 - ay0))
    area_b = max(0.0, (bx1 - bx0) * (by1 - by0))
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _point_in_box(
    bbox: tuple[float, float, float, float],
    container: tuple[float, float, float, float],
) -> bool:
    cx = (bbox[0] + bbox[2]) * 0.5
    cy = (bbox[1] + bbox[3]) * 0.5
    return container[0] <= cx <= container[2] and container[1] <= cy <= container[3]


def _extract_image_bgr(
    image_bgr: np.ndarray,
    *,
    page_number: int = 1,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> ExtractionResult:
    """Run panel segmentation + lazy PaddleOCR (+ targeted MRP-box re-OCR) on a BGR image."""
    result = ExtractionResult(extraction_method="paddleocr", page_count=1)

    if image_bgr is None or image_bgr.size == 0:
        result.review_flag = "OCR_UNREADABLE"
        result.warnings.append("Empty or unreadable image buffer")
        return result

    panels = detect_panels(image_bgr)
    if not panels:
        result.review_flag = "OCR_UNREADABLE"
        result.warnings.append("No panels detected")
        return result

    all_spans: list[ExtractedSpan] = []
    detected_labels: list[str] = []
    mrp_box_global: tuple[float, float, float, float] | None = None

    for panel in panels:
        x0, y0, x1, y1 = panel.bbox
        crop = image_bgr[y0:y1, x0:x1]
        if crop.size == 0:
            continue

        # Use native resolution for crisp panels (>=500px wide), 2x upscale for smaller crops.
        panel_scale = 1.0 if crop.shape[1] >= 500 else 2.0
        try:
            panel_spans = run_ocr_on_crop(
                crop,
                scale=panel_scale,
                offset_xy=(float(x0), float(y0)),
                panel="unknown",
                source="paddleocr",
                in_mrp_box=False,
                page_number=page_number,
                conf_threshold=conf_threshold,
            )
        except Exception as exc:
            logger.exception("OCR failed on panel %s", panel.index)
            result.warnings.append(f"OCR error on panel {panel.index}: {exc.__class__.__name__}: {exc}")
            result.review_flag = "OCR_UNREADABLE"
            continue

        panel_label = classify_panel_texts([s.text for s in panel_spans])
        for s in panel_spans:
            s.panel = panel_label

        # Targeted re-OCR of the bordered MRP/Net Qty box on the back panel at higher scale (4x)
        # so very small text (e.g. tiny MRP) is captured accurately with reliable glyph height.
        if panel_label == "back" or (len(panels) == 1 and any("mrp" in s.text.lower() for s in panel_spans)):
            box = detect_mrp_box(crop, offset_xy=(x0, y0))
            if box is not None:
                bx0, by0, bx1, by1 = box
                mrp_box_global = (float(bx0), float(by0), float(bx1), float(by1))
                # Shrink slightly inside the border lines so contour lines aren't read as text.
                pad = 4
                ibx0, iby0 = max(x0, bx0 + pad), max(y0, by0 + pad)
                ibx1, iby1 = min(x1, bx1 - pad), min(y1, by1 - pad)
                box_crop = image_bgr[iby0:iby1, ibx0:ibx1]
                if box_crop.size > 0:
                    try:
                        box_spans = run_ocr_on_crop(
                            box_crop,
                            scale=3.0,
                            offset_xy=(float(ibx0), float(iby0)),
                            panel=panel_label,
                            source="paddleocr_box",
                            in_mrp_box=True,
                            page_number=page_number,
                            conf_threshold=conf_threshold,
                        )
                    except Exception as exc:
                        logger.warning("Targeted MRP-box re-OCR failed: %s", exc)
                        box_spans = []

                    if box_spans:
                        # Replace lower-res panel spans lying inside the MRP box with targeted re-OCR spans.
                        kept_panel_spans = [
                            s for s in panel_spans if not _point_in_box(s.bbox, mrp_box_global)
                        ]
                        panel_spans = kept_panel_spans + box_spans
                    else:
                        # Mark existing box spans as inside MRP box even if re-OCR returned empty.
                        for s in panel_spans:
                            if _point_in_box(s.bbox, mrp_box_global):
                                s.in_mrp_box = True

        all_spans.extend(panel_spans)
        if panel_label not in detected_labels:
            detected_labels.append(panel_label)

    # Normalize OCR glyph heights to original-image ink metrics so spans from
    # different upscale factors (e.g. 1x panel vs 3x MRP box) are directly comparable.
    for span in all_spans:
        if span.source.startswith("paddleocr") and span.confidence >= conf_threshold and span.height_px is not None:
            full_h, cap_h = measure_ink_heights(image_bgr, span.bbox)
            if full_h is not None:
                span.height_px = full_h
            if cap_h is not None:
                span.cap_height_px = cap_h

    # Sort panel labels predictably: front, back, then unknown.
    order = {"front": 0, "back": 1, "unknown": 2}
    detected_labels.sort(key=lambda lbl: order.get(lbl, 99))

    result.spans = all_spans
    result.panels_detected = detected_labels
    result.mrp_box_bbox = mrp_box_global
    result.overall_ocr_confidence = _weighted_confidence(all_spans)

    if not all_spans:
        result.review_flag = "OCR_UNREADABLE"
        result.warnings.append("No text spans could be extracted")
    elif result.overall_ocr_confidence is not None and result.overall_ocr_confidence < conf_threshold:
        result.review_flag = "OCR_UNREADABLE"
        result.warnings.append(
            f"Overall OCR confidence ({result.overall_ocr_confidence:.2f}) below threshold ({conf_threshold:.2f})"
        )
    elif detected_labels and ("front" not in detected_labels or "back" not in detected_labels):
        result.review_flag = "PARTIAL_PANEL"
        result.warnings.append(f"Only partial panel(s) detected: {detected_labels}")

    return result


def _extract_pdf(
    pdf_path: Path,
    *,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> ExtractionResult:
    """Extract PDF text/bbox/font via PyMuPDF first; fall back to 300 DPI OCR for scanned pages."""
    import pymupdf as fitz  # PyMuPDF

    doc = fitz.open(str(pdf_path))
    all_spans: list[ExtractedSpan] = []
    used_pymupdf = False
    used_ocr = False
    panels_seen: list[str] = []
    warnings: list[str] = []
    review_flag: str | None = None

    try:
        page_count = len(doc)
        for page_idx, page in enumerate(doc, start=1):
            page_dict = page.get_text("dict")
            page_spans: list[ExtractedSpan] = []
            for block in page_dict.get("blocks", []):
                if block.get("type") != 0:  # text blocks only
                    continue
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        text = normalize_raw_text(str(span.get("text", "")))
                        if not text:
                            continue
                        bbox_raw = span.get("bbox", (0.0, 0.0, 0.0, 0.0))
                        size = span.get("size")
                        font_name = span.get("font")
                        page_spans.append(
                            ExtractedSpan(
                                text=text,
                                bbox=(float(bbox_raw[0]), float(bbox_raw[1]), float(bbox_raw[2]), float(bbox_raw[3])),
                                height_px=float(size) if size and float(size) > 0 else None,
                                panel="unknown",
                                source="pymupdf",
                                confidence=1.0,
                                font_name=str(font_name) if font_name else None,
                                page_number=page_idx,
                            )
                        )

            if page_spans:
                used_pymupdf = True
                # Classify left/right halves if wide page, otherwise whole page.
                pw = float(page.rect.width)
                ph = float(page.rect.height)
                if pw >= ph * 0.9:
                    mid = pw * 0.5
                    left_spans = [s for s in page_spans if (s.bbox[0] + s.bbox[2]) * 0.5 < mid]
                    right_spans = [s for s in page_spans if (s.bbox[0] + s.bbox[2]) * 0.5 >= mid]
                    if left_spans and right_spans:
                        for group in (left_spans, right_spans):
                            lbl = classify_panel_texts([s.text for s in group])
                            for s in group:
                                s.panel = lbl
                            if lbl not in panels_seen:
                                panels_seen.append(lbl)
                    else:
                        lbl = classify_panel_texts([s.text for s in page_spans])
                        for s in page_spans:
                            s.panel = lbl
                        if lbl not in panels_seen:
                            panels_seen.append(lbl)
                else:
                    lbl = classify_panel_texts([s.text for s in page_spans])
                    for s in page_spans:
                        s.panel = lbl
                    if lbl not in panels_seen:
                        panels_seen.append(lbl)
                all_spans.extend(page_spans)
            else:
                # Scanned PDF page (no embedded text layer): render at 300 DPI and run OCR fallback.
                used_ocr = True
                pix = page.get_pixmap(dpi=300, colorspace=fitz.csRGB)
                img_rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                img_bgr = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR)
                ocr_res = _extract_image_bgr(img_bgr, page_number=page_idx, conf_threshold=conf_threshold)
                all_spans.extend(ocr_res.spans)
                for lbl in ocr_res.panels_detected:
                    if lbl not in panels_seen:
                        panels_seen.append(lbl)
                warnings.extend(ocr_res.warnings)
                if ocr_res.review_flag and review_flag is None:
                    review_flag = ocr_res.review_flag
    finally:
        doc.close()

    if used_pymupdf and used_ocr:
        method = "hybrid"
    elif used_pymupdf:
        method = "pymupdf"
    else:
        method = "paddleocr"

    order = {"front": 0, "back": 1, "unknown": 2}
    panels_seen.sort(key=lambda lbl: order.get(lbl, 99))

    overall_conf = _weighted_confidence(all_spans)
    if not all_spans and review_flag is None:
        review_flag = "OCR_UNREADABLE"
        warnings.append("No text spans extracted from PDF")
    elif panels_seen and ("front" not in panels_seen or "back" not in panels_seen) and review_flag is None:
        review_flag = "PARTIAL_PANEL"
        warnings.append(f"Only partial panel(s) detected: {panels_seen}")

    return ExtractionResult(
        spans=all_spans,
        panels_detected=panels_seen,
        overall_ocr_confidence=overall_conf,
        extraction_method=method,
        page_count=page_count,
        warnings=warnings,
        review_flag=review_flag,
    )


def extract_artwork(
    file_path: str | Path,
    *,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> ExtractionResult:
    """Extract structured spans and panel info from a PDF or raster artwork image."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Artwork file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(path, conf_threshold=conf_threshold)

    image_bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image_bgr is None:
        return ExtractionResult(
            extraction_method="paddleocr",
            review_flag="OCR_UNREADABLE",
            warnings=[f"Failed to decode raster image: {path.name}"],
        )
    return _extract_image_bgr(image_bgr, page_number=1, conf_threshold=conf_threshold)
