# BUILD_LOG — Pack Artwork Checker & Version Tracker

**Project:** Discover Pilgrim AI Intern Take-Home Challenge — Track 03 ("Pack artwork checker")  
**Deadline:** Monday, December 21, 2026, 11:59 PM IST  
**Live URL:** https://pack-artwork-checker-ait8.onrender.com  
**Repo:** https://github.com/hariharanml/Pack-artwork-checker  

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
  [ Product Master CSV ] ──► csv.DictReader (utf-8-sig, CRLF, Decimal, unit check)
                                     │
                                     ▼
                           [ product_master table ]
                                     │
  [ Artwork PDF / PNG ]              │
          │                          │
          ▼                          │
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 1. Extraction Pipeline (app/extraction/)                            │
  │    - Text-layer PDF ──► PyMuPDF (fitz/pymupdf) spans + bbox + font  │
  │    - Scanned PDF / PNG ──► OpenCV panel segmentation (front/back)   │
  │                            + bordered MRP-box contour crop (3x)     │
  │                            + lazy-loaded PaddleOCR mobile (v5)      │
  │                            + dual ink cap-height calibration        │
  │    - Zero autocorrect (raw text preserved verbatim)                 │
  └──────────────────────────────┬──────────────────────────────────────┘
                                 ▼
                    [ validation_runs (raw_extraction) ]
                                 │
                                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 2. Deterministic Rule Engine (app/rules/)                           │
  │    - Pure Python (no DB, no UI, no LLM, no network, no artwork IDs) │
  │    - Product matcher (word-boundary + fuzzy, ambiguous -> REVIEW)   │
  │    - R1.1–R1.12 Mandatory disclosures & formats                     │
  │    - R2.1–R2.2 Legibility ratio & heading spelling                  │
  │    - R3.1–R3.3 Claims (approved_claims pre-check + lexicons)        │
  │    - Root-cause + span deduplication (finding.rule_ids unioned)     │
  └──────────────────────────────┬──────────────────────────────────────┘
                                 │
            ┌────────────────────┴────────────────────┐
            ▼                                         ▼
  [ Findings & CSV Export ]                 [ 5-Stage Workflow + Audit ]
  - output/check_results.csv (A01–A12)      - Backend RBAC state machine
  - A02_v2 excluded via include_in_export   - SHA-256 hash chain (prev_hash)
  - Generated directly from finding.rule_ids - Resend HTTP outbox (non-blocking)
