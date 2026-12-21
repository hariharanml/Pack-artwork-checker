# BUILD_LOG — Pack Artwork Checker & Version Tracker

**Project:** Discover Pilgrim AI Intern Take-Home Challenge — Track 03 ("Pack artwork checker")  
**Repository:** https://github.com/hariharanml/Pack-artwork-checker  
**Live demo:** https://pack-artwork-checker-ait8.onrender.com  
**Required output:** `output/check_results.csv`

---

## 1. Problem Statement & Target User

Cosmetic and FMCG brands print regulated packaging artworks across many SKUs and revisions. Today proofing happens over WhatsApp and email: files get lost in chats, nobody knows which version is final, and each round of changes takes days. A missing mandatory detail, such as net quantity, MRP, “Inclusive of all taxes”, manufacturer's address, or licence number, or a banned claim can block sale and trigger expensive reprints.

**Primary users**
- **Packaging / Brand Ops:** Upload PDFs/PNGs, review deterministic findings, submit revised versions (v1 → v2).
- **Regulatory / Legal Reviewer:** Inspect mandatory disclosures, legibility measurements and claim advisories (`REQUIRES_HUMAN_LEGAL_REVIEW`).
- **Approver / Admin:** Advance the five-stage sign-off, import product master, export audit-ready reports.

**Goal:** Show what is wrong and where, preserve who approved/rejected each version and why, show pending approvers and durations, and make history tamper-evident. The checker never marks an artwork ready to print; only all five human approvals can do that.

## 2. Architecture & Data Flow

Four paths converge on Supabase: (A) upload/version, (B) extraction and deterministic checking, (C) human approval with hash-chained audit, (D) dashboard/export/audit verification.

```mermaid
flowchart TB
    subgraph INPUT[External actors and data]
      MASTER["product_master.csv · 8 products"]
      ART["13 PNG assets · A01–A12 and A02_v2"]
      PEOPLE["Uploader · five reviewers · admin"]
      EMAIL["Resend email API"]
    end
    subgraph APP["FastAPI · Jinja2/HTMX · JSON API"]
      LOAD["POST /products/import · upsert by product_code"]
      UPLOAD["Upload or create version · UUID file · MIME/15 MB cap"]
      EXTRACT["PyMuPDF text layer OR OpenCV + lazy PaddleOCR"]
      RAW["Persist raw spans, bbox, confidence and heights"]
      MATCH["Product match · word-boundary/fuzzy · ambiguity review"]
      RULES["R1.1–R1.12 mandatory · R2.1–R2.2 legibility · R3.1–R3.3 claims"]
      DEDUPE["Deduplicate by root cause/span · union rule_ids"]
      FLOW["Submit → design lead → brand manager → regulatory → quality → print vendor"]
      READY["READY_TO_PRINT · prior ready version SUPERSEDED"]
      AUDIT["Append-only audit_events · SHA-256 prev_hash → this_hash"]
      OUTBOX["Transactional notification_outbox · post-commit flush"]
      READ["Dashboard · artwork detail · CSV export · audit verify"]
    end
    DB[("Supabase PostgreSQL · 10 tables")]
    MASTER --> LOAD --> DB
    ART --> UPLOAD --> DB
    UPLOAD --> EXTRACT --> RAW --> DB
    RAW --> MATCH --> RULES --> DEDUPE --> DB
    PEOPLE --> FLOW --> READY --> AUDIT --> DB
    FLOW --> AUDIT
    AUDIT --> OUTBOX --> EMAIL --> PEOPLE
    DB --> READ --> PEOPLE
    DEDUPE --> READ
```

**Ten database tables:** `users`, `sessions`, `products`, `artworks`, `artwork_versions`, `validation_runs`, `findings`, `approvals`, `audit_events`, `notification_outbox`.

**Ingestion and validation**
1. Load `product_master.csv` once or via admin import, upserting `product_code`. Product specs (name, net quantity, MRP, ingredient order, approved claims) come from DB, not hardcoded app values.
2. A new upload creates v1 with `include_in_export=True`. v2+ uses `include_in_export=False`, supersedes the previous in-progress version, and resets approvals.
3. Text-layer PDFs use PyMuPDF with exact fonts/bounding boxes and confidence 1.0. Raster/scanned inputs use OpenCV panel/MRP crop plus lazy mobile PaddleOCR. Store evidence verbatim in `validation_runs.raw_extraction`; no autocorrect.
4. An ID-agnostic, deterministic Python rules engine checks mandatory declarations, legibility, and claims. Ambiguous matches require review. Dedupe overlapping rules for the same root cause/span while preserving distinct occurrences.
5. Export `output/check_results.csv`, including A01–A12, excluding A02_v2.

