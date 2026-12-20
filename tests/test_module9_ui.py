"""Module 9 tests: Jinja2 UI, upload, findings, version history, approvals, audit page, CSRF, RBAC."""

from __future__ import annotations

import io
import re
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.security import hash_password
from app.config import get_settings
from app.db import Base, get_db
from app.extraction.models import ExtractedSpan, ExtractionResult
from app.main import create_app
from app.models import Artwork, ArtworkVersion, Product, User, UserRole
from app.ui import routes as ui_routes

REPO_ROOT = Path(__file__).resolve().parent.parent


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (200, 200), (255, 255, 255))
    img.save(buf, format="PNG")
    return buf.getvalue()


def _fake_extraction(_path, conf_threshold: float = 0.70) -> ExtractionResult:
    return ExtractionResult(
        spans=[
            ExtractedSpan("FRONT", (10, 10, 60, 20), 10.0, "front", "pymupdf", 1.0),
            ExtractedSpan("UI Test Serum", (10, 50, 200, 80), 28.0, "front", "pymupdf", 1.0),
            ExtractedSpan("Mild formula", (10, 100, 160, 120), 16.0, "front", "pymupdf", 1.0),
            ExtractedSpan("BACK", (300, 10, 350, 20), 10.0, "back", "pymupdf", 1.0),
            ExtractedSpan("DIRECTIONS", (300, 40, 400, 55), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Apply daily.", (300, 65, 420, 80), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("INGREDIENTS", (300, 95, 410, 110), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Aqua.", (300, 120, 360, 135), 12.0, "back", "pymupdf", 1.0, cap_height_px=10.0),
            ExtractedSpan("CAUTION", (300, 150, 390, 165), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("External use only.", (300, 175, 440, 190), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Net Qty: 30 ml", (300, 210, 420, 225), 12.0, "back", "pymupdf", 1.0, cap_height_px=10.0),
            ExtractedSpan("MRP Rs 499.00 (Inclusive of all taxes)", (300, 235, 560, 250), 12.0, "back", "pymupdf", 1.0, cap_height_px=10.0),
            ExtractedSpan("Batch No.: B123", (300, 260, 420, 275), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Mfg. Date: 11/2026", (300, 285, 430, 300), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Use before: 10/2028", (300, 310, 430, 325), 12.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Manufactured by: Test Labs Pvt Ltd, Plot 1, City 400001", (300, 340, 620, 355), 11.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Mfg. Lic. No.: MH/COS/2026/001", (300, 365, 520, 380), 11.0, "back", "pymupdf", 1.0),
            ExtractedSpan("Customer care: care@example.com", (300, 390, 520, 405), 11.0, "back", "pymupdf", 1.0),
        ],
        panels_detected=["front", "back"],
        overall_ocr_confidence=1.0,
        extraction_method="pymupdf",
    )


@pytest.fixture()
def ui_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(ui_routes, "extract_artwork", _fake_extraction)

    # Isolate uploaded files inside tmp_path so tests leave repo clean.
    from app.ui import storage as ui_storage

    monkeypatch.setattr(ui_storage, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(ui_storage, "REPO_ROOT", tmp_path)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)
    app = create_app()

    def _override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    with TestingSession() as db:
        pwd = hash_password("TestPass!123")
        for role in UserRole:
            db.add(
                User(
                    email=f"{role.value}@example.com",
                    password_hash=pwd,
                    full_name=role.value.replace("_", " ").title(),
                    role=role,
                )
            )
        prod = Product(
            product_code="PU1",
            product_name="UI Test Serum",
            variant="",
            net_quantity="30 ml",
            net_qty_value=Decimal("30"),
            net_qty_unit="ml",
            mrp_inr=Decimal("499"),
            ingredients_in_order=["Aqua"],
            approved_claims=["Mild formula"],
        )
        db.add(prod)
        db.commit()
        product_id = str(prod.id)

    client = TestClient(app, base_url="https://testserver")
    yield client, TestingSession, product_id
    engine.dispose()
    get_settings.cache_clear()


def _login(client: TestClient, email: str) -> str:
    resp = client.post(
        "/auth/login",
        json={"email": email, "password": "TestPass!123"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def test_dashboard_and_root_require_login(ui_env) -> None:
    client, _, _ = ui_env
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    dash = client.get("/dashboard", follow_redirects=False)
    assert dash.status_code == 303
    assert dash.headers["location"] == "/login"

    _login(client, "uploader@example.com")
    assert client.get("/", follow_redirects=False).headers["location"] == "/dashboard"
    ok = client.get("/dashboard")
    assert ok.status_code == 200
    assert "Upload new artwork" in ok.text


def test_upload_detail_versions_and_approval_flow(ui_env) -> None:
    client, SessionMaker, product_id = ui_env
    csrf_up = _login(client, "uploader@example.com")

    # CSRF missing on upload -> 403
    no_csrf = client.post(
        "/artworks/upload",
        data={"product_id": product_id},
        files={"file": ("test.png", _tiny_png_bytes(), "image/png")},
    )
    assert no_csrf.status_code == 403

    # Bad MIME upload -> clean 422 HTML error banner, never 500
    bad_mime = client.post(
        "/artworks/upload",
        data={"product_id": product_id, "csrf_token": csrf_up},
        files={"file": ("evil.exe", b"not an image", "application/x-msdownload")},
    )
    assert bad_mime.status_code == 422
    assert "Unsupported file type" in bad_mime.text

    # Happy path upload -> 303 redirect to detail
    up = client.post(
        "/artworks/upload",
        data={"product_id": product_id, "display_label": "Demo Serum Pack", "csrf_token": csrf_up},
        files={"file": ("demo.png", _tiny_png_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert up.status_code == 303
    detail_url = up.headers["location"]
    assert detail_url.startswith("/artworks/")

    detail = client.get(detail_url)
    assert detail.status_code == 200
    assert "Demo Serum Pack" in detail.text
    assert "Stage 1" in detail.text
    assert "Design Lead" in detail.text
    assert "NONE" in detail.text  # clean findings banner

    # Dashboard lists the uploaded artwork
    dash = client.get("/dashboard")
    assert "Demo Serum Pack" in dash.text

    with SessionMaker() as db:
        art = db.execute(select(Artwork)).scalar_one()
        v1 = db.execute(select(ArtworkVersion).where(ArtworkVersion.artwork_id == art.id)).scalar_one()
        art_id, v1_id, v1_lock = str(art.id), str(v1.id), v1.lock_version

    # Auth-proxied preview works when logged in
    assert client.get(f"/versions/{v1_id}/file").status_code == 200

    # Uploader trying to approve own upload -> 403
    assert (
        client.post(
            f"/versions/{v1_id}/approve",
            data={"csrf_token": csrf_up, "lock_version": v1_lock},
        ).status_code
        == 403
    )

    # Wrong role trying Stage 1 -> 403
    csrf_pv = _login(client, "print_vendor@example.com")
    assert (
        client.post(
            f"/versions/{v1_id}/approve",
            data={"csrf_token": csrf_pv, "lock_version": v1_lock},
        ).status_code
        == 403
    )

    # Design lead approves Stage 1 -> Stage 2
    csrf_dl = _login(client, "design_lead@example.com")
    a1 = client.post(
        f"/versions/{v1_id}/approve",
        data={"csrf_token": csrf_dl, "lock_version": v1_lock, "comment": "Visuals OK"},
    )
    assert a1.status_code == 200
    assert a1.json()["current_stage"] == 2
    v1_lock = a1.json()["lock_version"]

    # Detail shows approval timeline entry with step duration
    detail_after = client.get(detail_url)
    assert "Visuals OK" in detail_after.text
    assert "APPROVED" in detail_after.text

    # Brand manager rejects without comment -> 422, with comment -> REJECTED
    csrf_bm = _login(client, "brand_manager@example.com")
    assert (
        client.post(
            f"/versions/{v1_id}/reject",
            data={"csrf_token": csrf_bm, "lock_version": v1_lock, "comment": "  "},
        ).status_code
        == 422
    )
    rej = client.post(
        f"/versions/{v1_id}/reject",
        data={"csrf_token": csrf_bm, "lock_version": v1_lock, "comment": "Update tagline"},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "REJECTED"

    # Upload new version v2 -> resets to Stage 1, both versions shown in history
    csrf_up = _login(client, "uploader@example.com")
    nv = client.post(
        f"/artworks/{art_id}/versions",
        data={"csrf_token": csrf_up},
        files={"file": ("demo_v2.png", _tiny_png_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert nv.status_code == 303
    detail_v2 = client.get(detail_url)
    assert "v1" in detail_v2.text and "v2" in detail_v2.text
    assert "Stage 1" in detail_v2.text


def test_audit_page_rbac_and_verify_banner(ui_env) -> None:
    client, _, _ = ui_env

    # Uploader -> 403
    _login(client, "uploader@example.com")
    assert client.get("/audit").status_code == 403

    # Regulatory / quality / admin -> 200 + verify chain valid
    for email in ("regulatory@example.com", "quality@example.com", "admin@example.com"):
        _login(client, email)
        resp = client.get("/audit?verify=1")
        assert resp.status_code == 200
        assert "Chain valid" in resp.text
        v_json = client.get("/audit/verify").json()
        assert v_json["valid"] is True


def test_no_hardcoded_artwork_ids_in_templates() -> None:
    pattern = re.compile(r"\b(?:A0[1-9]|A1[0-2]|A02_v2)\b")
    templates_dir = REPO_ROOT / "app" / "templates"
    offenders: list[str] = []
    for path in sorted(templates_dir.glob("*.html")):
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if pattern.search(line):
                offenders.append(f"{path.name}:{idx}: {line.strip()}")
    assert offenders == [], f"Found hardcoded artwork IDs in templates: {offenders}"
