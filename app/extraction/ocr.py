"""Lazy-loaded PaddleOCR wrapper with OpenCV preprocessing for raster artworks.

Memory-safe defaults for Render 512MB tier:
- OMP_NUM_THREADS=1 and cv2.setNumThreads(1)
- Lazy import & initialization only when raster OCR fallback is actually invoked
- Lightweight mobile model configuration (PP-OCRv3/v4 mobile det/rec where supported)
- Targeted MRP-box crop + independent higher upscale for tiny legal text
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

# Configure low-thread defaults before importing Paddle/OpenCV heavy libs.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("CPU_NUM", "1")
os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("FLAGS_use_onednn", "0")
os.environ.setdefault("FLAGS_enable_pir_api", "0")
os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
os.environ.setdefault("DISABLE_MODEL_SOURCE_CHECK", "True")

import cv2
import numpy as np

from app.extraction.models import ExtractedSpan, normalize_raw_text

cv2.setNumThreads(1)

logger = logging.getLogger(__name__)

_OCR_LOCK = threading.Lock()
_OCR_INSTANCE: Any = None
_OCR_UNAVAILABLE_REASON: str | None = None

DEFAULT_CONF_THRESHOLD = 0.70
MIN_RELIABLE_HEIGHT_PX = 4.0


def is_ocr_loaded() -> bool:
    """Return True if PaddleOCR has already been initialized in this process."""
    return _OCR_INSTANCE is not None


def _get_paddle_ocr() -> Any:
    """Lazy-initialize PaddleOCR singleton using lightweight mobile models."""
    global _OCR_INSTANCE, _OCR_UNAVAILABLE_REASON
    if _OCR_INSTANCE is not None:
        return _OCR_INSTANCE
    if _OCR_UNAVAILABLE_REASON is not None:
        raise RuntimeError(f"PaddleOCR unavailable: {_OCR_UNAVAILABLE_REASON}")

    with _OCR_LOCK:
        if _OCR_INSTANCE is not None:
            return _OCR_INSTANCE
        try:
            from paddleocr import PaddleOCR  # type: ignore[import-untyped]
        except Exception as exc:
            _OCR_UNAVAILABLE_REASON = f"{exc.__class__.__name__}: {exc}"
            raise RuntimeError(f"PaddleOCR unavailable: {_OCR_UNAVAILABLE_REASON}") from exc

        # Support PaddleOCR 3.x (lightweight mobile PP-OCRv5 models, mkldnn disabled
        # to avoid Paddle 3.3.1 oneDNN/PIR bug) and PaddleOCR 2.x fallback.
        init_attempts = [
            {
                "text_detection_model_name": "PP-OCRv5_mobile_det",
                "text_recognition_model_name": "en_PP-OCRv5_mobile_rec",
                "use_doc_orientation_classify": False,
                "use_doc_unwarping": False,
                "use_textline_orientation": False,
                "text_det_limit_side_len": 960,
                "enable_mkldnn": False,
            },
            {
                "ocr_version": "PP-OCRv3",
                "lang": "en",
                "use_angle_cls": False,
                "show_log": False,
                "use_gpu": False,
                "enable_mkldnn": False,
                "cpu_threads": 1,
            },
            {
                "lang": "en",
                "use_textline_orientation": False,
                "enable_mkldnn": False,
            },
            {"lang": "en"},
        ]

        last_err: Exception | None = None
        for kwargs in init_attempts:
            try:
                _OCR_INSTANCE = PaddleOCR(**kwargs)
                logger.info("Initialized lazy PaddleOCR with kwargs=%s", sorted(kwargs.keys()))
                return _OCR_INSTANCE
            except TypeError as exc:
                last_err = exc
                continue
            except Exception as exc:
                last_err = exc
                logger.warning("PaddleOCR init attempt failed (%s): %s", kwargs, exc)
                continue

        _OCR_UNAVAILABLE_REASON = f"{last_err.__class__.__name__}: {last_err}" if last_err else "unknown"
        raise RuntimeError(f"PaddleOCR unavailable: {_OCR_UNAVAILABLE_REASON}")


def preprocess_for_ocr(image_bgr: np.ndarray, scale: float = 2.0) -> np.ndarray:
    """Convert to clean high-contrast BGR image and gently upscale for small text."""
    if image_bgr.size == 0:
        return image_bgr
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    if scale != 1.0:
        gray = cv2.resize(
            gray,
            None,
            fx=scale,
            fy=scale,
            interpolation=cv2.INTER_CUBIC,
        )
    # Mild unsharp mask keeps thin strokes crisp without hallucinating characters.
    blurred = cv2.GaussianBlur(gray, (0, 0), 1.0)
    sharpened = cv2.addWeighted(gray, 1.3, blurred, -0.3, 0)
    return cv2.cvtColor(sharpened, cv2.COLOR_GRAY2BGR)


def _polygon_to_bbox_and_height(poly: Any, scale: float, offset_xy: tuple[float, float]) -> tuple[tuple[float, float, float, float], float | None]:
    """Convert a 4-point OCR polygon to axis-aligned bbox + original-scale glyph height."""
    pts = np.asarray(poly, dtype=float).reshape(-1, 2)
    ox, oy = offset_xy
    x0 = float(np.min(pts[:, 0]) / scale + ox)
    y0 = float(np.min(pts[:, 1]) / scale + oy)
    x1 = float(np.max(pts[:, 0]) / scale + ox)
    y1 = float(np.max(pts[:, 1]) / scale + oy)

    # For nearly horizontal boxes, vertical span of edges gives accurate glyph height.
    if len(pts) >= 4:
        left_h = float(np.linalg.norm(pts[3] - pts[0]))
        right_h = float(np.linalg.norm(pts[2] - pts[1]))
        raw_h = (left_h + right_h) * 0.5 / scale
    else:
        raw_h = (y1 - y0)

    if raw_h < MIN_RELIABLE_HEIGHT_PX:
        return (x0, y0, x1, y1), None
    return (x0, y0, x1, y1), raw_h


def _parse_paddle_output(
    raw_output: Any,
    *,
    scale: float,
    offset_xy: tuple[float, float],
    panel: str,
    source: str,
    in_mrp_box: bool,
    page_number: int,
    conf_threshold: float,
) -> list[ExtractedSpan]:
    """Normalize PaddleOCR 2.x or 3.x output structures into ExtractedSpan objects."""
    spans: list[ExtractedSpan] = []
    if not raw_output:
        return spans

    for item in raw_output:
        if item is None:
            continue

        # PaddleOCR 3.x dict / OCRResult format
        if isinstance(item, dict) or (hasattr(item, "get") and not isinstance(item, list)):
            rec_texts = item.get("rec_texts") or []
            rec_scores = item.get("rec_scores") or []
            rec_polys = item.get("rec_polys") or item.get("dt_polys") or []
            for text_raw, score_raw, poly in zip(rec_texts, rec_scores, rec_polys):
                text = normalize_raw_text(str(text_raw))
                if not text:
                    continue
                conf = float(score_raw)
                bbox, height_px = _polygon_to_bbox_and_height(poly, scale, offset_xy)
                if conf < conf_threshold:
                    height_px = None
                spans.append(
                    ExtractedSpan(
                        text=text,
                        bbox=bbox,
                        height_px=height_px,
                        panel=panel,
                        source=source,
                        confidence=conf,
                        in_mrp_box=in_mrp_box,
                        page_number=page_number,
                    )
                )
            continue

        # PaddleOCR 2.x format: list of [poly, (text, conf)]
        if isinstance(item, list):
            for line in item:
                if not line or len(line) < 2:
                    continue
                poly = line[0]
                rec = line[1]
                if not isinstance(rec, (list, tuple)) or len(rec) < 2:
                    continue
                text = normalize_raw_text(str(rec[0]))
                if not text:
                    continue
                conf = float(rec[1])
                bbox, height_px = _polygon_to_bbox_and_height(poly, scale, offset_xy)
                if conf < conf_threshold:
                    height_px = None
                spans.append(
                    ExtractedSpan(
                        text=text,
                        bbox=bbox,
                        height_px=height_px,
                        panel=panel,
                        source=source,
                        confidence=conf,
                        in_mrp_box=in_mrp_box,
                        page_number=page_number,
                    )
                )

    return spans


def measure_ink_heights(image_bgr: np.ndarray, bbox: tuple[float, float, float, float]) -> tuple[float | None, float | None]:
    """Measure (full_ink_height_px, cap_height_px) in original pixels.

    - full_ink_height_px: vertical span of all rows with >=2 dark pixels (includes descenders).
    - cap_height_px: vertical span of dense rows (>=12% of width, min 2 px), ignoring descenders.
    Invariant to OCR upscale factor so 1x panel text and 3x MRP-box text are directly comparable.
    """
    if image_bgr is None or image_bgr.size == 0:
        return None, None
    h, w = image_bgr.shape[:2]
    x0 = max(0, int(round(bbox[0])))
    y0 = max(0, int(round(bbox[1])))
    x1 = min(w, int(round(bbox[2])))
    y1 = min(h, int(round(bbox[3])))
    if x1 <= x0 or y1 <= y0:
        return None, None

    crop = cv2.cvtColor(image_bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    bg = float(np.median(crop))
    ink = crop < (bg - 35.0)
    row_cnt = ink.sum(axis=1)

    full_rows = np.where(row_cnt >= 2)[0]
    full_h = float(full_rows[-1] - full_rows[0] + 1) if len(full_rows) else None
    if full_h is not None and full_h < MIN_RELIABLE_HEIGHT_PX:
        full_h = None

    cap_thresh = max(2.0, crop.shape[1] * 0.12)
    cap_rows = np.where(row_cnt >= cap_thresh)[0]
    cap_h = float(cap_rows[-1] - cap_rows[0] + 1) if len(cap_rows) else full_h
    if cap_h is not None and cap_h < MIN_RELIABLE_HEIGHT_PX:
        cap_h = None

    return full_h, cap_h


def measure_ink_cap_height(image_bgr: np.ndarray, bbox: tuple[float, float, float, float]) -> float | None:
    """Backward-compatible helper returning measured cap_height_px."""
    _, cap_h = measure_ink_heights(image_bgr, bbox)
    return cap_h


def run_ocr_on_crop(
    image_bgr: np.ndarray,
    *,
    scale: float = 2.0,
    offset_xy: tuple[float, float] = (0.0, 0.0),
    panel: str = "unknown",
    source: str = "paddleocr",
    in_mrp_box: bool = False,
    page_number: int = 1,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
) -> list[ExtractedSpan]:
    """Preprocess a BGR image crop and run lazy-loaded PaddleOCR on it."""
    if image_bgr.size == 0:
        return []

    ocr = _get_paddle_ocr()
    prepared = preprocess_for_ocr(image_bgr, scale=scale)

    # PaddleOCR 2.x uses .ocr(img, cls=False); 3.x uses .predict(img) / .ocr(img).
    if hasattr(ocr, "predict"):
        raw = list(ocr.predict(prepared))
    else:
        raw = ocr.ocr(prepared, cls=False)

    return _parse_paddle_output(
        raw,
        scale=scale,
        offset_xy=offset_xy,
        panel=panel,
        source=source,
        in_mrp_box=in_mrp_box,
        page_number=page_number,
        conf_threshold=conf_threshold,
    )
