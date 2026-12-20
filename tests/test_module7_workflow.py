"""Module 7 tests: 5-stage workflow R4.1–R4.5, optimistic locking, audit hash chain, concurrency."""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.audit import verify_audit_chain
from app.auth.security import hash_password
from app.db import Base, get_db
from app.main import create_app
from app.models import (
    Approval,
    Artwork,
    ArtworkVersion,
    AuditEvent,
    Product,
    User,
    UserRole,
    VersionStatus,
)
from app.workflow import (
    WorkflowError,
    approve_stage,
    create_new_version,
    reject_stage,
    submit_version,
)


def _setup_sqlite_engine(url: str = "sqlite:///:memory:"):
    kwargs: dict[str, object] = {"connect_args": {"check_same_thread": False}, "future": True}
    if url == "sqlite:///:memory:":
        kwargs["poolclass"] = StaticPool
    engine = create_engine(url, **kwargs)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    return engine


@pytest.fixture()
def wf_env():
    engine = _setup_sqlite_engine()
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)
    app = create_app()

    def _override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    users: dict[str, User] = {}
    with TestingSession() as db:
        pwd = hash_password("TestPass!123")
        for role in UserRole:
            u = User(
                email=f"{role.value}@example.com",
                password_hash=pwd,
                full_name=role.value.replace("_", " ").title(),
                role=role,
            )
            db.add(u)
            users[role.value] = u
        # Second design_lead for non-self approval checks
        dl2 = User(
            email="design_lead_2@example.com",
            password_hash=pwd,
            full_name="Design Lead 2",
            role=UserRole.DESIGN_LEAD,
        )
        db.add(dl2)
        db.flush()

        product = Product(
            product_code="PW1",
            product_name="Workflow Serum",
            variant="with Zinc",
            net_quantity="30 ml",
            net_qty_value=Decimal("30.000"),
            net_qty_unit="ml",
            mrp_inr=Decimal("499.00"),
            ingredients_in_order=["Aqua"],
            approved_claims=["Mild"],
        )
        db.add(product)
        db.flush()

        artwork = Artwork(product_id=product.id, display_label="SampleArt", created_by=users["uploader"].id)
        db.add(artwork)
        db.flush()

        version = ArtworkVersion(
            artwork_id=artwork.id,
            version_number=1,
            storage_bucket="artworks",
            storage_path="sample/v1.png",
            file_sha256="a" * 64,
            mime_type="image/png",
            panels_detected=["front", "back"],
            uploaded_by=users["uploader"].id,
            include_in_export=True,
            status=VersionStatus.VALIDATED,
            current_stage=None,
            lock_version=1,
        )
        db.add(version)
        db.flush()
        artwork.current_version_id = version.id
        db.commit()

        ids = {
            "artwork_id": artwork.id,
            "version_id": version.id,
            "dl2_email": dl2.email,
        }

    client = TestClient(app, base_url="https://testserver")
    yield client, TestingSession, ids
    engine.dispose()