**Approval and audit**
- Five ordered reviewers: `design_lead` → `brand_manager` → `regulatory` → `quality` → `print_vendor`.
- Role/stage match, uploader≠approver, nonempty rejection reason, and optimistic `lock_version` checks are enforced by backend logic.
- Only one version per artwork may be `READY_TO_PRINT` (partial unique index).
- Every state transition and its audit row occur in the **same database transaction**. Audit hash input: `prev_hash | seq | event_type | entity | actor | canonical_json | created_at`; PostgreSQL trigger prevents audit updates/deletes.
- `/audit/verify` recomputes hashes and returns `valid`, `checked_count`, and optionally `broken_at_seq`.
- Notification outbox rows are committed with workflow state; HTTP delivery happens post-commit. Resend failure does not undo approvals.

**Primary routes**

| Route | Purpose |
|---|---|
| `GET /dashboard` | Artwork list and pending approvals |
| `GET /artworks/new` | Upload form |
| `POST /artworks/upload` | Save file, create v1, extract/check, submit to stage 1 |
| `GET /artworks/{id}` | Artwork preview, findings, versions, approval panel, timeline |
| `POST /artworks/{id}/versions` | New version; reset workflow |
| `POST /versions/{id}/submit` | DRAFT / VALIDATED / REJECTED → IN_REVIEW |
| `POST /versions/{id}/approve` | Current-stage approval with role/lock checks |
| `POST /versions/{id}/reject` | Reject with required comment |
| `GET /versions/{id}/file` | Auth-proxied artwork preview |
| `GET /audit` | Audit page (regulatory, quality, admin) |
| `GET /audit/verify` | Validate hash chain |
| `GET /exports/check-results.csv` | Authenticated CSV export |
| `POST /products/import` | Admin-only product master import |
| `POST /admin/notifications/retry` | Retry FAILED notification outbox rows |

## 3. Key Decisions

- **FastAPI + Jinja2/HTMX:** Single Python service and deploy, no separate SPA build.
- **Deterministic checks, no LLM:** Rules must be explainable. Any future semantic-claim matching remains advisory (`REQUIRES_HUMAN_LEGAL_REVIEW`) and cannot overrule deterministic checks.
- **PyMuPDF first, mobile PaddleOCR fallback:** `PP-OCRv5_mobile_det` + `en_PP-OCRv5_mobile_rec`; `enable_mkldnn=False`, disable oneDNN/PIR, `OMP_NUM_THREADS=1` for limited memory.
- **No autocorrect:** OCR evidence such as `Niacinamde` and `DIRECTONS` remains intact; normalize only whitespace/smart quotes.
- **Root-cause/span deduplication:** One finding can carry multiple IDs; distinct text locations remain distinct findings.
- **Independent rules:** R1.4 missing inclusive-of-taxes fires even when R2.1 font height cannot be measured.
- **Ink cap-height calibration:** `measure_ink_heights()` estimates `cap_height_px` despite differently scaled crops. Ratio ≥1.0 PASS; <1.0 with confidence ≥0.70 FAIL; unmeasurable gets `FONT_SIZE_UNMEASURABLE_REVIEW_REQUIRED`.
- **Stable export scope:** `include_in_export=True` for v1, False for v2+, so A02_v2 is history, not a separate benchmark asset.
- **Shared source of rule IDs:** CSV writes from `RuleFinding.rule_ids`, the same data shown in UI.
- **Hash-chain + append-only events:** SHA-256 hashes and PostgreSQL immutability trigger protect audit history.
- **Nonblocking Resend outbox:** Enqueue transactionally, flush after commit, mark sending errors FAILED.
- **Security:** Argon2id hashes, server-side HttpOnly/Secure/SameSite=Lax session cookies, per-session CSRF, role checks, uploader separation.
- **ID-agnostic app:** A01–A12 literals appear in `data/` and `tests/`, not `app/`.

## 4. Edge Cases Handled & Self-Found

