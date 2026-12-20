"""CLI script to run the extraction pipeline on artwork files in data/artworks/.

Generically groups revision files (e.g. ``<base>_v2_<rest>.png``) as versions of
the same logical artwork WITHOUT hardcoding any artwork IDs. Persists
``artworks``, ``artwork_versions``, and ``validation_runs`` (raw_extraction JSON)
into the configured database.

Usage:
    python scripts/run_extraction.py [data/artworks]
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import get_settings
from app.db import SessionLocal
from app.extraction.extractor import extract_artwork
from app.models import (
    Artwork,
    ArtworkVersion,
    ExtractionMethod,
    Product,
    ValidationRun,
    ValidationRunStatus,
    VersionStatus,
)

# Generic version tag pattern: e.g. "<prefix>_v2_<name>" -> version 2 of "<prefix>_<name>".
_VERSION_IN_STEM_RE = re.compile(r"^(.*?)_v(\d+)(_.*)?$", re.IGNORECASE)


def parse_artwork_stem(stem: str) -> tuple[str, int, str]:
    """Return (group_key, version_number, display_label) purely from filename syntax."""
    match = _VERSION_IN_STEM_RE.match(stem)
    if match:
        prefix, ver_str, rest = match.group(1), match.group(2), match.group(3) or ""
        return f"{prefix}{rest}", int(ver_str), stem
    return stem, 1, stem


def match_product_for_extraction(products: list[Product], extracted_text: str) -> Product | None:
    """Match an artwork's extracted text to a master product without hardcoding IDs."""
    from difflib import SequenceMatcher

    lower_text = " ".join(extracted_text.lower().split())
    text_tokens = re.findall(r"[a-z0-9%]+", lower_text)
    text_token_set = set(text_tokens)
    best: Product | None = None
    best_score = 0.0

    for product in products:
        name_lower = " ".join(product.product_name.lower().split())
        if name_lower and name_lower in lower_text:
            score = 200.0 + len(name_lower)
        else:
            tokens = [t for t in re.findall(r"[a-z0-9%]+", name_lower) if len(t) > 1]
            if not tokens:
                continue
            # Score each product-name token by exact word match (1.0) or close fuzzy match (>=0.80).
            token_score = 0.0
            for t in tokens:
                if t in text_token_set:
                    token_score += 1.0
                else:
                    best_ratio = max(
                        (SequenceMatcher(None, t, cand).ratio() for cand in text_tokens if len(cand) >= 3),
                        default=0.0,
                    )
                    if best_ratio >= 0.80:
                        token_score += best_ratio
            ratio = token_score / len(tokens)
            # Small tie-breaker if the variant phrase also matches.
            variant_lower = " ".join((product.variant or "").lower().split())
            variant_bonus = 0.15 if variant_lower and variant_lower in lower_text else 0.0
            score = (ratio + variant_bonus) * 100.0 if ratio >= 0.65 else 0.0

        if score > best_score:
            best_score = score
            best = product

    return best


def run_batch(db: Session, artworks_dir: Path) -> list[dict[str, object]]:
    settings = get_settings()
    products = db.execute(select(Product).order_by(Product.product_code)).scalars().all()
    if not products:
        raise RuntimeError("No products found in database. Run scripts/load_products.py first.")

    files = sorted(
        p for p in artworks_dir.iterdir() if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".pdf"}
    )
    if not files:
        return []

    results_summary: list[dict[str, object]] = []
    # Process base v1 files before higher versions so logical artwork labels stay clean.
    parsed_files = sorted(
        ((parse_artwork_stem(f.stem), f) for f in files),
        key=lambda item: (item[0][0], item[0][1]),
    )

    artwork_by_group: dict[str, Artwork] = {}

    for (group_key, version_num, display_label), file_path in parsed_files:
        started_at = datetime.now(timezone.utc)
        extraction = extract_artwork(file_path, conf_threshold=settings.ocr_confidence_threshold)
        finished_at = datetime.now(timezone.utc)

        front_text = extraction.full_text("front")
        match_text = front_text if front_text.strip() else extraction.full_text()
        product = match_product_for_extraction(products, match_text)
        if product is None:
            product = products[0]

        artwork = artwork_by_group.get(group_key)
        if artwork is None:
            artwork = db.execute(
                select(Artwork).where(Artwork.display_label == group_key)
            ).scalar_one_or_none()
        if artwork is None:
            artwork = Artwork(product_id=product.id, display_label=group_key)
            db.add(artwork)
            db.flush()
        artwork_by_group[group_key] = artwork

        file_bytes = file_path.read_bytes()
        file_sha = hashlib.sha256(file_bytes).hexdigest()
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

        version = db.execute(
            select(ArtworkVersion).where(
                ArtworkVersion.artwork_id == artwork.id,
                ArtworkVersion.version_number == version_num,
            )
        ).scalar_one_or_none()
        if version is None:
            version = ArtworkVersion(
                artwork_id=artwork.id,
                version_number=version_num,
                storage_bucket=settings.supabase_storage_bucket,
                storage_path=str(file_path.resolve().relative_to(REPO_ROOT.resolve())).replace("\\", "/"),
                file_sha256=file_sha,
                mime_type=mime_type,
                page_count=extraction.page_count,
                panels_detected=extraction.panels_detected,
                include_in_export=(version_num == 1),
                status=VersionStatus.DRAFT,
            )
            db.add(version)
            db.flush()
        else:
            version.panels_detected = extraction.panels_detected
            version.file_sha256 = file_sha
            version.include_in_export = version_num == 1

        artwork.current_version_id = version.id

        run = ValidationRun(
            artwork_version_id=version.id,
            extraction_method=ExtractionMethod(extraction.extraction_method),
            overall_ocr_confidence=(
                Decimal(str(round(extraction.overall_ocr_confidence, 3)))
                if extraction.overall_ocr_confidence is not None
                else None
            ),
            raw_extraction=extraction.to_dict(),
            rule_engine_version=settings.rule_engine_version,
            status=ValidationRunStatus.COMPLETED if extraction.spans else ValidationRunStatus.FAILED,
            error_summary="; ".join(extraction.warnings) if extraction.warnings else None,
            started_at=started_at,
            finished_at=finished_at,
        )
        db.add(run)
        db.flush()

        results_summary.append(
            {
                "file": file_path.name,
                "version": version_num,
                "product": product.product_code,
                "panels": extraction.panels_detected,
                "spans": len(extraction.spans),
                "confidence": (
                    round(extraction.overall_ocr_confidence, 3)
                    if extraction.overall_ocr_confidence is not None
                    else None
                ),
                "mrp_box": extraction.mrp_box_bbox is not None,
                "review_flag": extraction.review_flag,
            }
        )

    db.commit()
    return results_summary


def main() -> int:
    target_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO_ROOT / "data" / "artworks"
    if not target_dir.is_dir():
        print(f"ERROR: directory not found: {target_dir}", file=sys.stderr)
        return 1

    with SessionLocal() as db:
        summary = run_batch(db, target_dir)

    print(f"Extracted {len(summary)} artwork file(s) from {target_dir}:")
    for row in summary:
        print(
            f"  {row['file']:<42} v{row['version']} {row['product']} "
            f"panels={row['panels']} spans={row['spans']} conf={row['confidence']} "
            f"mrp_box={row['mrp_box']} flag={row['review_flag']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
