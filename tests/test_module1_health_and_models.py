"""Module 1 tests: FastAPI /healthz, ORM schema, and DB constraints."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import Base
from app.main import app
from app.models import (
    Approval,
    ApprovalDecision,
    Artwork,
    ArtworkVersion,
    Product,
    User,
    UserRole,
    VersionStatus,
)


@pytest.fixture()
def sqlite_session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_healthz_endpoint_returns_ok() -> None:
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert "rule_engine_version" in body


def test_r4_5_only_one_ready_to_print_per_artwork(sqlite_session: Session) -> None:
    product = Product(
        product_code="PX1",
        product_name="Sample Serum",
        variant="with X",
        net_quantity="30 ml",
        net_qty_value=Decimal("30.000"),
        net_qty_unit="ml",
        mrp_inr=Decimal("499.00"),
        ingredients_in_order=["Aqua"],
        approved_claims=["Lightweight"],
    )
    sqlite_session.add(product)
    sqlite_session.flush()

    art_1 = Artwork(product_id=product.id, display_label="Sample 1")
    art_2 = Artwork(product_id=product.id, display_label="Sample 2")
    sqlite_session.add_all([art_1, art_2])
    sqlite_session.flush()

    # Different artworks sharing the same product_code may each have a READY_TO_PRINT version.
    v1_a1 = ArtworkVersion(
        artwork_id=art_1.id,
        version_number=1,
        storage_bucket="artworks",
        storage_path="a1/v1.png",
        file_sha256="a" * 64,
        mime_type="image/png",
        panels_detected=["front", "back"],
        status=VersionStatus.READY_TO_PRINT,
        include_in_export=True,
    )
    v1_a2 = ArtworkVersion(
        artwork_id=art_2.id,
        version_number=1,
        storage_bucket="artworks",
        storage_path="a2/v1.png",
        file_sha256="b" * 64,
        mime_type="image/png",
        panels_detected=["front", "back"],
        status=VersionStatus.READY_TO_PRINT,
        include_in_export=True,
    )
    sqlite_session.add_all([v1_a1, v1_a2])
    sqlite_session.commit()

    # Same artwork_id CANNOT have two READY_TO_PRINT versions.
    v2_a1 = ArtworkVersion(
        artwork_id=art_1.id,
        version_number=2,
        storage_bucket="artworks",
        storage_path="a1/v2.png",
        file_sha256="c" * 64,
        mime_type="image/png",
        panels_detected=["front", "back"],
        status=VersionStatus.READY_TO_PRINT,
        include_in_export=False,
    )
    sqlite_session.add(v2_a1)
    with pytest.raises(IntegrityError):
        sqlite_session.commit()
    sqlite_session.rollback()


def test_r4_2_reject_requires_non_empty_comment(sqlite_session: Session) -> None:
    user = User(
        email="reviewer@example.com",
        password_hash="hashed",
        full_name="Reviewer",
        role=UserRole.REGULATORY,
    )
    product = Product(
        product_code="PX2",
        product_name="Sample Cream",
        variant="with Y",
        net_quantity="50 g",
        net_qty_value=Decimal("50.000"),
        net_qty_unit="g",
        mrp_inr=Decimal("399.00"),
        ingredients_in_order=["Aqua"],
        approved_claims=["Daily use"],
    )
    sqlite_session.add_all([user, product])
    sqlite_session.flush()

    art = Artwork(product_id=product.id, display_label="Sample Cream")
    sqlite_session.add(art)
    sqlite_session.flush()

    version = ArtworkVersion(
        artwork_id=art.id,
        version_number=1,
        storage_bucket="artworks",
        storage_path="cream/v1.png",
        file_sha256="d" * 64,
        mime_type="image/png",
        panels_detected=["front", "back"],
        status=VersionStatus.IN_REVIEW,
        current_stage=3,
    )
    sqlite_session.add(version)
    sqlite_session.flush()

    bad_reject = Approval(
        artwork_version_id=version.id,
        stage=3,
        required_role=UserRole.REGULATORY.value,
        decided_by=user.id,
        decision=ApprovalDecision.REJECTED,
        comment="   ",
    )
    sqlite_session.add(bad_reject)
    with pytest.raises(IntegrityError):
        sqlite_session.commit()
    sqlite_session.rollback()
