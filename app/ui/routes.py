"""Jinja2 + HTMX UI routes: dashboard, upload, detail, version history, approvals, audit."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import asc, desc, select
from sqlalchemy.orm import Session

from app.audit import append_audit_event, verify_audit_chain
from app.auth.deps import get_current_user, get_optional_session, require_role, verify_csrf
from app.config import get_settings
from app.db import get_db
from app.exports.csv_export import _product_to_record
from app.extraction.extractor import extract_artwork
from app.models import (
    Approval,
    Artwork,
    ArtworkVersion,
    AuditEvent,
    ExtractionMethod,
    Finding,
    Product,
    ReviewStatus,
    SessionRecord,
    User,
    UserRole,
    ValidationRun,
    ValidationRunStatus,
    VersionStatus,
)
from app.rules import evaluate_artwork
from app.rules.models import format_detail
from app.ui.storage import UploadValidationError, resolve_safe_storage_path, save_uploaded_artwork
from app.workflow.service import STAGE_ROLES, create_new_version, submit_version

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ui"])

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

_AUDIT_ROLES = (UserRole.REGULATORY, UserRole.QUALITY, UserRole.ADMIN)
_UPLOAD_ROLES = (UserRole.UPLOADER, UserRole.DESIGN_LEAD, UserRole.ADMIN)


def _role_str(role: UserRole | str) -> str:
    return role.value if isinstance(role, UserRole) else str(role)


def _stage_role_name(stage: int | None) -> str | None:
    if stage is None or stage not in STAGE_ROLES:
        return None
    return STAGE_ROLES[stage].value


def _stage_role_label(stage: int | None) -> str:
    name = _stage_role_name(stage)
    return name.replace("_", " ").title() if name else "—"


def _format_duration(prev_dt: datetime | None, cur_dt: datetime | None) -> str:
    if prev_dt is None or cur_dt is None:
        return "—"
    p = prev_dt.astimezone(timezone.utc) if prev_dt.tzinfo else prev_dt.replace(tzinfo=timezone.utc)
    c = cur_dt.astimezone(timezone.utc) if cur_dt.tzinfo else cur_dt.replace(tzinfo=timezone.utc)
    secs = max(0, int((c - p).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    return f"{secs // 3600}h {(secs % 3600) // 60}m"


def _auth_context(session_row: SessionRecord, user: User) -> dict[str, Any]:
    role_val = _role_str(user.role)
    return {
        "user": user,
        "role": role_val,
        "csrf_token": session_row.csrf_token,
        "can_audit": role_val in {r.value for r in _AUDIT_ROLES},
        "can_upload": role_val in {r.value for r in _UPLOAD_ROLES},
    }


def _require_html_session(
    session_row: SessionRecord | None,
    db: Session,
) -> tuple[SessionRecord, User] | None:
    if session_row is None:
        return None
    user = db.get(User, session_row.user_id)
    if user is None or not user.is_active:
        return None
    return session_row, user


def _run_validation_for_version(
    db: Session,
    *,
    version: ArtworkVersion,
    product: Product,
    actor: User,
    file_path: Path,
) -> ValidationRun:
    """Run deterministic extraction + rule engine and persist ValidationRun + Findings."""
    settings = get_settings()
    started_at = datetime.now(timezone.utc)
    extraction = extract_artwork(file_path, conf_threshold=settings.ocr_confidence_threshold)
    finished_at = datetime.now(timezone.utc)

    version.panels_detected = extraction.panels_detected
    version.page_count = extraction.page_count

    run = ValidationRun(
        artwork_version_id=version.id,
        triggered_by=actor.id,
        extraction_method=ExtractionMethod(extraction.extraction_method),
        overall_ocr_confidence=(
            Decimal(str(round(extraction.overall_ocr_confidence, 3)))
            if extraction.overall_ocr_confidence is not None
            else None
        ),
        raw_extraction=extraction.to_dict(),
        rule_engine_version=settings.rule_engine_version,
        status=ValidationRunStatus.COMPLETED if extraction.spans else ValidationRunStatus.FAILED,
        error_summary="; ".join(extraction.warnings) if extraction.warnings else None,
        started_at=started_at,
        finished_at=finished_at,
    )
    db.add(run)
    db.flush()

    output = evaluate_artwork(
        extraction,
        product=_product_to_record(product),
        artwork_version_id=str(version.id),
        conf_threshold=settings.ocr_confidence_threshold,
    )

    for rf in output.findings:
        db.add(
            Finding(
                validation_run_id=run.id,
                artwork_version_id=version.id,
                error_type=rf.error_type,
                rule_ids=list(rf.rule_ids),
                detail=format_detail(rf.rule_ids, rf.message),
                extracted_value=rf.extracted_value,
                expected_value=rf.expected_value,
                evidence=dict(rf.evidence),
                confidence=(
                    Decimal(str(round(rf.confidence, 3)))
                    if rf.confidence is not None
                    else None
                ),
                review_status=ReviewStatus(rf.review_status),
                dedupe_key=rf.dedupe_key,
            )
        )

    version.status = VersionStatus.VALIDATED
    db.flush()

    append_audit_event(
        db,
        event_type="VALIDATION_COMPLETED",
        entity_type="artwork_version",
        entity_id=version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(version.artwork_id),
            "version_number": version.version_number,
            "validation_run_id": str(run.id),
            "findings_count": len(output.findings),
            "extraction_method": extraction.extraction_method,
            "review_flag": extraction.review_flag,
        },
    )
    db.flush()
    return run


@router.get("/", include_in_schema=False)
def root_redirect(
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if _require_html_session(session_row, db) is not None:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> Response:
    auth = _require_html_session(session_row, db)
    if auth is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    sess, user = auth
    role_val = _role_str(user.role)

    artworks = db.execute(
        select(Artwork, Product)
        .join(Product, Artwork.product_id == Product.id)
        .order_by(Artwork.display_label)
    ).all()

    rows: list[dict[str, Any]] = []
    pending_for_me = 0
    for artwork, product in artworks:
        latest_ver = db.execute(
            select(ArtworkVersion)
            .where(ArtworkVersion.artwork_id == artwork.id)
            .order_by(desc(ArtworkVersion.version_number))
            .limit(1)
        ).scalar_one_or_none()
        if latest_ver is None:
            continue
        waiting_role = _stage_role_name(latest_ver.current_stage)
        waiting_label = _stage_role_label(latest_ver.current_stage)
        is_my_turn = (
            latest_ver.status == VersionStatus.IN_REVIEW
            and waiting_role == role_val
            and latest_ver.uploaded_by != user.id
        )
        if is_my_turn:
            pending_for_me += 1
        rows.append(
            {
                "artwork_id": str(artwork.id),
                "display_label": artwork.display_label,
                "product_name": product.product_name,
                "product_code": product.product_code,
                "latest_version": latest_ver.version_number,
                "status": latest_ver.status.value,
                "current_stage": latest_ver.current_stage,
                "waiting_on": waiting_label,
                "is_my_turn": is_my_turn,
                "updated_at": latest_ver.created_at,
            }
        )

    ctx = _auth_context(sess, user)
    ctx.update({"artworks": rows, "pending_for_me": pending_for_me})
    return templates.TemplateResponse(request=request, name="dashboard.html", context=ctx)


@router.get("/artworks/new", response_class=HTMLResponse)
def artwork_new_page(
    request: Request,
    error: str | None = None,
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> Response:
    auth = _require_html_session(session_row, db)
    if auth is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    sess, user = auth
    if _role_str(user.role) not in {r.value for r in _UPLOAD_ROLES}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Upload role required")

    products = db.execute(select(Product).order_by(Product.product_code)).scalars().all()
    ctx = _auth_context(sess, user)
    ctx.update({"products": products, "error": error})
    return templates.TemplateResponse(request=request, name="artwork_new.html", context=ctx)


@router.post("/artworks/upload", dependencies=[Depends(verify_csrf)])
async def upload_artwork(
    request: Request,
    file: UploadFile = File(...),
    product_id: str = Form(...),
    display_label: str = Form(default=""),
    user: User = Depends(require_role(*_UPLOAD_ROLES)),
    db: Session = Depends(get_db),
) -> Response:
    products = db.execute(select(Product).order_by(Product.product_code)).scalars().all()

    def _render_error(msg: str, code: int = 422) -> HTMLResponse:
        # Retrieve current session CSRF token from cookie-bound session.
        raw_sess = request.cookies.get(get_settings().session_cookie_name)
        from app.auth.security import hash_token

        sess_obj = (
            db.execute(select(SessionRecord).where(SessionRecord.token_hash == hash_token(raw_sess))).scalar_one_or_none()
            if raw_sess
            else None
        )
        ctx = {
            "user": user,
            "role": _role_str(user.role),
            "csrf_token": sess_obj.csrf_token if sess_obj else "",
            "can_audit": _role_str(user.role) in {r.value for r in _AUDIT_ROLES},
            "can_upload": True,
            "products": products,
            "error": msg,
        }
        return templates.TemplateResponse(request=request, name="artwork_new.html", context=ctx, status_code=code)

    try:
        prod_uuid = uuid.UUID(product_id)
    except ValueError:
        return _render_error("Please select a valid product.")

    product = db.get(Product, prod_uuid)
    if product is None:
        return _render_error("Selected product does not exist.")

    content = await file.read()
    try:
        rel_path, sha_hex, mime_type = save_uploaded_artwork(content, file.content_type, file.filename)
    except UploadValidationError as exc:
        return _render_error(str(exc), code=422)

    clean_label = display_label.strip() or Path(file.filename or "Artwork").stem[:120]

    artwork = Artwork(product_id=product.id, display_label=clean_label, created_by=user.id)
    db.add(artwork)
    db.flush()

    version = ArtworkVersion(
        artwork_id=artwork.id,
        version_number=1,
        storage_bucket="local",
        storage_path=rel_path,
        file_sha256=sha_hex,
        mime_type=mime_type,
        panels_detected=[],
        uploaded_by=user.id,
        include_in_export=True,
        status=VersionStatus.DRAFT,
        current_stage=None,
        lock_version=1,
    )
    db.add(version)
    db.flush()
    artwork.current_version_id = version.id

    append_audit_event(
        db,
        event_type="VERSION_UPLOADED",
        entity_type="artwork_version",
        entity_id=version.id,
        actor_id=user.id,
        payload={
            "artwork_id": str(artwork.id),
            "version_number": 1,
            "file_sha256": sha_hex,
            "include_in_export": True,
        },
    )

    saved_path = resolve_safe_storage_path(rel_path)
    if saved_path is not None:
        _run_validation_for_version(db, version=version, product=product, actor=user, file_path=saved_path)

    submit_version(db, version_id=version.id, actor=user, expected_lock_version=version.lock_version)
    db.commit()

    return RedirectResponse(url=f"/artworks/{artwork.id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/artworks/{artwork_id}/versions", dependencies=[Depends(verify_csrf)])
async def upload_new_version(
    artwork_id: str,
    file: UploadFile = File(...),
    user: User = Depends(require_role(*_UPLOAD_ROLES)),
    db: Session = Depends(get_db),
) -> Response:
    try:
        art_uuid = uuid.UUID(artwork_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid artwork_id") from exc

    artwork = db.get(Artwork, art_uuid)
    if artwork is None:
        raise HTTPException(status_code=404, detail="Artwork not found")
    product = db.get(Product, artwork.product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")

    content = await file.read()
    try:
        rel_path, sha_hex, mime_type = save_uploaded_artwork(content, file.content_type, file.filename)
    except UploadValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    new_ver = create_new_version(
        db,
        artwork_id=artwork.id,
        actor=user,
        storage_path=rel_path,
        file_sha256=sha_hex,
        mime_type=mime_type,
        storage_bucket="local",
    )

    saved_path = resolve_safe_storage_path(rel_path)
    if saved_path is not None:
        _run_validation_for_version(db, version=new_ver, product=product, actor=user, file_path=saved_path)

    submit_version(db, version_id=new_ver.id, actor=user, expected_lock_version=new_ver.lock_version)
    db.commit()

    return RedirectResponse(url=f"/artworks/{artwork.id}?ver={new_ver.version_number}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/versions/{version_id}/file")
def preview_version_file(
    version_id: str,
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    try:
        vid = uuid.UUID(version_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid version_id") from exc

    version = db.get(ArtworkVersion, vid)
    if version is None:
        raise HTTPException(status_code=404, detail="Version not found")

    path = resolve_safe_storage_path(version.storage_path)
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(path=str(path), media_type=version.mime_type)


@router.get("/artworks/{artwork_id}", response_class=HTMLResponse)
def artwork_detail(
    artwork_id: str,
    request: Request,
    ver: int | None = Query(default=None),
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> Response:
    auth = _require_html_session(session_row, db)
    if auth is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    sess, user = auth
    role_val = _role_str(user.role)

    try:
        art_uuid = uuid.UUID(artwork_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid artwork_id") from exc

    artwork = db.get(Artwork, art_uuid)
    if artwork is None:
        raise HTTPException(status_code=404, detail="Artwork not found")
    product = db.get(Product, artwork.product_id)

    versions = db.execute(
        select(ArtworkVersion)
        .where(ArtworkVersion.artwork_id == artwork.id)
        .order_by(desc(ArtworkVersion.version_number))
    ).scalars().all()
    if not versions:
        raise HTTPException(status_code=404, detail="No versions found")

    selected = next((v for v in versions if ver is not None and v.version_number == ver), versions[0])

    # Load uploader names for version switcher.
    user_ids = {v.uploaded_by for v in versions if v.uploaded_by is not None}
    approvals_by_ver: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for v in versions:
        app_rows = db.execute(
            select(Approval).where(Approval.artwork_version_id == v.id).order_by(asc(Approval.decided_at))
        ).scalars().all()
        for a in app_rows:
            user_ids.add(a.decided_by)
        prev_ts: datetime | None = v.created_at
        timeline: list[dict[str, Any]] = []
        for a in app_rows:
            timeline.append(
                {
                    "stage": a.stage,
                    "role": a.required_role.replace("_", " ").title(),
                    "actor_id": a.decided_by,
                    "decision": a.decision.value,
                    "comment": a.comment,
                    "decided_at": a.decided_at,
                    "duration": _format_duration(prev_ts, a.decided_at),
                }
            )
            prev_ts = a.decided_at
        approvals_by_ver[v.id] = timeline

    users_map = {
        u.id: u.full_name
        for u in (db.execute(select(User).where(User.id.in_(user_ids))).scalars().all() if user_ids else [])
    }

    # Latest validation run & findings grouped by review_status (FAIL -> REVIEW_REQUIRED -> PASS).
    latest_run = db.execute(
        select(ValidationRun)
        .where(ValidationRun.artwork_version_id == selected.id)
        .order_by(desc(ValidationRun.started_at))
        .limit(1)
    ).scalar_one_or_none()

    grouped_findings: dict[str, list[Finding]] = {"FAIL": [], "REVIEW_REQUIRED": [], "PASS": []}
    if latest_run is not None:
        all_findings = db.execute(
            select(Finding).where(Finding.validation_run_id == latest_run.id)
        ).scalars().all()
        for f in all_findings:
            grouped_findings.setdefault(f.review_status.value, []).append(f)

    waiting_role = _stage_role_name(selected.current_stage)
    can_act = (
        selected.status == VersionStatus.IN_REVIEW
        and waiting_role == role_val
        and selected.uploaded_by != user.id
    )
    can_resubmit = selected.status in (VersionStatus.REJECTED, VersionStatus.VALIDATED, VersionStatus.DRAFT)

    ctx = _auth_context(sess, user)
    ctx.update(
        {
            "artwork": artwork,
            "product": product,
            "versions": versions,
            "selected": selected,
            "latest_run": latest_run,
            "grouped_findings": grouped_findings,
            "actionable_count": len(grouped_findings["FAIL"]) + len(grouped_findings["REVIEW_REQUIRED"]),
            "waiting_on": _stage_role_label(selected.current_stage),
            "waiting_role": waiting_role,
            "can_act": can_act,
            "can_resubmit": can_resubmit,
            "is_self_upload": selected.uploaded_by == user.id,
            "approvals_by_ver": approvals_by_ver,
            "users_map": users_map,
            "is_pdf": selected.mime_type == "application/pdf",
        }
    )
    return templates.TemplateResponse(request=request, name="artwork_detail.html", context=ctx)


@router.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    entity_id: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    verify: int = Query(default=0),
    page: int = Query(default=1, ge=1),
    session_row: SessionRecord | None = Depends(get_optional_session),
    db: Session = Depends(get_db),
) -> Response:
    auth = _require_html_session(session_row, db)
    if auth is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    sess, user = auth
    if _role_str(user.role) not in {r.value for r in _AUDIT_ROLES}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient role permissions")

    page_size = 50
    stmt = select(AuditEvent)
    if entity_id:
        try:
            stmt = stmt.where(AuditEvent.entity_id == uuid.UUID(entity_id))
        except ValueError:
            pass
    if event_type:
        stmt = stmt.where(AuditEvent.event_type == event_type)

    rows = db.execute(
        stmt.order_by(desc(AuditEvent.seq)).offset((page - 1) * page_size).limit(page_size)
    ).scalars().all()

    actor_ids = {r.actor_id for r in rows if r.actor_id is not None}
    actors_map = {
        u.id: u.full_name
        for u in (db.execute(select(User).where(User.id.in_(actor_ids))).scalars().all() if actor_ids else [])
    }

    verify_result = verify_audit_chain(db) if verify else None

    ctx = _auth_context(sess, user)
    ctx.update(
        {
            "events": rows,
            "actors_map": actors_map,
            "entity_id": entity_id or "",
            "event_type": event_type or "",
            "page": page,
            "verify_result": verify_result,
        }
    )
    return templates.TemplateResponse(request=request, name="audit.html", context=ctx)
