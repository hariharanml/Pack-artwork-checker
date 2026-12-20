"""Transactional 5-stage approval workflow enforcing R4.1–R4.5 + optimistic lock.

Every state mutation runs inside the caller's DB transaction alongside its
SHA-256 hash-chained audit_events entry.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import desc, func, select, update
from sqlalchemy.orm import Session

from app.audit import append_audit_event
from app.models import (
    Approval,
    ApprovalDecision,
    Artwork,
    ArtworkVersion,
    AuditEvent,
    User,
    UserRole,
    VersionStatus,
)
from app.notifications.outbox import enqueue_notification

# R4.1: Strict 5-stage approval order.
STAGE_ROLES: dict[int, UserRole] = {
    1: UserRole.DESIGN_LEAD,
    2: UserRole.BRAND_MANAGER,
    3: UserRole.REGULATORY,
    4: UserRole.QUALITY,
    5: UserRole.PRINT_VENDOR,
}

_RESET_EVENT_TYPES = ("VERSION_UPLOADED", "WORKFLOW_RESET", "WORKFLOW_SUBMITTED", "RESUBMITTED")


class WorkflowError(Exception):
    """Structured workflow rule violation mapped cleanly to HTTP responses."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _role_value(role: UserRole | str) -> str:
    return role.value if isinstance(role, UserRole) else str(role)


def _load_version_or_404(db: Session, version_id: uuid.UUID) -> ArtworkVersion:
    version = db.get(ArtworkVersion, version_id)
    if version is None:
        raise WorkflowError(404, "VERSION_NOT_FOUND", f"ArtworkVersion {version_id} not found")
    return version


def _optimistic_update_version(
    db: Session,
    *,
    version_id: uuid.UUID,
    expected_lock_version: int,
    values: dict[str, object],
) -> int:
    """Atomically update artwork_versions guarded by lock_version.

    Raises 409 CONFLICT if zero rows match (concurrent update or stale client lock).
    Returns the new lock_version.
    """
    new_lock = expected_lock_version + 1
    update_values = dict(values)
    update_values["lock_version"] = new_lock
    res = db.execute(
        update(ArtworkVersion)
        .where(
            ArtworkVersion.id == version_id,
            ArtworkVersion.lock_version == expected_lock_version,
        )
        .values(**update_values)
    )
    if res.rowcount != 1:
        raise WorkflowError(
            409,
            "CONFLICT",
            f"Optimistic lock conflict on version {version_id} (expected lock_version={expected_lock_version})",
        )
    db.expire_all()
    return new_lock


def _latest_cycle_start_at(db: Session, version_id: uuid.UUID) -> datetime | None:
    """Return timestamp of the latest workflow cycle start/reset event for this version."""
    ev = db.execute(
        select(AuditEvent.created_at)
        .where(
            AuditEvent.entity_id == version_id,
            AuditEvent.event_type.in_(_RESET_EVENT_TYPES),
        )
        .order_by(desc(AuditEvent.seq))
        .limit(1)
    ).scalar_one_or_none()
    if ev is None:
        return None
    return ev.astimezone(timezone.utc) if ev.tzinfo else ev.replace(tzinfo=timezone.utc)


def _approved_stages_in_current_cycle(db: Session, version_id: uuid.UUID) -> set[int]:
    """Return set of stages with APPROVED records since the latest cycle start/reset."""
    cycle_start = _latest_cycle_start_at(db, version_id)
    stmt = select(Approval.stage, Approval.decided_at).where(
        Approval.artwork_version_id == version_id,
        Approval.decision == ApprovalDecision.APPROVED,
    )
    rows = db.execute(stmt).all()
    approved: set[int] = set()
    for stage, decided_at in rows:
        if cycle_start is None:
            approved.add(int(stage))
        else:
            ts = decided_at.astimezone(timezone.utc) if decided_at.tzinfo else decided_at.replace(tzinfo=timezone.utc)
            if ts >= cycle_start:
                approved.add(int(stage))
    return approved


def submit_version(
    db: Session,
    *,
    version_id: uuid.UUID,
    actor: User,
    expected_lock_version: int,
) -> ArtworkVersion:
    """Transition DRAFT / VALIDATED / REJECTED -> IN_REVIEW(stage=1)."""
    version = _load_version_or_404(db, version_id)
    if version.status == VersionStatus.SUPERSEDED:
        raise WorkflowError(409, "VERSION_SUPERSEDED", "Cannot submit a superseded version")
    if version.status not in (VersionStatus.DRAFT, VersionStatus.VALIDATED, VersionStatus.REJECTED):
        raise WorkflowError(
            409,
            "WRONG_STEP",
            f"Version in status '{version.status.value}' cannot be submitted for review",
        )

    is_resubmit = version.status == VersionStatus.REJECTED
    _optimistic_update_version(
        db,
        version_id=version.id,
        expected_lock_version=expected_lock_version,
        values={"status": VersionStatus.IN_REVIEW, "current_stage": 1},
    )
    event_type = "RESUBMITTED" if is_resubmit else "WORKFLOW_SUBMITTED"
    append_audit_event(
        db,
        event_type=event_type,
        entity_type="artwork_version",
        entity_id=version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(version.artwork_id),
            "version_number": version.version_number,
            "from_status": version.status.value,
            "to_status": VersionStatus.IN_REVIEW.value,
            "current_stage": 1,
        },
    )
    db.flush()
    return _load_version_or_404(db, version_id)


