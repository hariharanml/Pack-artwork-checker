# BUILD_LOG — Pack Artwork Checker & Version Tracker

**Project:** Discover Pilgrim AI Intern Take-Home Challenge — Track 03 ("Pack artwork checker")  
**Deadline:** Monday, December 21, 2026, 11:59 PM IST  
**Repo:** `https://github.com/hariharanml/Pack-artwork-checker`

---

## 1. Problem Statement & Target User

Cosmetic and FMCG brands print regulated packaging artworks across multiple SKUs and revisions. Manual proofreading regularly misses small but costly compliance defects: wrong MRP values, missing net quantity or wrong unit classes, missing `"Inclusive of all taxes"` wording, truncated manufacturing/expiry details, missing licence/customer-care fields, typos in product names/headings/ingredients, and banned medical or absolute claims.

**Primary Users:**
- **Packaging / Brand Ops:** Uploads artwork PDFs/PNGs, reviews deterministic rule findings, submits revised versions (`v1` → `v2`).
- **Regulatory / Legal Reviewer:** Reviews flagged mandatory disclosures, legibility measurements, and claim advisories (`REQUIRES_HUMAN_LEGAL_REVIEW`).
- **Approver / Admin:** Advances artworks through the 5-stage sign-off workflow, manages `product_master.csv` imports, and exports audit-ready CSV reports.

---

## 2. Architecture & Data Flow

```text
[Product Master CSV]
  └─ csv.DictReader (utf-8-sig, CRLF, Decimal, unit checks)
       └─ product_master table
                     │
[Artwork PDF / PNG] ─┤
                     ▼
1. Extraction Pipeline (app/extraction/)
   - Text-layer PDF: PyMuPDF spans, bounding boxes, font metadata
   - Scanned PDF / PNG: OpenCV front/back panel segmentation
   - Bordered MRP-box contour crop (3×)
   - Lazy-loaded PaddleOCR mobile (v5)
   - Dual ink cap-height calibration
   - Zero autocorrect: preserve raw extracted text
                     │
                     ▼
        validation_runs (raw_extraction)
                     │
                     ▼
2. Deterministic Rule Engine (app/rules/)
   - Pure Python: no DB, UI, LLM, network, or artwork IDs
   - Word-boundary + fuzzy product matcher; ambiguous → REVIEW
   - R1.1–R1.12: Mandatory disclosures and formats
   - R2.1–R2.2: Legibility ratio and heading spelling
   - R3.1–R3.3: Claims, approved_claims pre-check, lexicons
   - Root-cause + span deduplication; union finding.rule_ids
                     │
          ┌──────────┴────────────┐
          ▼                       ▼
Findings & CSV Export      5-Stage Workflow + Audit
- check_results.csv        - Backend RBAC state machine
- A01–A12 base art         - SHA-256 chain (prev_hash)
- A02_v2 excluded          - Resend HTTP outbox (Module 8 target)
- Structured rule_ids
```

---

## 3. Key Architectural Decisions

- **FastAPI + Jinja2/HTMX:** Single lightweight Python service that renders interactive server-side views without a separate SPA build pipeline.
- **Argon2id Password Hashing:** Authenticated session accounts alongside server-side sessions, CSRF protection (`verify_csrf`), and strict role-based access control.
- **Real Hash-Chained Audit Log from Day 1:** Immutable audit events linked via SHA-256 (`prev_hash`) implemented early in Module 2 so every import, validation run, and workflow transition is tamper-evident.
- **PyMuPDF-First + Lazy-Loaded Mobile PaddleOCR:** Text-layer PDFs extract directly via `pymupdf` (`confidence=1.0`) without OCR weights. PaddleOCR (`PP-OCRv5_mobile_det` + `en_PP-OCRv5_mobile_rec`) loads lazily for raster fallback with `OMP_NUM_THREADS=1` to target Render's 512 MB memory constraint.
- **MRP Normalizer for OCR Artifacts:** Inserts missing spaces between MRP and Rs/₹ (handles `MRPRs 649.00`), accepts `MRP Rs.`, `MRP ₹`, and OCR-split `Rs s 499`, and strips `.00` trailing zeros before numeric comparison to product master.
- **Root-Cause + Span Deduplication:** One finding per root cause per text span. Overlapping rules on the same token/phrase union their `rule_ids` (e.g., `PRODUCT_NAME_MISMATCH [R1.1, R2.2]`, `BANNED_MEDICAL_CLAIM [R3.1, R3.2]`, `BANNED_ABSOLUTE_CLAIM [R3.1, R3.3]`). Distinct locations remain separate rows.
- **R1.4 Independent of R2.1:** Unmeasurable or tiny MRP font sizes never suppress `MISSING_INCLUSIVE_OF_TAXES`.
- **Ink Cap-Height Calibration for R2.1:** `measure_ink_heights()` (`cap_height_px`) normalizes glyph heights across differently scaled crops (e.g., 3× upscaled MRP box vs. standard back panel). Ratio `>= 1.0` passes; `< 1.0` with confidence `>= 0.70` fails; unmeasurable or low-confidence text yields `FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED`.
- **Zero Autocorrect:** Raw extracted text is never spell-corrected before comparison so typos like `Niacinamde` and `DIRECTONS` survive verbatim in evidence.
- **`include_in_export` Flag:** Base revisions (`version_number == 1`) use `include_in_export=True`, while later revisions (`A02_v2`) use `False`, so exports reflect the 12 base artworks (`A01–A12`).
- **CSV Generated from `finding.rule_ids`:** Report rows are serialized from structured `RuleFinding` objects (`rule_ids`, `error_type`, `detail`, `evidence`) rather than hardcoded strings or artwork lookup tables.
- **Resend Email Outbox (Module 8 Contract / Pending Integration):** Approval notifications are planned to be written to `notification_outbox` inside the workflow state-change DB transaction, then flushed post-commit via FastAPI `BackgroundTasks` or `scripts/flush_outbox.py`. HTTP failures must not roll back workflow state; `POST /admin/notifications/retry` is planned to re-enqueue failed rows.

