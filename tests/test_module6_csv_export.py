"""Module 6 tests: CSV export output/check_results.csv, API streaming, and no hardcoded IDs."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.security import hash_password
from app.db import Base, SessionLocal, get_db
from app.exports.csv_export import (
    CSV_HEADER,
    _format_finding_detail_from_row,
    build_check_results_rows,
    render_check_results_csv,
)
from app.main import create_app
from app.models import Finding, ReviewStatus, User, UserRole

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_CSV = REPO_ROOT / "output" / "check_results.csv"
APP_DIR = REPO_ROOT / "app"


def _read_csv_rows(csv_text: str) -> tuple[list[str], dict[str, list[dict[str, str]]]]:
    reader = csv.reader(io.StringIO(csv_text, newline=""))
    all_rows = list(reader)
    assert all_rows, "CSV is empty"
    header = all_rows[0]
    by_art: dict[str, list[dict[str, str]]] = {}
    for art, err_type, detail in all_rows[1:]:
        by_art.setdefault(art, []).append({"error_type": err_type, "detail": detail})
    return header, by_art


def test_output_check_results_csv_exact_ground_truth() -> None:
    assert OUTPUT_CSV.exists(), "output/check_results.csv must exist"
    header, by_art = _read_csv_rows(OUTPUT_CSV.read_text(encoding="utf-8"))
    assert tuple(header) == CSV_HEADER

    expected_artworks = [f"A{i:02d}" for i in range(1, 13)]
    assert sorted(by_art.keys()) == expected_artworks
    assert all("v2" not in k.lower() for k in by_art.keys())

    # Clean artworks: A01, A08, A12
    for clean_id in ("A01", "A08", "A12"):
        assert len(by_art[clean_id]) == 1
        assert by_art[clean_id][0]["error_type"] == "NONE"
        assert "R1.1" in by_art[clean_id][0]["detail"]

    # A02 MRP mismatch
    assert [r["error_type"] for r in by_art["A02"]] == ["MRP_MISMATCH"]
    assert "R1.3" in by_art["A02"][0]["detail"]
    assert "499" in by_art["A02"][0]["detail"] and "449" in by_art["A02"][0]["detail"]

    # A03 Missing net quantity
    assert [r["error_type"] for r in by_art["A03"]] == ["MISSING_NET_QUANTITY"]
    assert "R1.2" in by_art["A03"][0]["detail"]

    # A04 exactly 2 rows with merged R3.1+R3.2 and R3.1+R3.3
    assert len(by_art["A04"]) == 2
    a04 = {r["error_type"]: r["detail"] for r in by_art["A04"]}
    assert set(a04.keys()) == {"BANNED_MEDICAL_CLAIM", "BANNED_ABSOLUTE_CLAIM"}
    assert "R3.1" in a04["BANNED_MEDICAL_CLAIM"] and "R3.2" in a04["BANNED_MEDICAL_CLAIM"]
    assert "R3.1" in a04["BANNED_ABSOLUTE_CLAIM"] and "R3.3" in a04["BANNED_ABSOLUTE_CLAIM"]

    # A05 missing ingredient
    assert [r["error_type"] for r in by_art["A05"]] == ["MISSING_INGREDIENT"]
    assert "R1.11" in by_art["A05"][0]["detail"]

    # A06 missing batch + expiry
    assert {r["error_type"] for r in by_art["A06"]} == {"MISSING_BATCH_NUMBER", "MISSING_EXPIRY"}

    # A07 confirmed 3 distinct defects
    assert len(by_art["A07"]) == 3
    a07_types = [r["error_type"] for r in by_art["A07"]]
    assert a07_types.count("PRODUCT_NAME_MISMATCH") == 1
    assert a07_types.count("SPELLING_ERROR") == 2
    a07_joined = " | ".join(r["detail"] for r in by_art["A07"])
    assert "R1.1, R2.2" in a07_joined
    assert "R1.11, R2.2" in a07_joined
    assert "[R2.2]" in a07_joined
    assert "DIRECTONS" in a07_joined

    # A09 wrong unit
    assert [r["error_type"] for r in by_art["A09"]] == ["NET_QUANTITY_WRONG_UNIT"]
    assert "R1.2" in by_art["A09"][0]["detail"]

    # A10 four distinct MISSING_* rows
    assert len(by_art["A10"]) == 4
    assert {r["error_type"] for r in by_art["A10"]} == {
        "MISSING_MANUFACTURER_NAME",
        "MISSING_MANUFACTURER_ADDRESS",
        "MISSING_LICENCE_NUMBER",
        "MISSING_CUSTOMER_CARE",
    }

    # A11 two rows: R1.4 independent of R2.1
    assert len(by_art["A11"]) == 2
    assert {r["error_type"] for r in by_art["A11"]} == {
        "MISSING_INCLUSIVE_OF_TAXES",
        "MRP_TEXT_TOO_SMALL",
    }


def test_csv_detail_is_derived_from_finding_rule_ids_no_drift() -> None:
    fake = Finding(
        error_type="TEST_ERR",
        rule_ids=["R2.2", "R1.1"],
        detail="[OLD_STALE_TAG] Something drifted",
        review_status=ReviewStatus.FAIL,
        dedupe_key="k1",
    )
    formatted = _format_finding_detail_from_row(fake)
    assert formatted == "[R1.1, R2.2] Something drifted"
    assert "OLD_STALE_TAG" not in formatted


def test_no_hardcoded_artwork_ids_in_app_code() -> None:
    pattern = re.compile(r"\b(?:A0[1-9]|A1[0-2]|A02_v2)\b")
    offenders: list[str] = []
    for py_file in sorted(APP_DIR.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        for idx, line in enumerate(text.splitlines(), start=1):
            # Ignore pure docstring/comment references? Hard constraint: none anywhere in app logic!
            if pattern.search(line):
                offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{idx}: {line.strip()}")
    assert offenders == [], f"Found hardcoded artwork IDs in app/: {offenders}"


def test_export_endpoint_requires_auth_and_streams_csv() -> None:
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
        db.add(
            User(
                email="reviewer@example.com",
                password_hash=hash_password("Pass!123"),
                full_name="Reviewer",
                role=UserRole.REGULATORY,
            )
        )
        db.commit()

    client = TestClient(app, base_url="https://testserver")
    assert client.get("/exports/check-results.csv").status_code == 401

    login = client.post(
        "/auth/login",
        json={"email": "reviewer@example.com", "password": "Pass!123"},
        headers={"Accept": "application/json"},
    )
    assert login.status_code == 200

    resp = client.get("/exports/check-results.csv")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert resp.text.splitlines()[0] == "artwork,error_type,detail"
    engine.dispose()


def test_build_check_results_from_local_db_matches_output_csv() -> None:
    if not (REPO_ROOT / "local_dev.db").exists():
        pytest.skip("local_dev.db not present")
    with SessionLocal() as db:
        rows = build_check_results_rows(db, persist_missing=False)
    rendered = render_check_results_csv(rows)
    assert rendered == OUTPUT_CSV.read_text(encoding="utf-8")