| Case | Handling |
|---|---|
| A02 OCR `Rs s 499` / missing space | Normalize spacing between MRP and Rs/₹ and strip `.00` for number comparison; v1 flags `MRP_MISMATCH [R1.3]` (499 vs 449), v2 clean. |
| A07 three typos | Front `10% Niacinamde Face Serum`: `PRODUCT_NAME_MISMATCH [R1.1, R2.2]`; back ingredient `Niacinamde`: `SPELLING_ERROR [R1.11, R2.2]`; back `DIRECTONS`: `SPELLING_ERROR [R2.2]`. Separate spans, three rows. |
| A11 tiny MRP | 3× MRP crop reads `MRPRs 649.00` without false price mismatch; `MRP_TEXT_TOO_SMALL [R2.1]` (ratio ≈0.50–0.55, confidence 0.98) and separately `MISSING_INCLUSIVE_OF_TAXES [R1.4]`. |
| Partial panel | `PARTIAL_PANEL`; suppress downstream missing-panel floods. |
| Ambiguous product | `PRODUCT_MATCH_AMBIGUOUS` / REVIEW_REQUIRED; never guess. |
| CSV BOM, CRLF, quoted commas | `utf-8-sig`, `newline=""`, `csv.DictReader`; semicolon-split ingredients and claims, preserve internal commas. |
| Malformed master rows | Structured 422 for columns, duplicate codes, invalid units outside ml/l/g/kg, invalid `mrp_inr`. |
| Accidental hardcoded IDs | Grep test rejects A01–A12 literals under `app/`. |
| OCR typos | Synthetic `Niacinamde` fixture remains verbatim. |
| Clean A01/A08/A12 | One `NONE` row each, no false positives. |
| A04 overlapping claim tokens | `Cures hair fall in 2 weeks` → `BANNED_MEDICAL_CLAIM [R3.1, R3.2]`; `100% guaranteed results` → one `BANNED_ABSOLUTE_CLAIM [R3.1, R3.3]`. |
| A10 missing manufacturer data | Separate `MISSING_MANUFACTURER_NAME`, `MISSING_MANUFACTURER_ADDRESS`, `MISSING_LICENCE_NUMBER`, `MISSING_CUSTOMER_CARE`. |

**CSV contract:** `output/check_results.csv` has 20 rows for 12 base artworks (A01–A12), columns exactly `artwork,error_type,detail`; three clean assets have `NONE` rows; A02_v2 is excluded; rule IDs appear in each finding detail; stable chronological/ID-independent deterministic sort. Regeneration from a fresh run was compared with the committed file with an empty diff.

## 5. What Didn't Work / AI Corrections

1. **Paddle 3.3.1 oneDNN/PIR crash and heavy default model:** PaddleOCR 3.8 selected `PP-OCRv6_medium_rec`. Pin mobile PP-OCRv5 detection/recognition and disable oneDNN/PIR (`FLAGS_use_onednn=0`, `FLAGS_enable_pir_api=0`), giving approximately 8 seconds per panel on one CPU thread.
2. **A07 expected two errors initially:** Raw OCR and visual inspection showed three: the misspelled ingredient on the back was separate from the front title and `DIRECTONS` heading.
3. **Substring match of `red` in `reduce`:** Made A07 tie with P1 (Red Vine). Word-boundary tokens and `SequenceMatcher` fuzzy matching resolved A07 to P3.
4. **PyMuPDF warning:** Replaced `import fitz` with `import pymupdf as fitz`.
5. **Resend failure testing:** Retry 5xx/network errors with exponential backoff (max two retries), don't retry 4xx. Mocked 500 and timeout leave approval/audit valid; absent `RESEND_API_KEY` marks FAILED safely.
6. **Render Python wheel mismatch:** Default Python 3.14 lacked compatible numpy/paddle wheels. Pin `PYTHON_VERSION=3.12.10`.
7. **Render-to-Supabase IPv6:** Direct Supabase host unreachable from IPv4-only Render free service. Switched `DATABASE_URL` to IPv4-compatible Supabase Session Pooler port 5432.
8. **Session cookie test isolation:** Local `SESSION_COOKIE_SECURE=false` broke expected Secure attribute assertions. Fixture forces true and clears configuration cache; companion test checks both states.
9. **Raster upload HTTP 502 on free Render:** PaddleOCR's ~300–500 MB RAM startup can exceed 512 MB; pre-seed findings in Supabase; light text-layer-PDF uploads work; document PNG/JPEG upload limitation.

## 6. Known Limitations

