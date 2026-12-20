"""CLI script to generate output/check_results.csv from persisted DB records.

Usage:
    python scripts/export_check_results.py [output/check_results.csv]
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import SessionLocal
from app.exports.csv_export import build_check_results_rows, render_check_results_csv

DEFAULT_OUTPUT_PATH = REPO_ROOT / "output" / "check_results.csv"


def main() -> int:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUTPUT_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with SessionLocal() as db:
        rows = build_check_results_rows(db, persist_missing=True)
        db.commit()

    csv_text = render_check_results_csv(rows)
    out_path.write_text(csv_text, encoding="utf-8", newline="")

    unique_artworks = sorted({r[0] for r in rows})
    print(f"Wrote {len(rows)} row(s) across {len(unique_artworks)} artwork(s) to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