---

## 4. Edge Cases Handled & Self-Found

- **A02 OCR Artifact (`Rs s 499`):** Handled OCR-split currency tokens in `normalizer.py` so A02 v1 triggers `MRP_MISMATCH [R1.3]` (499 vs. 449) and A02 v2 passes cleanly (`NONE`).
- **A07 Three Distinct Typos:** Real-data inspection caught 3 genuine typos in the A07 PNG: front title typo (`PRODUCT_NAME_MISMATCH [R1.1, R2.2]`), back-panel `Niacinamde` ingredient typo (`SPELLING_ERROR [R1.11, R2.2]`), and `DIRECTONS` heading typo (`SPELLING_ERROR [R2.2]`).
- **A11 Tiny MRP (Ratio ~0.50–0.55):** Targeted 3× MRP-box contour crop captured `MRPRs 649.00` without a false `MRP_MISMATCH`, while independently flagging `MRP_TEXT_TOO_SMALL [R2.1]` (ratio 0.55 < 1.0, confidence = 0.98) and `MISSING_INCLUSIVE_OF_TAXES [R1.4]`.
- **Partial Panel Guard:** Single-panel or ambiguous segmentations emit `PARTIAL_PANEL` and short-circuit downstream missing-field checks to avoid false `MISSING_*` floods.
- **Ambiguous Product Match:** Token/fuzzy matching ties or inadequate separation produce `PRODUCT_MATCH_AMBIGUOUS` (`REVIEW_REQUIRED`) rather than a guess.
- **CRLF / UTF-8 BOM / Quoted Commas in CSV:** `app/products/loader.py` uses `utf-8-sig`, `newline=""`, and `csv.DictReader`, splitting `ingredients_in_order` and `approved_claims` on `;` while preserving internal commas (e.g., `"Lightweight, non-sticky"`, `"PA++++, broad spectrum"`).
- **Malformed CSV Rows:** Row-level validation catches missing required columns, duplicate `product_code`, invalid units (`ml/l/g/kg`), and invalid `mrp_inr` (`Decimal`), returning structured 422 errors.
- **No Artwork IDs in `app/`:** Product matching, rule evaluation, and export logic contain no hardcoded A01–A12 IDs; expected ground truth stays in `tests/`.

---

## 5. What Didn't Work / AI Corrections

- **Paddle 3.3.1 oneDNN/PIR Bug & Heavy Default Model:** PaddleOCR 3.8 defaulted to the heavier `PP-OCRv6_medium_rec` model and crashed under Paddle 3.3.1 oneDNN/PIR. Fixed by pinning `PP-OCRv5_mobile_det` + `en_PP-OCRv5_mobile_rec` with `enable_mkldnn=False`, `FLAGS_use_onednn=0`, and `FLAGS_enable_pir_api=0` (~8 s/panel on 1 CPU thread).
- **A07 OCR Misread Corrected After Visual Check:** Initial expectation was 2 A07 findings. Visual/raw-span verification confirmed `Niacinamde` in the back-panel ingredients as well as the front product name typo and `DIRECTONS` (3 valid findings).
- **“red” inside “reduce” Product-Match Tie Bug:** Substring matching made A07 tie against P1 (`Red Vine`) because `red` appeared inside `reduce`. Word-boundary tokenization plus `SequenceMatcher` fuzzy matching resolved A07 → P3.
- **`fitz` Import Warning:** Switched from `import fitz` to `import pymupdf as fitz` in `app/extraction/extractor.py`.
- **Resend Retry / Outbox Tuning:** Record exponential-backoff tuning (5xx/timeout retries only, no retry on 4xx) once Module 8 tests complete.