- **Render free OCR RAM:** 512 MB cap; raster PNG/JPEG upload may OOM with HTTP 502. Pre-seeded findings and text-layer PDFs are the reliable demo path.
- **Ephemeral upload files:** Local `uploads/` filenames are UUID-based with MIME allowlist (PNG/JPEG/PDF), path traversal protection and 15 MB limit, but Render free restarts/redeploys erase them. Supabase DB persists. Durable previews would require Supabase Storage or re-upload.
- **Test coverage percentage:** Not measured because `pytest-cov` is not installed; 65+ behavioral tests pass.
- **Out of scope:** Braille/tactile checks, print DPI/halftones, foil/varnish, Delta-E color tolerances; multi-tenant SSO/OAuth.
- **Untested assets:** CMYK PDFs, outlined/vector-only text with no text layer, transparent PNGs.
- **Local database mismatch:** Local SQLite doesn't execute PostgreSQL audit immutability triggers; those are only relevant on Supabase/PostgreSQL.
- **Live email verification:** Resend HTTP behavior tested with mocks; sender `onboarding@resend.dev`; production inbox verification beyond sandbox not covered.

## 7. Running Cost Estimate

| Component | Tier | Estimated monthly cost |
|---|---|---:|
| Render web hosting | Free Web Service | ₹0 |
| Supabase database/storage | Free | ₹0 |
| Resend transactional email | Free | ₹0 |
| Mobile PaddleOCR | CPU, local model | ₹0 |
| LLM API | None; deterministic engine | ₹0 |
| **Total** | | **~₹0/month** |

The figures above are the project's stated free-tier assumptions, not a guarantee of ongoing pricing or availability.

## 8. Required Output Files

- **`output/check_results.csv`:** Exactly `artwork,error_type,detail`; 20 rows across A01–A12; `NONE` for A01/A08/A12; A02_v2 excluded by export flag; rule IDs included in finding detail. Generated with `scripts/export_check_results.py` and compared with committed output (empty diff).
- **`BUILD_LOG.md`:** This architecture, design decisions, fixes, limitations, test summary and reviewer guide.

## 9. Testing Summary

**65+ pytest tests passing (Modules 1–9); coverage percentage not measured.** Assertions cover:

- **Auth:** Correct/incorrect login, HttpOnly/Secure/SameSite cookie attributes, role-based 403, CSRF 403, logout, seed idempotency and Secure toggle.
- **Product master:** Eight-row import, BOM/CRLF/quoted commas, quantity/MRP normalization, idempotent upsert, bad row 422, admin/CSRF gates.
- **Extraction:** PyMuPDF text-layer processing without OCR load, MRP/panel detection, blank-image `OCR_UNREADABLE`, partial panel, preservation of raw typos, A01/A03/A11 real-image extraction.
- **Rule engine:** R1.1–R1.12, R2.1–R2.2, R3.1–R3.3; A07 three spans, A04 merged-claim findings, A10 four omissions, A11 two independent faults; ratio boundaries 1.0/0.99/None, approved-claim exception, ambiguous match, partial panel.
- **CSV:** Fixtures versus exact ground truth, rule IDs in detail derived from `finding.rule_ids`, ID-agnostic app, authenticated export, reproducible committed CSV.
- **Workflow:** W01–W15 for valid path, wrong/out-of-order/skipped stages, self/duplicate approval, stale locks, rejection comment requirement, v2 reset, single ready version, audit tamper/delete/reorder detection, simultaneous approval race (one success, one 409).
- **Notifications (Module 8):** Sent after approval; mocked HTTP 500/timeout do not rollback workflow; 4xx is not retried; absent API key fails safely; admin retries; rejection notification targets uploader.
- **UI (Module 9):** Auth redirects, CSRF and MIME validation (403/422), upload-to-validation-to-approval/rejection-to-v2, timeline, audit RBAC and verify indication, no forbidden hardcoded IDs in `app/` or templates.

Tests reside in `tests/`; ground truth in `tests/fixtures/`, not the application code.

## 10. Submission & Reviewer Access

- **Live URL:** https://pack-artwork-checker-ait8.onrender.com
- **Public repo:** https://github.com/hariharanml/Pack-artwork-checker
- **Deploy:** One Render Web Service, `pip install -r requirements.txt`, then `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Set `PYTHON_VERSION=3.12.10`. Service configured in Render dashboard, no `render.yaml`.
- **Persistence:** Supabase PostgreSQL via IPv4 Session Pooler; Resend as HTTP email integration.
- **Credentials:** Reviewer accounts provided **only** through challenge portal's reviewer-access field, never in public repo. Seeded roles: uploader, design_lead, brand_manager, regulatory, quality, print_vendor, admin. Local `seed_credentials.local.txt` is gitignored.
- **Seed data:** 12 base artworks A01–A12 plus A02_v2 in Supabase.
- **Review path:** Open `/dashboard`, select artwork for findings/version history/approval panel, access `/audit` as regulatory/quality/admin and click Verify chain, and download `/exports/check-results.csv`.

---

*Prepared from the project build notes supplied for this submission.*
