from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.contract import load_contract


class RuleConfig(BaseModel):
    """Bounded matching rule configuration validated against contracts/recon_schemas.json."""

    timing_window_days: int = Field(default=1)
    fee_variance_pct: float = Field(default=1.5)
    absolute_amount_tolerance: float = Field(default=0.5)
    midnight_cutoff_hour_utc: int = Field(default=23)
    midnight_grace_minutes: int = Field(default=120)
    max_batch_size: int = Field(default=100)
    allow_batch_aggregation: bool = Field(default=True)
    allow_reversal_pairing: bool = Field(default=True)
    enable_fee_deduction_match: bool = Field(default=True)
    channel_scope: list[str] = Field(default_factory=lambda: ["ALL"])

    @model_validator(mode="after")
    def validate_contract_bounds(self) -> RuleConfig:
        bounds = load_contract()["rule_bounds"]
        for field_name in (
            "timing_window_days",
            "fee_variance_pct",
            "absolute_amount_tolerance",
            "midnight_cutoff_hour_utc",
            "midnight_grace_minutes",
            "max_batch_size",
        ):
            spec = bounds[field_name]
            val = getattr(self, field_name)
            if val < spec["min"] or val > spec["max"]:
                raise ValueError(
                    f"{field_name}={val} violates contract bounds [{spec['min']}, {spec['max']}]"
                )
        allowed_channels = set(bounds["channels"])
        invalid = [c for c in self.channel_scope if c not in allowed_channels]
        if invalid:
            raise ValueError(f"Invalid channels {invalid}; allowed: {sorted(allowed_channels)}")
        if not self.channel_scope:
            self.channel_scope = ["ALL"]
        return self


class SchemaMappingProposal(BaseModel):
    column_mapping: dict[str, str] = Field(default_factory=dict)
    amount_unit: str = Field(default="major")
    rrn_extraction_regex: str | None = None
    rrn_source_column: str | None = None
    date_format_hint: str | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = ""

    @field_validator("amount_unit")
    @classmethod
    def check_amount_unit(cls, v: str) -> str:
        if v not in {"major", "minor"}:
            return "major"
        return v


class ConfirmSchemaRequest(BaseModel):
    column_mapping: dict[str, str]
    amount_unit: str = "major"
    rrn_extraction_regex: str | None = None
    rrn_source_column: str | None = None
    date_format_hint: str | None = None
    actor: str = "analyst"


class NLRuleParseRequest(BaseModel):
    natural_language: str = Field(..., min_length=5, max_length=2000)
    name: str | None = Field(default=None, max_length=128)
    created_by: str = Field(default="maker", max_length=64)


class RuleApprovalRequest(BaseModel):
    approved_by: str = Field(default="checker", max_length=64)


class RuleRejectRequest(BaseModel):
    rejected_by: str = Field(default="checker", max_length=64)
    reason: str = Field(default="Policy violation or needs revision", max_length=500)


class RunReconcileRequest(BaseModel):
    run_label: str | None = Field(default=None, max_length=128)
    rule_revision_id: str | None = None
    batch_ids: list[str] | None = None
    actor: str = "analyst"


class InvestigationReport(BaseModel):
    root_cause_hypothesis: str = Field(..., min_length=5)
    confidence: float = Field(..., ge=0.0, le=1.0)
    financial_impact: dict[str, Any] = Field(default_factory=dict)
    recommended_actions: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class UploadBatchOut(BaseModel):
    id: str
    feed_type: str
    original_filename: str
    file_format: str
    file_sha256: str
    file_size_bytes: int
    status: str
    is_duplicate: bool
    duplicate_of_batch_id: str | None
    row_count_raw: int
    row_count_valid: int
    row_count_quarantined: int
    headers_json: list[str]
    proposed_mapping_json: dict[str, Any] | None
    confirmed_mapping_json: dict[str, Any] | None
    schema_confidence: float | None
    schema_llm_source: str | None
    uploaded_by: str
    created_at: datetime

    model_config = {"from_attributes": True}


class RuleRevisionOut(BaseModel):
    id: str
    version: int
    name: str
    description_nl: str
    config_json: dict[str, Any]
    status: str
    created_by: str
    approved_by: str | None
    rejected_by: str | None
    rejection_reason: str | None
    llm_source: str
    validation_warnings_json: list[str]
    created_at: datetime
    approved_at: datetime | None

    model_config = {"from_attributes": True}


class ReconRunOut(BaseModel):
    id: str
    run_label: str
    rule_revision_id: str
    status: str
    total_groups: int
    matched_count: int
    partial_match_count: int
    unmatched_count: int
    match_rate_pct: float
    total_gross_amount: Decimal
    total_variance_amount: Decimal
    summary_json: dict[str, Any]
    started_at: datetime
    completed_at: datetime | None

    model_config = {"from_attributes": True}