def approve_stage(
    db: Session,
    *,
    version_id: uuid.UUID,
    actor: User,
    expected_lock_version: int,
    comment: str | None = None,
    expected_stage: int | None = None,
) -> ArtworkVersion:
    """Approve the current workflow stage enforcing R4.1, R4.4, R4.5, and optimistic locking."""
    version = _load_version_or_404(db, version_id)

    if version.status == VersionStatus.SUPERSEDED:
        raise WorkflowError(409, "VERSION_SUPERSEDED", "Cannot approve a superseded version")
    if version.status != VersionStatus.IN_REVIEW or version.current_stage is None:
        raise WorkflowError(
            409,
            "WRONG_STEP",
            f"Version is not IN_REVIEW (status={version.status.value}, stage={version.current_stage})",
        )

    # Check optimistic lock before role check so concurrent/duplicate requests with
    # a stale lock_version deterministically receive 409 CONFLICT instead of 403 WRONG_ROLE.
    if version.lock_version != expected_lock_version:
        raise WorkflowError(
            409,
            "CONFLICT",
            f"Optimistic lock conflict on version {version.id} (expected lock_version={expected_lock_version}, actual={version.lock_version})",
        )

    stage = int(version.current_stage)

    # Explicit stage hint mismatch -> 409 WRONG_STEP (catches out-of-order / skipped stages).
    if expected_stage is not None and int(expected_stage) != stage:
        raise WorkflowError(
            409,
            "WRONG_STEP",
            f"Expected stage {expected_stage}, but version is currently at stage {stage}",
        )

    # R4.4: Uploader cannot approve their own version (even if admin).
    if version.uploaded_by is not None and actor.id == version.uploaded_by:
        raise WorkflowError(
            403,
            "SELF_APPROVAL_FORBIDDEN",
            "Uploader cannot approve a version they uploaded (R4.4)",
        )

    # R4.1: Actor role must match the role required for the current stage.
    required_role = STAGE_ROLES[stage]
    if _role_value(actor.role) != required_role.value:
        raise WorkflowError(
            403,
            "WRONG_ROLE",
            f"Stage {stage} requires role '{required_role.value}', got '{_role_value(actor.role)}'",
        )

    # Optimistic lock check before writing Approval row so concurrent duplicates get 409 with zero duplicate rows.
    approved_prior = _approved_stages_in_current_cycle(db, version.id)
    missing_prior = [s for s in range(1, stage) if s not in approved_prior]
    if missing_prior:
        raise WorkflowError(
            409,
            "WRONG_STEP",
            f"Cannot approve stage {stage}; prior stage(s) {missing_prior} not approved in current cycle (R4.1)",
        )

    if stage == 5:
        # R4.5: Demote any other READY_TO_PRINT version of the SAME artwork_id to SUPERSEDED.
        other_rtps = db.execute(
            select(ArtworkVersion).where(
                ArtworkVersion.artwork_id == version.artwork_id,
                ArtworkVersion.id != version.id,
                ArtworkVersion.status == VersionStatus.READY_TO_PRINT,
            )
        ).scalars().all()
        demoted_ids: list[str] = []
        for other in other_rtps:
            other.status = VersionStatus.SUPERSEDED
            other.current_stage = None
            other.lock_version = other.lock_version + 1
            demoted_ids.append(str(other.id))
            append_audit_event(
                db,
                event_type="READY_TO_PRINT_DEMOTED",
                entity_type="artwork_version",
                entity_id=other.id,
                actor_id=actor.id,
                payload={
                    "artwork_id": str(version.artwork_id),
                    "demoted_version_number": other.version_number,
                    "replaced_by_version_id": str(version.id),
                    "replaced_by_version_number": version.version_number,
                },
            )
        db.flush()

        _optimistic_update_version(
            db,
            version_id=version.id,
            expected_lock_version=expected_lock_version,
            values={"status": VersionStatus.READY_TO_PRINT, "current_stage": None},
        )
        artwork = db.get(Artwork, version.artwork_id)
        if artwork is not None:
            artwork.ready_to_print_version_id = version.id
            artwork.current_version_id = version.id
    else:
        _optimistic_update_version(
            db,
            version_id=version.id,
            expected_lock_version=expected_lock_version,
            values={"status": VersionStatus.IN_REVIEW, "current_stage": stage + 1},
        )

    clean_comment = comment.strip() if comment and comment.strip() else None
    approval = Approval(
        artwork_version_id=version.id,
        stage=stage,
        required_role=required_role.value,
        decided_by=actor.id,
        decision=ApprovalDecision.APPROVED,
        comment=clean_comment,
    )
    db.add(approval)
    db.flush()

    ev_approved = append_audit_event(
        db,
        event_type="STAGE_APPROVED",
        entity_type="artwork_version",
        entity_id=version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(version.artwork_id),
            "version_number": version.version_number,
            "stage": stage,
            "role": required_role.value,
            "comment": clean_comment,
            "next_stage": None if stage == 5 else stage + 1,
        },
    )

    artwork_obj = db.get(Artwork, version.artwork_id)
    display_label = artwork_obj.display_label if artwork_obj is not None else str(version.artwork_id)

    if stage == 5:
        ev_rtp = append_audit_event(
            db,
            event_type="MARKED_READY_TO_PRINT",
            entity_type="artwork_version",
            entity_id=version.id,
            actor_id=actor.id,
            payload={
                "artwork_id": str(version.artwork_id),
                "version_number": version.version_number,
                "demoted_version_ids": demoted_ids,
            },
        )
        # Notify uploader that all 5 approvals are complete (never notify actor).
        if version.uploaded_by is not None and version.uploaded_by != actor.id:
            uploader_user = db.get(User, version.uploaded_by)
            if uploader_user is not None and uploader_user.is_active:
                enqueue_notification(
                    db,
                    audit_event_id=ev_rtp.id,
                    recipient_email=uploader_user.email,
                    subject=f"[Pack Check] {display_label} v{version.version_number} is Ready to Print",
                    template_key="marked_ready_to_print",
                    payload={
                        "display_label": display_label,
                        "version_number": version.version_number,
                        "stage_name": required_role.value.replace("_", " ").title(),
                        "action": "Ready to Print",
                        "comment": clean_comment,
                    },
                )
    else:
        # Notify next stage role's active user(s), excluding the actor who just acted.
        next_role = STAGE_ROLES[stage + 1]
        recipients = db.execute(
            select(User).where(
                User.role == next_role,
                User.is_active.is_(True),
                User.id != actor.id,
            )
        ).scalars().all()
        for recipient in recipients:
            enqueue_notification(
                db,
                audit_event_id=ev_approved.id,
                recipient_email=recipient.email,
                subject=f"[Pack Check] Approval needed: {display_label} v{version.version_number} ({next_role.value.replace('_', ' ').title()})",
                template_key="stage_approved",
                payload={
                    "display_label": display_label,
                    "version_number": version.version_number,
                    "stage_name": required_role.value.replace("_", " ").title(),
                    "next_stage_name": next_role.value.replace("_", " ").title(),
                    "action": "Approved",
                    "comment": clean_comment,
                },
            )

    db.flush()
    return _load_version_or_404(db, version_id)


