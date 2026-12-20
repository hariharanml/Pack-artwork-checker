"""Initial schema for Pack Artwork Checker.

Creates all core tables, R4.5 partial unique index (one READY_TO_PRINT version
per artwork_id), R4.2 reject-requires-comment check constraint, and PostgreSQL
append-only trigger blocking UPDATE/DELETE on audit_events.

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-12-20
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


JsonType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
StringListType = sa.JSON().with_variant(postgresql.ARRAY(sa.Text()), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("full_name", sa.String(length=128), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "sessions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("csrf_token", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("token_hash", name="uq_sessions_token_hash"),
    )
    op.create_index("ix_sessions_token_hash", "sessions", ["token_hash"], unique=True)
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])

    op.create_table(
        "products",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("product_code", sa.String(length=32), nullable=False),
        sa.Column("product_name", sa.String(length=255), nullable=False),
        sa.Column("variant", sa.String(length=255), nullable=False),
        sa.Column("net_quantity", sa.String(length=64), nullable=False),
        sa.Column("net_qty_value", sa.Numeric(precision=10, scale=3), nullable=False),
        sa.Column("net_qty_unit", sa.String(length=16), nullable=False),
        sa.Column("mrp_inr", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("ingredients_in_order", JsonType, nullable=False),
        sa.Column("approved_claims", JsonType, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("product_code", name="uq_products_product_code"),
    )
    op.create_index("ix_products_product_code", "products", ["product_code"], unique=True)

    op.create_table(
        "artworks",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("product_id", sa.Uuid(as_uuid=True), sa.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("display_label", sa.String(length=128), nullable=False),
        sa.Column("current_version_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("ready_to_print_version_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("created_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_artworks_product_id", "artworks", ["product_id"])

    op.create_table(
        "artwork_versions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("artwork_id", sa.Uuid(as_uuid=True), sa.ForeignKey("artworks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("storage_bucket", sa.String(length=64), nullable=False),
        sa.Column("storage_path", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("mime_type", sa.String(length=64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("panels_detected", JsonType, nullable=False),
        sa.Column("uploaded_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("include_in_export", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_stage", sa.SmallInteger(), nullable=True),
        sa.Column("lock_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("artwork_id", "version_number", name="uq_artwork_versions_number"),
        sa.CheckConstraint("version_number >= 1", name="ck_artwork_versions_number_pos"),
        sa.CheckConstraint("current_stage IS NULL OR (current_stage BETWEEN 1 AND 5)", name="ck_artwork_versions_stage_range"),
        sa.CheckConstraint("lock_version >= 1", name="ck_artwork_versions_lock_pos"),
    )
    op.create_index("ix_artwork_versions_artwork_id", "artwork_versions", ["artwork_id"])
    # R4.5: At most one READY_TO_PRINT version per artwork_id.
    op.create_index(
        "uq_artwork_versions_one_ready_to_print",
        "artwork_versions",
        ["artwork_id"],
        unique=True,
        postgresql_where=sa.text("status = 'READY_TO_PRINT'"),
        sqlite_where=sa.text("status = 'READY_TO_PRINT'"),
    )

    if is_pg:
        op.create_foreign_key(
            "fk_artworks_current_version",
            "artworks",
            "artwork_versions",
            ["current_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_foreign_key(
            "fk_artworks_rtp_version",
            "artworks",
            "artwork_versions",
            ["ready_to_print_version_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_table(
        "validation_runs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("artwork_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("triggered_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("extraction_method", sa.String(length=32), nullable=False),
        sa.Column("overall_ocr_confidence", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("raw_extraction", JsonType, nullable=False),
        sa.Column("rule_engine_version", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_summary", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_validation_runs_artwork_version_id", "validation_runs", ["artwork_version_id"])

    op.create_table(
        "findings",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("validation_run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("validation_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artwork_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("error_type", sa.String(length=64), nullable=False),
        sa.Column("rule_ids", StringListType, nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("extracted_value", sa.Text(), nullable=True),
        sa.Column("expected_value", sa.Text(), nullable=True),
        sa.Column("evidence", JsonType, nullable=False),
        sa.Column("confidence", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("validation_run_id", "dedupe_key", name="uq_findings_run_dedupe"),
    )
    op.create_index("ix_findings_validation_run_id", "findings", ["validation_run_id"])
    op.create_index("ix_findings_artwork_version_id", "findings", ["artwork_version_id"])

    op.create_table(
        "approvals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("artwork_version_id", sa.Uuid(as_uuid=True), sa.ForeignKey("artwork_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.SmallInteger(), nullable=False),
        sa.Column("required_role", sa.String(length=32), nullable=False),
        sa.Column("decided_by", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("stage BETWEEN 1 AND 5", name="ck_approvals_stage_range"),
        sa.CheckConstraint(
            "decision <> 'REJECTED' OR (comment IS NOT NULL AND length(trim(comment)) > 0)",
            name="ck_approvals_reject_requires_comment",
        ),
    )
    op.create_index("ix_approvals_artwork_version_id", "approvals", ["artwork_version_id"])

    id_col = (
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False)
        if is_pg
        else sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False)
    )
    op.create_table(
        "audit_events",
        id_col,
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("entity_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("payload", JsonType, nullable=False),
        sa.Column("prev_hash", sa.String(length=64), nullable=False),
        sa.Column("this_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("seq", name="uq_audit_events_seq"),
    )
    op.create_index("ix_audit_events_seq", "audit_events", ["seq"], unique=True)
    op.create_index("ix_audit_events_event_type", "audit_events", ["event_type"])
    op.create_index("ix_audit_events_entity_id", "audit_events", ["entity_id"])

    op.create_table(
        "notification_outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("audit_event_id", sa.BigInteger() if is_pg else sa.Integer(), sa.ForeignKey("audit_events.id", ondelete="SET NULL"), nullable=True),
        sa.Column("recipient_email", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("template_key", sa.String(length=64), nullable=False),
        sa.Column("payload", JsonType, nullable=False),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_notification_outbox_audit_event_id", "notification_outbox", ["audit_event_id"])

    if is_pg:
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_audit_events_mutation()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION 'audit_events is append-only: % is forbidden', TG_OP;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_events_no_update_delete
            BEFORE UPDATE OR DELETE ON audit_events
            FOR EACH ROW EXECUTE FUNCTION prevent_audit_events_mutation();
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    if is_pg:
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_no_update_delete ON audit_events;")
        op.execute("DROP FUNCTION IF EXISTS prevent_audit_events_mutation();")

    op.drop_table("notification_outbox")
    op.drop_table("audit_events")
    op.drop_table("approvals")
    op.drop_table("findings")
    op.drop_table("validation_runs")

    if is_pg:
        op.drop_constraint("fk_artworks_rtp_version", "artworks", type_="foreignkey")
        op.drop_constraint("fk_artworks_current_version", "artworks", type_="foreignkey")

    op.drop_table("artwork_versions")
    op.drop_table("artworks")
    op.drop_table("products")
    op.drop_table("sessions")
    op.drop_table("users")
