"""Module 3 tests: robust product_master.csv parsing, idempotent upsert, and API RBAC/CSRF."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.security import hash_password
from app.db import Base, get_db
from app.main import create_app
from app.models import Product, User, UserRole
from app.products.loader import (
    ProductCSVError,
    load_product_master_file,
    parse_mrp,
    parse_net_quantity,
    parse_product_master_csv,
    upsert_products,
)

MASTER_CSV = Path(__file__).resolve().parent.parent / "data" / "product_master.csv"


@pytest.fixture()
def products_env():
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
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)

    app = create_app()

    def _override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    with TestingSessionLocal() as db:
        db.add_all(
            [
                User(
                    email="uploader@example.com",
                    password_hash=hash_password("Pass!123"),
                    full_name="Uploader",
                    role=UserRole.UPLOADER,
                ),
                User(
                    email="admin@example.com",
                    password_hash=hash_password("Admin!123"),
                    full_name="Admin",
                    role=UserRole.ADMIN,
                ),
            ]
        )
        db.commit()

    client = TestClient(app, base_url="https://testserver")
    yield client, TestingSessionLocal
    engine.dispose()


def _login(client: TestClient, email: str, password: str) -> str:
    resp = client.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def test_loads_all_eight_products_and_preserves_commas_in_claims(products_env) -> None:
    _, SessionMaker = products_env
    with SessionMaker() as db:
        summary = load_product_master_file(db, MASTER_CSV, strict=True)
        db.commit()
        assert summary.inserted == 8
        assert summary.updated == 0
        assert summary.errors == []

        rows = {
            p.product_code: p
            for p in db.execute(select(Product).order_by(Product.product_code)).scalars().all()
        }
        assert list(rows.keys()) == [f"P{i}" for i in range(1, 9)]

        p1 = rows["P1"]
        assert p1.approved_claims == [
            "Boosts radiance",
            "Lightweight, non-sticky",
            "Suitable for all skin types",
        ]
        assert Decimal(p1.net_qty_value) == Decimal("30")
        assert p1.net_qty_unit == "ml"
        assert Decimal(p1.mrp_inr) == Decimal("649.00")

        p4 = rows["P4"]
        assert p4.variant == "PA++++, broad spectrum"
        assert Decimal(p4.net_qty_value) == Decimal("50")
        assert p4.net_qty_unit == "g"


def test_crlf_bom_and_quoted_fields_parse_correctly() -> None:
    csv_text = (
        "\ufeffproduct_code,product_name,variant,net_quantity,mrp_inr,ingredients_in_order,approved_claims\r\n"
        'P9,Test Gel,"Cooling, soothing",150 ml,299.00,"Aqua; Aloe, Leaf Extract","Fast, cooling feel; Non-sticky"\r\n'
    )
    parsed, errors = parse_product_master_csv(csv_text)
    assert errors == []
    assert len(parsed) == 1
    p = parsed[0]
    assert p.variant == "Cooling, soothing"
    assert p.ingredients_in_order == ["Aqua", "Aloe, Leaf Extract"]
    assert p.approved_claims == ["Fast, cooling feel", "Non-sticky"]
    assert p.net_qty_value == Decimal("150")
    assert p.net_qty_unit == "ml"
    assert p.mrp_inr == Decimal("299.00")


def test_net_quantity_and_mrp_normalization() -> None:
    assert parse_net_quantity("30 ml") == (Decimal("30"), "ml", "30 ml")
    assert parse_net_quantity("1.5 L") == (Decimal("1.5"), "l", "1.5 l")
    assert parse_net_quantity("50G") == (Decimal("50"), "g", "50 g")
    assert parse_net_quantity("0.5 kg") == (Decimal("0.5"), "kg", "0.5 kg")
    assert parse_mrp("649") == Decimal("649.00")
    assert parse_mrp("649.00") == Decimal("649.00")


def test_idempotent_upsert_updates_changed_row(products_env) -> None:
    _, SessionMaker = products_env
    base_csv = (
        "product_code,product_name,variant,net_quantity,mrp_inr,ingredients_in_order,approved_claims\n"
        'P1,Serum A,v1,30 ml,500,"Aqua; Glycerin","Light"\n'
    )
    updated_csv = (
        "product_code,product_name,variant,net_quantity,mrp_inr,ingredients_in_order,approved_claims\n"
        'P1,Serum A Plus,v2,30 ml,549.00,"Aqua; Glycerin; Niacinamide","Light, silky"\n'
    )
    with SessionMaker() as db:
        p1_list, _ = parse_product_master_csv(base_csv)
        s1 = upsert_products(db, p1_list)
        db.commit()
        assert (s1.inserted, s1.updated, s1.unchanged) == (1, 0, 0)

        # Running same data again does not duplicate or update.
        s2 = upsert_products(db, p1_list)
        db.commit()
        assert (s2.inserted, s2.updated, s2.unchanged) == (0, 0, 1)

        # Changing CSV fields updates the existing row in place.
        p1_updated, _ = parse_product_master_csv(updated_csv)
        s3 = upsert_products(db, p1_updated)
        db.commit()
        assert (s3.inserted, s3.updated, s3.unchanged) == (0, 1, 0)

        all_rows = db.execute(select(Product)).scalars().all()
        assert len(all_rows) == 1
        assert all_rows[0].product_name == "Serum A Plus"
        assert Decimal(all_rows[0].mrp_inr) == Decimal("549.00")
        assert all_rows[0].approved_claims == ["Light, silky"]


def test_malformed_rows_produce_structured_errors() -> None:
    bad_csv = (
        "product_code,product_name,variant,net_quantity,mrp_inr,ingredients_in_order,approved_claims\n"
        'P1,Valid Item,v1,30 ml,100,"Aqua","Ok"\n'
        'P1,Duplicate Code,v1,30 ml,100,"Aqua","Ok"\n'
        'P2,,v1,30 ml,100,"Aqua","Ok"\n'
        'P3,Bad Unit,v1,30 oz,100,"Aqua","Ok"\n'
        'P4,Bad MRP,v1,30 ml,free,"Aqua","Ok"\n'
    )
    parsed, errors = parse_product_master_csv(bad_csv)
    assert len(parsed) == 1
    assert parsed[0].product_code == "P1"
    assert len(errors) == 4
    joined = " | ".join(str(e["error"]) for e in errors)
    assert "duplicate product_code: P1" in joined
    assert "product_name is empty" in joined
    assert "Invalid net_quantity unit" in joined
    assert "Invalid mrp_inr value" in joined


def test_missing_required_columns_raises() -> None:
    with pytest.raises(ProductCSVError) as exc_info:
        parse_product_master_csv("product_code,product_name\nP1,Test\n")
    assert "Missing required columns" in str(exc_info.value)


def test_import_endpoint_requires_admin_and_csrf(products_env) -> None:
    client, _ = products_env

    # Unauthenticated -> 401
    assert client.post("/products/import").status_code == 401

    # Non-admin with valid CSRF -> 403
    uploader_csrf = _login(client, "uploader@example.com", "Pass!123")
    assert (
        client.post("/products/import", headers={"X-CSRF-Token": uploader_csrf}).status_code
        == 403
    )

    # Admin without CSRF -> 403
    admin_csrf = _login(client, "admin@example.com", "Admin!123")
    assert client.post("/products/import").status_code == 403

    # Admin with valid CSRF -> 200, loads P1-P8
    ok = client.post("/products/import", headers={"X-CSRF-Token": admin_csrf})
    assert ok.status_code == 200
    body = ok.json()
    assert body["inserted"] == 8
    assert body["total"] == 8

    # Idempotent second call -> 0 inserted, 8 unchanged
    ok2 = client.post("/products/import", headers={"X-CSRF-Token": admin_csrf})
    assert ok2.status_code == 200
    assert ok2.json()["inserted"] == 0
    assert ok2.json()["unchanged"] == 8

    # Listing works for any authenticated user
    _login(client, "uploader@example.com", "Pass!123")
    listing = client.get("/products")
    assert listing.status_code == 200
    assert len(listing.json()["products"]) == 8