def reject_stage(
    db: Session,
    *,
    version_id: uuid.UUID,
    actor: User,
    expected_lock_version: int,
    comment: str | None,
) -> ArtworkVersion:
    """Reject the current stage (R4.2 requires non-empty comment; R4.4 blocks self-action)."""
    clean_comment = (comment or "").strip()
    if not clean_comment:
        raise WorkflowError(
            422,
            "COMMENT_REQUIRED",
            "Rejection requires a non-empty comment (R4.2)",
        )

    version = _load_version_or_404(db, version_id)
    if version.status == VersionStatus.SUPERSEDED:
        raise WorkflowError(409, "VERSION_SUPERSEDED", "Cannot reject a superseded version")
    if version.status != VersionStatus.IN_REVIEW or version.current_stage is None:
        raise WorkflowError(
            409,
            "WRONG_STEP",
            f"Version is not IN_REVIEW (status={version.status.value}, stage={version.current_stage})",
        )

    # Check optimistic lock before role check so concurrent/duplicate requests with
    # a stale lock_version deterministically receive 409 CONFLICT instead of 403 WRONG_ROLE.
    if version.lock_version != expected_lock_version:
        raise WorkflowError(
            409,
            "CONFLICT",
            f"Optimistic lock conflict on version {version.id} (expected lock_version={expected_lock_version}, actual={version.lock_version})",
        )

    stage = int(version.current_stage)
    # R4.4: Separation of duties on rejection as well.
    if version.uploaded_by is not None and actor.id == version.uploaded_by:
        raise WorkflowError(
            403,
            "SELF_APPROVAL_FORBIDDEN",
            "Uploader cannot approve or reject a version they uploaded (R4.4)",
        )

    required_role = STAGE_ROLES[stage]
    if _role_value(actor.role) != required_role.value:
        raise WorkflowError(
            403,
            "WRONG_ROLE",
            f"Stage {stage} requires role '{required_role.value}', got '{_role_value(actor.role)}'",
        )

    _optimistic_update_version(
        db,
        version_id=version.id,
        expected_lock_version=expected_lock_version,
        values={"status": VersionStatus.REJECTED, "current_stage": None},
    )

    approval = Approval(
        artwork_version_id=version.id,
        stage=stage,
        required_role=required_role.value,
        decided_by=actor.id,
        decision=ApprovalDecision.REJECTED,
        comment=clean_comment,
    )
    db.add(approval)
    db.flush()

    ev_rejected = append_audit_event(
        db,
        event_type="STAGE_REJECTED",
        entity_type="artwork_version",
        entity_id=version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(version.artwork_id),
            "version_number": version.version_number,
            "stage": stage,
            "role": required_role.value,
            "comment": clean_comment,
        },
    )
    # Notify uploader of rejection with required comment (never notify actor).
    if version.uploaded_by is not None and version.uploaded_by != actor.id:
        uploader_user = db.get(User, version.uploaded_by)
        if uploader_user is not None and uploader_user.is_active:
            artwork_obj = db.get(Artwork, version.artwork_id)
            display_label = artwork_obj.display_label if artwork_obj is not None else str(version.artwork_id)
            enqueue_notification(
                db,
                audit_event_id=ev_rejected.id,
                recipient_email=uploader_user.email,
                subject=f"[Pack Check] Rejected: {display_label} v{version.version_number} ({required_role.value.replace('_', ' ').title()})",
                template_key="stage_rejected",
                payload={
                    "display_label": display_label,
                    "version_number": version.version_number,
                    "stage_name": required_role.value.replace("_", " ").title(),
                    "action": "Rejected",
                    "comment": clean_comment,
                },
            )
    db.flush()
    return _load_version_or_404(db, version_id)