def _login(client: TestClient, email: str) -> str:
    resp = client.post(
        "/auth/login",
        json={"email": email, "password": "TestPass!123"},
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    return resp.json()["csrf_token"]


def _submit_v1(client: TestClient, version_id: uuid.UUID, lock_version: int = 1) -> dict:
    csrf = _login(client, "uploader@example.com")
    resp = client.post(
        f"/versions/{version_id}/submit",
        json={"lock_version": lock_version},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_w01_happy_path_five_stages_to_ready_to_print(wf_env) -> None:
    client, SessionMaker, ids = wf_env
    vid = ids["version_id"]
    state = _submit_v1(client, vid, 1)
    assert state["status"] == "IN_REVIEW"
    assert state["current_stage"] == 1

    stage_emails = [
        "design_lead@example.com",
        "brand_manager@example.com",
        "regulatory@example.com",
        "quality@example.com",
        "print_vendor@example.com",
    ]
    lock = state["lock_version"]
    for idx, email in enumerate(stage_emails, start=1):
        csrf = _login(client, email)
        resp = client.post(
            f"/versions/{vid}/approve",
            json={"lock_version": lock, "comment": f"Stage {idx} OK"},
            headers={"X-CSRF-Token": csrf},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        lock = data["lock_version"]
        if idx < 5:
            assert data["status"] == "IN_REVIEW"
            assert data["current_stage"] == idx + 1
        else:
            assert data["status"] == "READY_TO_PRINT"
            assert data["current_stage"] is None

    # Verify all 5 stage approvals + MARKED_READY_TO_PRINT exist and chain is valid.
    csrf = _login(client, "regulatory@example.com")
    verify = client.get("/audit/verify")
    assert verify.status_code == 200
    assert verify.json()["valid"] is True
    assert verify.json()["broken_at_seq"] is None

    events = client.get(f"/audit/events?entity_id={vid}&order=asc").json()["events"]
    ev_types = [e["event_type"] for e in events]
    assert ev_types.count("STAGE_APPROVED") == 5
    assert "WORKFLOW_SUBMITTED" in ev_types
    assert "MARKED_READY_TO_PRINT" in ev_types
    assert csrf


def test_w02_w03_w04_out_of_order_skipped_and_wrong_role(wf_env) -> None:
    client, _, ids = wf_env
    vid = ids["version_id"]
    state = _submit_v1(client, vid, 1)
    lock = state["lock_version"]

    # W02: brand_manager before design_lead (explicit stage=2) -> 409 WRONG_STEP
    csrf_bm = _login(client, "brand_manager@example.com")
    r2 = client.post(
        f"/versions/{vid}/approve",
        json={"lock_version": lock, "stage": 2},
        headers={"X-CSRF-Token": csrf_bm},
    )
    assert r2.status_code == 409
    assert r2.json()["error"] == "WRONG_STEP"

    # W03: regulatory skips brand_manager (explicit stage=3) -> 409
    csrf_reg = _login(client, "regulatory@example.com")
    r3 = client.post(
        f"/versions/{vid}/approve",
        json={"lock_version": lock, "stage": 3},
        headers={"X-CSRF-Token": csrf_reg},
    )
    assert r3.status_code == 409

    # W04: print_vendor tries stage 1 without stage override -> 403
    csrf_pv = _login(client, "print_vendor@example.com")
    r4 = client.post(
        f"/versions/{vid}/approve",
        json={"lock_version": lock},
        headers={"X-CSRF-Token": csrf_pv},
    )
    assert r4.status_code == 403


def test_w05_self_approval_and_self_rejection_forbidden(wf_env) -> None:
    client, SessionMaker, ids = wf_env
    with SessionMaker() as db:
        dl = db.execute(select(User).where(User.email == "design_lead@example.com")).scalar_one()
        art = db.get(Artwork, ids["artwork_id"])
        own_ver = ArtworkVersion(
            artwork_id=art.id,
            version_number=2,
            storage_bucket="artworks",
            storage_path="sample/v2.png",
            file_sha256="b" * 64,
            mime_type="image/png",
            panels_detected=["front", "back"],
            uploaded_by=dl.id,
            include_in_export=False,
            status=VersionStatus.IN_REVIEW,
            current_stage=1,
            lock_version=1,
        )
        db.add(own_ver)
        db.commit()
        own_vid = own_ver.id

    csrf = _login(client, "design_lead@example.com")
    resp = client.post(
        f"/versions/{own_vid}/approve",
        json={"lock_version": 1},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 403
    assert resp.json()["error"] == "SELF_APPROVAL_FORBIDDEN"

    rej = client.post(
        f"/versions/{own_vid}/reject",
        json={"lock_version": 1, "comment": "Trying self reject"},
        headers={"X-CSRF-Token": csrf},
    )
    assert rej.status_code == 403
    assert rej.json()["error"] == "SELF_APPROVAL_FORBIDDEN"


def test_w06_w07_duplicate_and_stale_lock_conflict(wf_env) -> None:
    client, SessionMaker, ids = wf_env
    vid = ids["version_id"]
    state = _submit_v1(client, vid, 1)
    lock = state["lock_version"]

    csrf_dl = _login(client, "design_lead@example.com")
    ok = client.post(f"/versions/{vid}/approve", json={"lock_version": lock}, headers={"X-CSRF-Token": csrf_dl})
    assert ok.status_code == 200

    # W06/W07: duplicate / stale lock_version -> 409 Conflict, no duplicate Approval row
    dup = client.post(f"/versions/{vid}/approve", json={"lock_version": lock}, headers={"X-CSRF-Token": csrf_dl})
    assert dup.status_code == 409

    with SessionMaker() as db:
        approvals = db.execute(select(Approval).where(Approval.artwork_version_id == vid)).scalars().all()
        assert len(approvals) == 1


def test_w08_w09_reject_requires_comment_and_resubmits_to_stage_1(wf_env) -> None:
    client, _, ids = wf_env
    vid = ids["version_id"]
    state = _submit_v1(client, vid, 1)
    lock = state["lock_version"]

    csrf_dl = _login(client, "design_lead@example.com")
    bad = client.post(
        f"/versions/{vid}/reject",
        json={"lock_version": lock, "comment": "   "},
        headers={"X-CSRF-Token": csrf_dl},
    )
    assert bad.status_code == 422
    assert bad.json()["error"] == "COMMENT_REQUIRED"

    good = client.post(
        f"/versions/{vid}/reject",
        json={"lock_version": lock, "comment": "MRP font too small"},
        headers={"X-CSRF-Token": csrf_dl},
    )
    assert good.status_code == 200
    assert good.json()["status"] == "REJECTED"
    assert good.json()["current_stage"] is None

    resub = _submit_v1(client, vid, good.json()["lock_version"])
    assert resub["status"] == "IN_REVIEW"
    assert resub["current_stage"] == 1

    _login(client, "admin@example.com")
    events = client.get(f"/audit/events?entity_id={vid}&order=asc").json()["events"]
    assert "STAGE_REJECTED" in [e["event_type"] for e in events]
    assert "RESUBMITTED" in [e["event_type"] for e in events]


def test_w10_w13_w15_new_version_resets_and_single_ready_to_print(wf_env) -> None:
    client, SessionMaker, ids = wf_env
    v1_id = ids["version_id"]

    # W10: Move v1 to stage 2, then create v2 -> v1 becomes SUPERSEDED, v2 starts DRAFT stage None.
    s1 = _submit_v1(client, v1_id, 1)
    csrf_dl = _login(client, "design_lead@example.com")
    a1 = client.post(f"/versions/{v1_id}/approve", json={"lock_version": s1["lock_version"]}, headers={"X-CSRF-Token": csrf_dl})
    assert a1.status_code == 200
    stale_v1_lock = a1.json()["lock_version"]

    with SessionMaker() as db:
        uploader = db.execute(select(User).where(User.email == "uploader@example.com")).scalar_one()
        v2 = create_new_version(
            db,
            artwork_id=ids["artwork_id"],
            actor=uploader,
            storage_path="sample/v2.png",
            file_sha256="c" * 64,
            mime_type="image/png",
        )
        db.commit()
        v2_id = v2.id
        assert v2.status == VersionStatus.DRAFT
        assert v2.current_stage is None
        assert v2.include_in_export is False

    # W15: stale approval on replaced v1 -> 409 VERSION_SUPERSEDED
    csrf_bm = _login(client, "brand_manager@example.com")
    stale = client.post(
        f"/versions/{v1_id}/approve",
        json={"lock_version": stale_v1_lock},
        headers={"X-CSRF-Token": csrf_bm},
    )
    assert stale.status_code == 409
    assert stale.json()["error"] == "VERSION_SUPERSEDED"

    # W13: Advance v2 all the way to READY_TO_PRINT, then advance a v3 to READY_TO_PRINT -> v2 demoted!
    def _complete_all_5(ver_id: uuid.UUID, start_lock: int):
        st = _submit_v1(client, ver_id, start_lock)
        lk = st["lock_version"]
        for email in (
            "design_lead@example.com",
            "brand_manager@example.com",
            "regulatory@example.com",
            "quality@example.com",
            "print_vendor@example.com",
        ):
            c = _login(client, email)
            r = client.post(f"/versions/{ver_id}/approve", json={"lock_version": lk}, headers={"X-CSRF-Token": c})
            assert r.status_code == 200, r.text
            lk = r.json()["lock_version"]

    _complete_all_5(v2_id, 1)

    with SessionMaker() as db:
        uploader = db.execute(select(User).where(User.email == "uploader@example.com")).scalar_one()
        v3 = create_new_version(
            db,
            artwork_id=ids["artwork_id"],
            actor=uploader,
            storage_path="sample/v3.png",
            file_sha256="d" * 64,
            mime_type="image/png",
        )
        db.commit()
        v3_id = v3.id

    _complete_all_5(v3_id, 1)

    with SessionMaker() as db:
        rtps = db.execute(
            select(ArtworkVersion).where(
                ArtworkVersion.artwork_id == ids["artwork_id"],
                ArtworkVersion.status == VersionStatus.READY_TO_PRINT,
            )
        ).scalars().all()
        assert [v.id for v in rtps] == [v3_id]
        v2_ref = db.get(ArtworkVersion, v2_id)
        assert v2_ref is not None and v2_ref.status == VersionStatus.SUPERSEDED
        art = db.get(Artwork, ids["artwork_id"])
        assert art is not None and art.ready_to_print_version_id == v3_id

        demoted_events = db.execute(
            select(AuditEvent).where(
                AuditEvent.event_type == "READY_TO_PRINT_DEMOTED",
                AuditEvent.entity_id == v2_id,
            )
        ).scalars().all()
        assert len(demoted_events) == 1


def test_audit_chain_tamper_delete_and_reorder_detection(wf_env) -> None:
    client, SessionMaker, ids = wf_env
    vid = ids["version_id"]
    state = _submit_v1(client, vid, 1)
    csrf_dl = _login(client, "design_lead@example.com")
    assert client.post(f"/versions/{vid}/approve", json={"lock_version": state["lock_version"]}, headers={"X-CSRF-Token": csrf_dl}).status_code == 200

    # RBAC: uploader cannot access /audit/verify or /audit/events
    _login(client, "uploader@example.com")
    assert client.get("/audit/verify").status_code == 403
    assert client.get("/audit/events").status_code == 403

    # Regulatory / quality / admin can verify valid chain
    _login(client, "quality@example.com")
    ok = client.get("/audit/verify").json()
    assert ok["valid"] is True
    assert ok["checked_count"] >= 4

    # Tamper a hash field directly -> valid=False, broken_at_seq=2
    with SessionMaker() as db:
        ev2 = db.execute(select(AuditEvent).where(AuditEvent.seq == 2)).scalar_one()
        orig_hash = ev2.this_hash
        ev2.this_hash = "f" * 64
        db.commit()

    tampered = client.get("/audit/verify").json()
    assert tampered["valid"] is False
    assert tampered["broken_at_seq"] == 2

    # Restore hash, then delete seq=2 -> gap detected!
    with SessionMaker() as db:
        ev2 = db.execute(select(AuditEvent).where(AuditEvent.seq == 2)).scalar_one()
        ev2.this_hash = orig_hash
        db.commit()
    assert client.get("/audit/verify").json()["valid"] is True

    with SessionMaker() as db:
        db.execute(delete(AuditEvent).where(AuditEvent.seq == 2))
        db.commit()
    deleted = client.get("/audit/verify").json()
    assert deleted["valid"] is False
    assert deleted["broken_at_seq"] == 3

    # Reorder events (swap seq 1 and seq 3) -> detected!
    with SessionMaker() as db:
        rows = db.execute(select(AuditEvent).order_by(AuditEvent.seq)).scalars().all()
        first, last = rows[0], rows[-1]
        s1, s2 = first.seq, last.seq
        first.seq = 999999
        db.flush()
        last.seq = s1
        db.flush()
        first.seq = s2
        db.commit()
        assert verify_audit_chain(db)["valid"] is False


def test_concurrent_approvals_only_one_wins(tmp_path) -> None:
    db_file = tmp_path / "concurrency.db"
    engine = _setup_sqlite_engine(f"sqlite:///{db_file}")
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)

    with SessionMaker() as db:
        pwd = hash_password("Pass!123")
        uploader = User(email="u@test.com", password_hash=pwd, full_name="U", role=UserRole.UPLOADER)
        dl1 = User(email="dl1@test.com", password_hash=pwd, full_name="DL1", role=UserRole.DESIGN_LEAD)
        dl2 = User(email="dl2@test.com", password_hash=pwd, full_name="DL2", role=UserRole.DESIGN_LEAD)
        prod = Product(
            product_code="PC1",
            product_name="Race Serum",
            variant="",
            net_quantity="30 ml",
            net_qty_value=Decimal("30"),
            net_qty_unit="ml",
            mrp_inr=Decimal("100"),
            ingredients_in_order=["Aqua"],
            approved_claims=["Mild"],
        )
        db.add_all([uploader, dl1, dl2, prod])
        db.flush()
        art = Artwork(product_id=prod.id, display_label="Race", created_by=uploader.id)
        db.add(art)
        db.flush()
        ver = ArtworkVersion(
            artwork_id=art.id,
            version_number=1,
            storage_bucket="artworks",
            storage_path="r/v1.png",
            file_sha256="e" * 64,
            mime_type="image/png",
            panels_detected=["front", "back"],
            uploaded_by=uploader.id,
            status=VersionStatus.VALIDATED,
            lock_version=1,
        )
        db.add(ver)
        db.commit()
        submit_version(db, version_id=ver.id, actor=uploader, expected_lock_version=1)
        db.commit()
        vid, dl1_id, dl2_id = ver.id, dl1.id, dl2.id

    barrier = threading.Barrier(2)
    results: list[str] = []
    res_lock = threading.Lock()
    sqlite_write_lock = threading.Lock()

    def _worker(actor_id: uuid.UUID) -> None:
        barrier.wait()
        with sqlite_write_lock:
            with SessionMaker() as db:
                actor = db.get(User, actor_id)
                try:
                    approve_stage(db, version_id=vid, actor=actor, expected_lock_version=2)
                    db.commit()
                    outcome = "OK"
                except WorkflowError as exc:
                    db.rollback()
                    outcome = f"{exc.status_code}:{exc.code}"
        with res_lock:
            results.append(outcome)

    t1 = threading.Thread(target=_worker, args=(dl1_id,))
    t2 = threading.Thread(target=_worker, args=(dl2_id,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(results) == ["409:CONFLICT", "OK"]
    engine.dispose()
