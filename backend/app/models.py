from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> str:
    return str(uuid.uuid4())


class UploadBatch(Base):
    __tablename__ = "upload_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    feed_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="UPLOADED", index=True)
    is_duplicate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duplicate_of_batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    row_count_raw: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    row_count_valid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    row_count_quarantined: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    headers_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    sample_rows_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    proposed_mapping_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    confirmed_mapping_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    schema_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    schema_llm_source: Mapped[str | None] = mapped_column(String(32), nullable=True)

    uploaded_by: Mapped[str] = mapped_column(String(64), nullable=False, default="analyst")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    raw_rows: Mapped[list[RawRow]] = relationship("RawRow", back_populates="batch", cascade="all, delete-orphan")
    quarantined_rows: Mapped[list[QuarantinedRow]] = relationship("QuarantinedRow", back_populates="batch", cascade="all, delete-orphan")
    canonical_transactions: Mapped[list[CanonicalTransaction]] = relationship(
        "CanonicalTransaction", back_populates="batch", cascade="all, delete-orphan"
    )


class RawRow(Base):
    __tablename__ = "raw_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("upload_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    batch: Mapped[UploadBatch] = relationship("UploadBatch", back_populates="raw_rows")


class QuarantinedRow(Base):
    __tablename__ = "quarantined_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("upload_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_line: Mapped[str] = mapped_column(Text, nullable=False)
    error_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    error_reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    batch: Mapped[UploadBatch] = relationship("UploadBatch", back_populates="quarantined_rows")


class CanonicalTransaction(Base):
    __tablename__ = "canonical_transactions"
    __table_args__ = (
        Index("ix_canon_feed_rrn", "feed_type", "rrn"),
        Index("ix_canon_batch_feed", "batch_id", "feed_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("upload_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    feed_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)

    external_txn_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    rrn: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    rrn_source: Mapped[str] = mapped_column(String(24), nullable=False, default="COLUMN")

    amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    net_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="INR")

    txn_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    value_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="DEBIT")

    merchant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    branch_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    account_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="CARD_POS")
    batch_ref: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    card_pan_masked: Mapped[str | None] = mapped_column(String(32), nullable=True)
    narrative_masked: Mapped[str | None] = mapped_column(Text, nullable=True)
    status_raw: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    batch: Mapped[UploadBatch] = relationship("UploadBatch", back_populates="canonical_transactions")


class RuleRevision(Base):
    __tablename__ = "rule_revisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description_nl: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING_APPROVAL", index=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="maker")
    approved_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rejected_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_source: Mapped[str] = mapped_column(String(32), nullable=False, default="deterministic_fallback")
    validation_warnings_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, index=True)


class ReconRun(Base):
    __tablename__ = "recon_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_label: Mapped[str] = mapped_column(String(128), nullable=False)
    rule_revision_id: Mapped[str] = mapped_column(String(36), ForeignKey("rule_revisions.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="RUNNING", index=True)

    total_groups: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    partial_match_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unmatched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    match_rate_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    total_gross_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    total_variance_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    rule_revision: Mapped[RuleRevision] = relationship("RuleRevision")
    results: Mapped[list[ReconResult]] = relationship("ReconResult", back_populates="run", cascade="all, delete-orphan")
    clusters: Mapped[list[ExceptionCluster]] = relationship("ExceptionCluster", back_populates="run", cascade="all, delete-orphan")


class ReconResult(Base):
    __tablename__ = "recon_results"
    __table_args__ = (
        Index("ix_res_run_status", "run_id", "match_status"),
        Index("ix_res_run_reason", "run_id", "unmatch_reason_code"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("recon_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    match_group_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    rrn: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    batch_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)

    match_status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    match_pass: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    unmatch_reason_code: Mapped[str] = mapped_column(String(64), nullable=False, default="NONE", index=True)
    reason_codes_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)

    present_feeds_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    missing_feeds_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)

    gateway_txn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    core_txn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    gl_txn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    settlement_txn_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    gateway_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    core_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    gl_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    settlement_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)

    expected_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    settled_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    variance_amount: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    variance_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    timing_diff_hours: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    variance_bucket: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    time_window: Mapped[str] = mapped_column(String(32), nullable=False, default="UNKNOWN")
    evidence_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    run: Mapped[ReconRun] = relationship("ReconRun", back_populates="results")


class ExceptionCluster(Base):
    __tablename__ = "exception_clusters"
    __table_args__ = (
        UniqueConstraint("run_id", "cluster_key", name="uq_cluster_run_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("recon_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    cluster_key: Mapped[str] = mapped_column(String(256), nullable=False)

    unmatch_reason_code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    feed_gap: Mapped[str] = mapped_column(String(128), nullable=False)
    variance_bucket: Mapped[str] = mapped_column(String(32), nullable=False)
    time_window: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="MIXED")

    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_financial_impact: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False, default=Decimal("0"))
    sample_rrns_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    sample_result_ids_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    root_cause_hypothesis: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    financial_impact_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    recommended_actions_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    evidence_refs_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    llm_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    investigated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    run: Mapped[ReconRun] = relationship("ReconRun", back_populates="clusters")