def create_new_version(
    db: Session,
    *,
    artwork_id: uuid.UUID,
    actor: User,
    storage_path: str,
    file_sha256: str,
    mime_type: str,
    storage_bucket: str = "artworks",
    panels_detected: list[str] | None = None,
    page_count: int = 1,
    supersede_existing_in_progress: bool = True,
) -> ArtworkVersion:
    """Create a revised artwork_version (R4.3): starts DRAFT, include_in_export=False, resets workflow."""
    artwork = db.get(Artwork, artwork_id)
    if artwork is None:
        raise WorkflowError(404, "ARTWORK_NOT_FOUND", f"Artwork {artwork_id} not found")

    superseded_ids: list[str] = []
    if supersede_existing_in_progress:
        prior_versions = db.execute(
            select(ArtworkVersion).where(
                ArtworkVersion.artwork_id == artwork_id,
                ArtworkVersion.status.in_(
                    [VersionStatus.DRAFT, VersionStatus.VALIDATED, VersionStatus.IN_REVIEW, VersionStatus.REJECTED]
                ),
            )
        ).scalars().all()
        for pv in prior_versions:
            pv.status = VersionStatus.SUPERSEDED
            pv.current_stage = None
            pv.lock_version = pv.lock_version + 1
            superseded_ids.append(str(pv.id))

    max_ver = db.execute(
        select(func.max(ArtworkVersion.version_number)).where(ArtworkVersion.artwork_id == artwork_id)
    ).scalar_one_or_none()
    next_ver = int(max_ver or 0) + 1

    new_version = ArtworkVersion(
        artwork_id=artwork_id,
        version_number=next_ver,
        storage_bucket=storage_bucket,
        storage_path=storage_path,
        file_sha256=file_sha256,
        mime_type=mime_type,
        page_count=page_count,
        panels_detected=panels_detected or [],
        uploaded_by=actor.id,
        include_in_export=False,
        status=VersionStatus.DRAFT,
        current_stage=None,
        lock_version=1,
    )
    db.add(new_version)
    db.flush()

    artwork.current_version_id = new_version.id

    append_audit_event(
        db,
        event_type="VERSION_UPLOADED",
        entity_type="artwork_version",
        entity_id=new_version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(artwork_id),
            "version_number": next_ver,
            "file_sha256": file_sha256,
            "include_in_export": False,
        },
    )
    append_audit_event(
        db,
        event_type="WORKFLOW_RESET",
        entity_type="artwork_version",
        entity_id=new_version.id,
        actor_id=actor.id,
        payload={
            "artwork_id": str(artwork_id),
            "version_number": next_ver,
            "superseded_version_ids": superseded_ids,
        },
    )
    db.flush()
    return new_version
