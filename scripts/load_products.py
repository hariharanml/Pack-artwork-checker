"""CLI script to idempotently load data/product_master.csv into the products table.

Usage:
    python scripts/load_products.py [path/to/product_master.csv]
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import SessionLocal
from app.products.loader import ProductCSVError, load_product_master_file

DEFAULT_CSV_PATH = REPO_ROOT / "data" / "product_master.csv"


def main() -> int:
    csv_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CSV_PATH
    if not csv_path.exists():
        print(f"ERROR: file not found: {csv_path}", file=sys.stderr)
        return 1

    with SessionLocal() as db:
        try:
            summary = load_product_master_file(db, csv_path, strict=True)
            db.commit()
        except ProductCSVError as exc:
            db.rollback()
            print(f"ERROR: {exc}", file=sys.stderr)
            for err in exc.errors:
                print(f"  row {err.get('row')}: {err.get('error')}", file=sys.stderr)
            return 1

    print(
        f"Loaded {summary.total} products from {csv_path}: "
        f"{summary.inserted} inserted, {summary.updated} updated, {summary.unchanged} unchanged."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
