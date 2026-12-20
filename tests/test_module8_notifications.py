"""Module 8 tests: Resend email outbox, non-blocking failure handling, retries, and recipient selection."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.audit import verify_audit_chain
from app.auth.security import hash_password
from app.db import Base, get_db
from app.main import create_app
from app.models import (
    Artwork,
    ArtworkVersion,
    NotificationOutbox,
    NotificationStatus,
    Product,
    User,
    UserRole,
    VersionStatus,
)
from app.notifications.outbox import flush_outbox, retry_failed_notifications
from app.notifications.resend_client import send_resend_email
from app.workflow import approve_stage, reject_stage, submit_version


@pytest.fixture()
def notif_env():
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
        users = {}
        for role in UserRole:
            u = User(
                email=f"{role.value}@example.com",
                password_hash=pwd,
                full_name=role.value.replace("_", " ").title(),
                role=role,
            )
            db.add(u)
            users[role.value] = u
        db.flush()

        prod = Product(
            product_code="PN1",
            product_name="Notify Serum",
            variant="with Zinc",
            net_quantity="30 ml",
            net_qty_value=Decimal("30"),
            net_qty_unit="ml",
            mrp_inr=Decimal("499"),
            ingredients_in_order=["Aqua"],
            approved_claims=["Mild"],
        )
        db.add(prod)
        db.flush()

        art = Artwork(product_id=prod.id, display_label="NotifyArt", created_by=users["uploader"].id)
        db.add(art)
        db.flush()

        ver = ArtworkVersion(
            artwork_id=art.id,
            version_number=1,
            storage_bucket="artworks",
            storage_path="notify/v1.png",
            file_sha256="f" * 64,
            mime_type="image/png",
            panels_detected=["front", "back"],
            uploaded_by=users["uploader"].id,
            status=VersionStatus.VALIDATED,
            lock_version=1,
        )
        db.add(ver)
        db.flush()
        submit_version(db, version_id=ver.id, actor=users["uploader"], expected_lock_version=1)
        db.commit()
        vid = ver.id

    client = TestClient(app, base_url="https://testserver")
    yield client, TestingSession, vid
    engine.dispose()


def _login(client: TestClient, email: str) -> str:
    resp = client.post(
        "/auth/login",
        json={"email": email, "password": "TestPass!123"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def test_happy_path_approve_enqueues_and_flushes_sent(notif_env) -> None:
    _, SessionMaker, vid = notif_env
    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        assert request.headers.get("authorization") == "Bearer re_test_key"
        return httpx.Response(200, json={"id": "msg_12345"})

    transport = httpx.MockTransport(_handler)

    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.role == UserRole.DESIGN_LEAD)).scalar_one()
        approve_stage(db, version_id=vid, actor=dl, expected_lock_version=2, comment="Looks good")
        db.commit()

        pending = db.execute(select(NotificationOutbox)).scalars().all()
        assert len(pending) == 1
        assert pending[0].status == NotificationStatus.PENDING
        assert pending[0].recipient_email == "brand_manager@example.com"
        assert pending[0].recipient_email != dl.email

        stats = flush_outbox(db, api_key="re_test_key", from_email="noreply@test.local", transport=transport, sleep_fn=lambda _: None)
        assert stats == {"processed": 1, "sent": 1, "failed": 0}

        row = db.execute(select(NotificationOutbox)).scalar_one()
        assert row.status == NotificationStatus.SENT
        assert row.provider_message_id == "msg_12345"
        assert row.sent_at is not None

        # Workflow state unchanged
        ver = db.get(ArtworkVersion, vid)
        assert ver.status == VersionStatus.IN_REVIEW
        assert ver.current_stage == 2

        # No duplicate sends on second flush
        stats_2 = flush_outbox(db, api_key="re_test_key", from_email="noreply@test.local", transport=transport, sleep_fn=lambda _: None)
        assert stats_2 == {"processed": 0, "sent": 0, "failed": 0}
        assert len(captured) == 1


def test_failure_path_500_and_timeout_never_rollback_workflow(notif_env) -> None:
    _, SessionMaker, vid = notif_env
    attempts_seen = 0

    def _fail_500(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts_seen
        attempts_seen += 1
        return httpx.Response(500, text="Internal Server Error")

    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.role == UserRole.DESIGN_LEAD)).scalar_one()
        approve_stage(db, version_id=vid, actor=dl, expected_lock_version=2)
        db.commit()

        stats = flush_outbox(
            db,
            api_key="re_test_key",
            from_email="noreply@test.local",
            transport=httpx.MockTransport(_fail_500),
            sleep_fn=lambda _: None,
        )
        assert stats == {"processed": 1, "sent": 0, "failed": 1}
        assert attempts_seen == 3  # 1 initial + 2 retries on 5xx

        row = db.execute(select(NotificationOutbox)).scalar_one()
        assert row.status == NotificationStatus.FAILED
        assert "500" in (row.last_error or "")

        # Workflow approval MUST remain intact & audit chain MUST remain valid.
        ver = db.get(ArtworkVersion, vid)
        assert ver.status == VersionStatus.IN_REVIEW
        assert ver.current_stage == 2
        assert verify_audit_chain(db)["valid"] is True

    # Timeout/network error test directly on resend client
    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    res = send_resend_email(
        to_email="a@b.com",
        subject="Test",
        html="<p>Hi</p>",
        api_key="re_test_key",
        transport=httpx.MockTransport(_timeout),
        max_retries=2,
        sleep_fn=lambda _: None,
    )
    assert res.ok is False
    assert res.attempts == 3
    assert "ReadTimeout" in (res.error or "")


def test_4xx_error_is_not_retried() -> None:
    calls = 0

    def _bad_req(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(422, json={"message": "invalid email"})

    res = send_resend_email(
        to_email="bad",
        subject="Test",
        html="<p>Hi</p>",
        api_key="re_test_key",
        transport=httpx.MockTransport(_bad_req),
        max_retries=2,
        sleep_fn=lambda _: None,
    )
    assert res.ok is False
    assert calls == 1  # NO retry on 4xx!


def test_missing_resend_api_key_marks_failed_without_crash(notif_env) -> None:
    _, SessionMaker, vid = notif_env
    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.role == UserRole.DESIGN_LEAD)).scalar_one()
        approve_stage(db, version_id=vid, actor=dl, expected_lock_version=2)
        db.commit()

        stats = flush_outbox(db, api_key="", from_email="noreply@test.local", sleep_fn=lambda _: None)
        assert stats == {"processed": 1, "sent": 0, "failed": 1}

        row = db.execute(select(NotificationOutbox)).scalar_one()
        assert row.status == NotificationStatus.FAILED
        assert row.last_error == "RESEND_API_KEY not configured"
        ver = db.get(ArtworkVersion, vid)
        assert ver.current_stage == 2


def test_retry_failed_notifications_and_admin_endpoint(notif_env) -> None:
    client, SessionMaker, vid = notif_env
    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.role == UserRole.DESIGN_LEAD)).scalar_one()
        approve_stage(db, version_id=vid, actor=dl, expected_lock_version=2)
        db.commit()
        # First flush fails due to missing key
        flush_outbox(db, api_key="", sleep_fn=lambda _: None)
        row = db.execute(select(NotificationOutbox)).scalar_one()
        assert row.status == NotificationStatus.FAILED

        # Retry succeeds with mock 200 transport
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"id": "msg_retry_ok"}))
        stats = retry_failed_notifications(db, api_key="re_ok", transport=transport, sleep_fn=lambda _: None)
        assert stats == {"processed": 1, "sent": 1, "failed": 0, "requeued": 1}

        row_after = db.execute(select(NotificationOutbox)).scalar_one()
        assert row_after.status == NotificationStatus.SENT
        assert row_after.provider_message_id == "msg_retry_ok"

    # RBAC + CSRF check on POST /admin/notifications/retry
    assert client.post("/admin/notifications/retry").status_code == 401
    csrf_up = _login(client, "uploader@example.com")
    assert client.post("/admin/notifications/retry", headers={"X-CSRF-Token": csrf_up}).status_code == 403
    csrf_adm = _login(client, "admin@example.com")
    assert client.post("/admin/notifications/retry").status_code == 403
    ok = client.post("/admin/notifications/retry", headers={"X-CSRF-Token": csrf_adm})
    assert ok.status_code == 200


def test_rejection_notifies_uploader_not_actor(notif_env) -> None:
    _, SessionMaker, vid = notif_env
    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.role == UserRole.DESIGN_LEAD)).scalar_one()
        reject_stage(db, version_id=vid, actor=dl, expected_lock_version=2, comment="Wrong MRP")
        db.commit()

        row = db.execute(select(NotificationOutbox)).scalar_one()
        assert row.recipient_email == "uploader@example.com"
        assert row.recipient_email != dl.email
        assert "Wrong MRP" in (row.payload.get("comment") or "")
        assert row.template_key == "stage_rejected"
