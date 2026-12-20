"""SQLAlchemy ORM models for Pack Artwork Checker.

Portable across PostgreSQL (Supabase production) and SQLite (unit tests):
- JSON columns use JSONB on PostgreSQL and JSON on SQLite.
- rule_ids uses TEXT[] on PostgreSQL and JSON list on SQLite.
- UUID primary/foreign keys use native UUID on PostgreSQL and CHAR(32) on SQLite.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


JsonType = JSON().with_variant(JSONB(), "postgresql")
StringListType = JSON().with_variant(ARRAY(Text()), "postgresql")


class UserRole(str, enum.Enum):
    UPLOADER = "uploader"
    DESIGN_LEAD = "design_lead"
    BRAND_MANAGER = "brand_manager"
    REGULATORY = "regulatory"
    QUALITY = "quality"
    PRINT_VENDOR = "print_vendor"
    ADMIN = "admin"


class VersionStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    IN_REVIEW = "IN_REVIEW"
    REJECTED = "REJECTED"
    READY_TO_PRINT = "READY_TO_PRINT"
    SUPERSEDED = "SUPERSEDED"


class ExtractionMethod(str, enum.Enum):
    PYMUPDF = "pymupdf"
    PADDLEOCR = "paddleocr"
    HYBRID = "hybrid"


class ValidationRunStatus(str, enum.Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class ReviewStatus(str, enum.Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"


class ApprovalDecision(str, enum.Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class NotificationStatus(str, enum.Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role", native_enum=False, length=32),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    sessions: Mapped[list[SessionRecord]] = relationship(back_populates="user")


class SessionRecord(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped[User] = relationship(back_populates="sessions")


class Product(Base):
    __tablename__ = "products"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String(255), nullable=False)
    variant: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    net_quantity: Mapped[str] = mapped_column(String(64), nullable=False)
    net_qty_value: Mapped[Decimal] = mapped_column(Numeric(10, 3), nullable=False)
    net_qty_unit: Mapped[str] = mapped_column(String(16), nullable=False)
    mrp_inr: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    ingredients_in_order: Mapped[list[str]] = mapped_column(JsonType, nullable=False)
    approved_claims: Mapped[list[str]] = mapped_column(JsonType, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    artworks: Mapped[list[Artwork]] = relationship(back_populates="product")


class Artwork(Base):
    __tablename__ = "artworks"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False, index=True)
    display_label: Mapped[str] = mapped_column(String(128), nullable=False)
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("artwork_versions.id", ondelete="SET NULL", use_alter=True, name="fk_artworks_current_version"),
        nullable=True,
    )
    ready_to_print_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("artwork_versions.id", ondelete="SET NULL", use_alter=True, name="fk_artworks_rtp_version"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    product: Mapped[Product] = relationship(back_populates="artworks")
    versions: Mapped[list[ArtworkVersion]] = relationship(
        back_populates="artwork",
        foreign_keys="ArtworkVersion.artwork_id",
        order_by="ArtworkVersion.version_number",
    )


class ArtworkVersion(Base):
    __tablename__ = "artwork_versions"
    __table_args__ = (
        UniqueConstraint("artwork_id", "version_number", name="uq_artwork_versions_number"),
        CheckConstraint("version_number >= 1", name="ck_artwork_versions_number_pos"),
        CheckConstraint(
            "current_stage IS NULL OR (current_stage BETWEEN 1 AND 5)",
            name="ck_artwork_versions_stage_range",
        ),
        CheckConstraint("lock_version >= 1", name="ck_artwork_versions_lock_pos"),
        # R4.5: At most one READY_TO_PRINT version per artwork_id.
        Index(
            "uq_artwork_versions_one_ready_to_print",
            "artwork_id",
            unique=True,
            postgresql_where=text("status = 'READY_TO_PRINT'"),
            sqlite_where=text("status = 'READY_TO_PRINT'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    artwork_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("artworks.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_bucket: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_path: Mapped[str] = mapped_column(Text, nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(64), nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    panels_detected: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    include_in_export: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    status: Mapped[VersionStatus] = mapped_column(
        Enum(VersionStatus, name="version_status", native_enum=False, length=32),
        nullable=False,
        default=VersionStatus.DRAFT,
    )
    current_stage: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    artwork: Mapped[Artwork] = relationship(back_populates="versions", foreign_keys=[artwork_id])
    validation_runs: Mapped[list[ValidationRun]] = relationship(back_populates="artwork_version")
    findings: Mapped[list[Finding]] = relationship(back_populates="artwork_version")
    approvals: Mapped[list[Approval]] = relationship(back_populates="artwork_version")


class ValidationRun(Base):
    __tablename__ = "validation_runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    artwork_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    extraction_method: Mapped[ExtractionMethod] = mapped_column(
        Enum(ExtractionMethod, name="extraction_method", native_enum=False, length=32),
        nullable=False,
    )
    overall_ocr_confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    raw_extraction: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    rule_engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[ValidationRunStatus] = mapped_column(
        Enum(ValidationRunStatus, name="validation_run_status", native_enum=False, length=32),
        nullable=False,
        default=ValidationRunStatus.RUNNING,
    )
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    artwork_version: Mapped[ArtworkVersion] = relationship(back_populates="validation_runs")
    findings: Mapped[list[Finding]] = relationship(back_populates="validation_run")


class Finding(Base):
    __tablename__ = "findings"
    __table_args__ = (
        UniqueConstraint("validation_run_id", "dedupe_key", name="uq_findings_run_dedupe"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    validation_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("validation_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    artwork_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    error_type: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_ids: Mapped[list[str]] = mapped_column(StringListType, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    extracted_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    expected_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    review_status: Mapped[ReviewStatus] = mapped_column(
        Enum(ReviewStatus, name="review_status", native_enum=False, length=32),
        nullable=False,
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    validation_run: Mapped[ValidationRun] = relationship(back_populates="findings")
    artwork_version: Mapped[ArtworkVersion] = relationship(back_populates="findings")


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint("stage BETWEEN 1 AND 5", name="ck_approvals_stage_range"),
        CheckConstraint(
            "decision <> 'REJECTED' OR (comment IS NOT NULL AND length(trim(comment)) > 0)",
            name="ck_approvals_reject_requires_comment",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    artwork_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    required_role: Mapped[str] = mapped_column(String(32), nullable=False)
    decided_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    decision: Mapped[ApprovalDecision] = mapped_column(
        Enum(ApprovalDecision, name="approval_decision", native_enum=False, length=16),
        nullable=False,
    )
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    artwork_version: Mapped[ArtworkVersion] = relationship(back_populates="approvals")


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    seq: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    this_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    audit_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("audit_events.id", ondelete="SET NULL"), nullable=True, index=True
    )
    recipient_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[NotificationStatus] = mapped_column(
        Enum(NotificationStatus, name="notification_status", native_enum=False, length=16),
        nullable=False,
        default=NotificationStatus.PENDING,
    )
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