---

## 6. Known Limitations

- **Test Coverage Not Measured:** `pytest-cov` is not installed in `.venv`, so line/branch coverage percentages are not reported.
- **Physical Print / Tactile / Color Out of Scope:** Braille embossing, physical print DPI/halftones, varnish/foil layers, and Delta-E color tolerances cannot be evaluated from digital PNG/PDF uploads.
- **Untested Asset Variants:** CMYK-mode PDFs, outlined/vectorized text paths (no embedded text layer), and transparent-background PNGs have not yet been tested.
- **PostgreSQL Trigger Not Exercised Locally:** Local development uses SQLite; PostgreSQL-specific audit immutability behavior requires testing against Supabase/Postgres.
- **Email Delivery Scope:** Live inbox delivery edge cases remain bounded to Resend sandbox/test configuration (`onboarding@resend.dev` where applicable) unless verified end-to-end; Module 8 integration is pending.

---

## 7. Running Cost Estimate

| Component | Tier / Mode | Estimated Monthly Cost |
|---|---|---|
| Web Hosting (Render) | Free / Starter | ₹0 / month (free tier) |
| Database & Storage (Supabase) | Free tier | ₹0 / month |
| Transactional Email (Resend) | Free tier | ₹0 / month |
| OCR Engine (PaddleOCR) | Local CPU mobile models (`PP-OCRv5_mobile_*`) | ₹0 / month |
| LLM API Spend | None (100% deterministic rule engine) | ₹0 / month |
| **Total** | **Free-tier target** | **~₹0 / month** |

*Estimate only; actual costs depend on service eligibility, usage, and deployment configuration.*

---

## 8. Required Output Files

- **`output/check_results.csv`:** Base artworks (`A01–A12`), with `A02_v2` excluded via `include_in_export=False`; columns `artwork,error_type,detail`; one row per finding, `NONE` for clean artworks (`A01`, `A08`, `A12`), and rule IDs cited in every detail. Generated by `scripts/export_check_results.py`. Confirm the exact row count against the exported file before final submission.
- **`BUILD_LOG.md`:** This document.

---

## 9. Testing Summary

- **Reported result:** 58 pytest tests passing (Modules 1–7), covering:
  - **Auth:** Login success/failure, session cookie flags (HttpOnly/Secure/SameSite), RBAC 403, CSRF 403, logout revocation, seed idempotency.
  - **Product master:** 8 products load, CRLF/BOM/quoted commas, net quantity/MRP normalization, idempotent upsert, malformed row rejection, admin+CSRF import gate.
  - **Extraction:** PyMuPDF text layer without loading OCR, panel/MRP-box detection, blank image → `OCR_UNREADABLE`, partial panel, no autocorrect, A01/A03/A11 real extraction.
  - **Rule engine:** R1.1–R1.12, R2.1–R2.2, R3.1–R3.3 with A01–A12 ground-truth fixtures (A07 = 3 rows, A04 = 2 merged rows with R3.1, A10 = 4 distinct rows, A11 = 2 independent rows); R2.1 ratio boundary (1.0 / 0.99 / None), approved-claims exemption, ambiguous product match, partial panel.
  - **CSV:** Exact ground truth, details derived from `finding.rule_ids`, no hardcoded artwork IDs in `app/`, export endpoint auth, fresh-run reproduction matching committed CSV.
  - **Workflow:** W01–W15 (happy path, out-of-order, skipped, wrong role, self-approval, duplicate, stale lock, reject with/without comment, new-version reset, single `READY_TO_PRINT`); audit chain tamper/delete/reorder detection; concurrent approval race (one succeeds, one 409).
- **Coverage:** Not measured (`pytest-cov` not installed); tests use explicit behavioral assertions.
- **Locations:** Tests in `tests/`, ground-truth fixtures in `tests/fixtures/` (not `app/`).

---

## 10. Submission & Reviewer Access

- **Live URL:** Add after Render deploy (Module 10).
- **Repo:** `https://github.com/hariharanml/Pack-artwork-checker` (public).
- **Reviewer logins:** Submit through the challenge portal's reviewer-access field only, never in this repo. Seed one account per role: uploader, design_lead, brand_manager, regulatory, quality, print_vendor, admin.
- **Local dev credentials:** `seed_credentials.local.txt` (gitignored; do not commit).
- **Screen recording:** 3–5 min walkthrough: upload v1 → reject with comment → upload v2 → approve through all 5 stages → version history and audit verification → unseen artwork upload → CSV export.
