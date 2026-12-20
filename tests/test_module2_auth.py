"""Module 2 tests: Argon2 auth, sessions, cookie flags, CSRF, RBAC, audit events, and seed_users."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.audit import GENESIS_HASH, compute_event_hash
from app.auth.security import hash_password
from app.config import get_settings
from app.db import Base, get_db
from app.main import create_app
from app.models import AuditEvent, SessionRecord, User, UserRole
from scripts.seed_users import SEED_ACCOUNTS, seed_users


@pytest.fixture()
def auth_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    get_settings.cache_clear()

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

    # Seed one uploader and one admin for tests.
    with TestingSessionLocal() as db:
        db.add_all(
            [
                User(
                    email="uploader@example.com",
                    password_hash=hash_password("SecretPass!123"),
                    full_name="Test Uploader",
                    role=UserRole.UPLOADER,
                ),
                User(
                    email="admin@example.com",
                    password_hash=hash_password("AdminPass!123"),
                    full_name="Test Admin",
                    role=UserRole.ADMIN,
                ),
            ]
        )
        db.commit()

    # Use https:// base_url so Secure cookies behave realistically in TestClient.
    client = TestClient(app, base_url="https://testserver")
    yield client, TestingSessionLocal
    engine.dispose()
    get_settings.cache_clear()


def _login_json(client: TestClient, email: str, password: str):
    return client.post(
        "/auth/login",
        json={"email": email, "password": password},
        headers={"Accept": "application/json"},
    )


def test_login_success_and_cookie_flags(auth_env) -> None:
    client, SessionMaker = auth_env
    resp = _login_json(client, "uploader@example.com", "SecretPass!123")
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["role"] == "uploader"
    assert len(body["csrf_token"]) > 16

    set_cookie = resp.headers.get("set-cookie", "")
    lower = set_cookie.lower()
    assert "session_id=" in lower
    assert "httponly" in lower
    assert "secure" in lower
    assert "samesite=lax" in lower

    # Verify opaque token is NOT stored raw in DB and audit chain is valid.
    raw_cookie = resp.cookies.get("session_id")
    assert raw_cookie is not None
    with SessionMaker() as db:
        sess = db.execute(select(SessionRecord)).scalar_one()
        assert sess.token_hash != raw_cookie
        assert len(sess.token_hash) == 64

        ev = db.execute(select(AuditEvent).order_by(AuditEvent.seq)).scalar_one()
        assert ev.event_type == "LOGIN_SUCCEEDED"
        assert ev.prev_hash == GENESIS_HASH
        recomputed = compute_event_hash(
            prev_hash=ev.prev_hash,
            seq=ev.seq,
            event_type=ev.event_type,
            entity_type=ev.entity_type,
            entity_id=ev.entity_id,
            actor_id=ev.actor_id,
            payload=ev.payload,
            created_at=ev.created_at,
        )
        assert ev.this_hash == recomputed


def test_login_cookie_without_secure_when_disabled(auth_env, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = auth_env
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
    get_settings.cache_clear()

    resp = _login_json(client, "uploader@example.com", "SecretPass!123")
    assert resp.status_code == 200

    lower = resp.headers.get("set-cookie", "").lower()
    assert "session_id=" in lower
    assert "httponly" in lower
    assert "samesite=lax" in lower
    assert "secure" not in lower


def test_login_failure_returns_401_and_audits(auth_env) -> None:
    client, SessionMaker = auth_env
    resp = _login_json(client, "uploader@example.com", "WrongPassword")
    assert resp.status_code == 401
    with SessionMaker() as db:
        ev = db.execute(select(AuditEvent).order_by(AuditEvent.seq)).scalar_one()
        assert ev.event_type == "LOGIN_FAILED"
        assert ev.payload["email"] == "uploader@example.com"


def test_protected_routes_without_cookie(auth_env) -> None:
    client, _ = auth_env
    assert client.get("/auth/me").status_code == 401

    dash = client.get("/dashboard", follow_redirects=False)
    assert dash.status_code == 303
    assert dash.headers["location"] == "/login"


def test_login_page_and_dashboard_stub(auth_env) -> None:
    client, _ = auth_env
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert 'action="/auth/login"' in login_page.text

    login_resp = client.post(
        "/auth/login",
        data={"email": "uploader@example.com", "password": "SecretPass!123"},
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert login_resp.headers["location"] == "/dashboard"

    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "Hello Test Uploader (uploader)" in dash.text
    assert 'name="csrf_token"' in dash.text


def test_rbac_wrong_role_returns_403_and_admin_succeeds(auth_env) -> None:
    client, _ = auth_env
    assert _login_json(client, "uploader@example.com", "SecretPass!123").status_code == 200
    assert client.get("/admin/users").status_code == 403

    assert _login_json(client, "admin@example.com", "AdminPass!123").status_code == 200
    ok = client.get("/admin/users")
    assert ok.status_code == 200
    assert len(ok.json()["users"]) == 2


def test_csrf_missing_or_wrong_on_post_returns_403(auth_env) -> None:
    client, _ = auth_env
    login = _login_json(client, "uploader@example.com", "SecretPass!123")
    assert login.status_code == 200

    # Missing CSRF header/field
    assert client.post("/auth/logout", headers={"Accept": "application/json"}).status_code == 403
    # Wrong CSRF header
    assert (
        client.post(
            "/auth/logout",
            headers={"Accept": "application/json", "X-CSRF-Token": "wrong-token"},
        ).status_code
        == 403
    )


def test_logout_revokes_session_and_next_request_401(auth_env) -> None:
    client, SessionMaker = auth_env
    login = _login_json(client, "uploader@example.com", "SecretPass!123")
    csrf = login.json()["csrf_token"]
    raw_cookie = login.cookies.get("session_id")
    assert client.get("/auth/me").status_code == 200

    logout = client.post(
        "/auth/logout",
        headers={"Accept": "application/json", "X-CSRF-Token": csrf},
    )
    assert logout.status_code == 200

    # Replaying the exact same cookie value must still fail with 401.
    client.cookies.set("session_id", raw_cookie)
    assert client.get("/auth/me").status_code == 401

    with SessionMaker() as db:
        sess = db.execute(select(SessionRecord)).scalar_one()
        assert sess.revoked_at is not None
        events = db.execute(select(AuditEvent).order_by(AuditEvent.seq)).scalars().all()
        assert [e.event_type for e in events] == ["LOGIN_SUCCEEDED", "LOGOUT"]
        assert events[1].prev_hash == events[0].this_hash


def test_seed_users_idempotent(tmp_path: Path) -> None:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    creds_file = tmp_path / "seed_credentials.local.txt"

    with Session(engine) as db:
        created_1, existing_1 = seed_users(db, credentials_path=creds_file)
        assert created_1 == len(SEED_ACCOUNTS) == 7
        assert existing_1 == 0

        created_2, existing_2 = seed_users(db, credentials_path=creds_file)
        assert created_2 == 0
        assert existing_2 == 7

        users = db.execute(select(User)).scalars().all()
        assert {u.role for u in users} == {r for _, _, r in SEED_ACCOUNTS}

    text = creds_file.read_text(encoding="utf-8")
    for email, _, _ in SEED_ACCOUNTS:
        assert email in text
    engine.dispose()
