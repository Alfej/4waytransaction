from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import BATCH_STATUS_DUPLICATE_BLOCKED
from app.contract import load_contract
from app.db import get_db
from app.guardrails import PromptInjectionError
from app.models import (
    AuditLog,
    ExceptionCluster,
    QuarantinedRow,
    ReconResult,
    ReconRun,
    RuleRevision,
    UploadBatch,
)
from app.schemas import (
    ConfirmSchemaRequest,
    NLRuleParseRequest,
    ReconRunOut,
    RuleApprovalRequest,
    RuleRejectRequest,
    RuleRevisionOut,
    RunReconcileRequest,
    UploadBatchOut,
)
from app.services.ingestion import ingest_manual_upload, normalize_batch_transactions
from app.services.investigation_agent import investigate_run_clusters
from app.services.matcher_4way import run_4way_reconciliation
from app.services.rule_engine import (
    approve_rule_revision,
    ensure_default_active_rule,
    parse_nl_rule_to_pending,
    reject_rule_revision,
)
from app.services.schema_agent import infer_batch_schema

router = APIRouter(prefix="/api")


def _serialize_cluster(c: ExceptionCluster) -> dict[str, Any]:
    return {
        "id": c.id,
        "run_id": c.run_id,
        "cluster_key": c.cluster_key,
        "unmatch_reason_code": c.unmatch_reason_code,
        "feed_gap": c.feed_gap,
        "variance_bucket": c.variance_bucket,
        "time_window": c.time_window,
        "channel": c.channel,
        "record_count": c.record_count,
        "total_financial_impact": float(c.total_financial_impact),
        "sample_rrns": c.sample_rrns_json,
        "sample_result_ids": c.sample_result_ids_json,
        "metrics": c.metrics_json,
        "root_cause_hypothesis": c.root_cause_hypothesis,
        "confidence": c.confidence,
        "financial_impact": c.financial_impact_json,
        "recommended_actions": c.recommended_actions_json,
        "evidence_refs": c.evidence_refs_json,
        "llm_source": c.llm_source,
        "investigated_at": c.investigated_at.isoformat() if c.investigated_at else None,
    }


@router.get("/contract")
def get_contract() -> dict[str, Any]:
    return load_contract()


@router.post("/uploads/{feed_type}", response_model=UploadBatchOut)
async def upload_feed_file(
    feed_type: str,
    file: UploadFile = File(...),
    uploaded_by: str = Form(default="analyst"),
    allow_duplicate: bool = Form(default=False),
    db: Session = Depends(get_db),
):
    raw_bytes = await file.read()
    max_bytes = get_settings().max_upload_mb * 1024 * 1024
    if len(raw_bytes) > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {get_settings().max_upload_mb} MB limit")

    try:
        batch = ingest_manual_upload(
            db,
            feed_type=feed_type,
            filename=file.filename or f"{feed_type}.csv",
            raw_bytes=raw_bytes,
            uploaded_by=uploaded_by,
            allow_duplicate=allow_duplicate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return batch


@router.get("/uploads", response_model=list[UploadBatchOut])
def list_uploads(
    feed_type: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    stmt = select(UploadBatch).order_by(desc(UploadBatch.created_at))
    if feed_type:
        stmt = stmt.where(UploadBatch.feed_type == feed_type)
    return db.execute(stmt).scalars().all()


@router.get("/uploads/{batch_id}")
def get_upload_detail(batch_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    batch = db.get(UploadBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Upload batch not found")
    q_rows = db.execute(
        select(QuarantinedRow).where(QuarantinedRow.batch_id == batch_id).order_by(QuarantinedRow.row_index.asc()).limit(50)
    ).scalars().all()
    data = UploadBatchOut.model_validate(batch).model_dump()
    data["sample_rows"] = batch.sample_rows_json
    data["quarantined_preview"] = [
        {
            "row_index": q.row_index,
            "error_code": q.error_code,
            "error_reason": q.error_reason,
            "raw_line": q.raw_line,
        }
        for q in q_rows
    ]
    return data


@router.get("/uploads/{batch_id}/quarantine")
def list_quarantined_rows(
    batch_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    batch = db.get(UploadBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Upload batch not found")
    rows = db.execute(
        select(QuarantinedRow)
        .where(QuarantinedRow.batch_id == batch_id)
        .order_by(QuarantinedRow.row_index.asc())
        .offset(offset)
        .limit(limit)
    ).scalars().all()
    return {
        "batch_id": batch_id,
        "total": batch.row_count_quarantined,
        "items": [
            {
                "id": r.id,
                "row_index": r.row_index,
                "error_code": r.error_code,
                "error_reason": r.error_reason,
                "raw_line": r.raw_line,
            }
            for r in rows
        ],
    }


@router.post("/uploads/{batch_id}/infer-schema", response_model=UploadBatchOut)
def infer_schema(
    batch_id: str,
    actor: str = Query(default="analyst"),
    db: Session = Depends(get_db),
):
    batch = db.get(UploadBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Upload batch not found")
    if batch.status == BATCH_STATUS_DUPLICATE_BLOCKED:
        raise HTTPException(status_code=409, detail=f"Cannot infer schema on a {BATCH_STATUS_DUPLICATE_BLOCKED} batch")
    return infer_batch_schema(db, batch=batch, actor=actor)


@router.post("/uploads/{batch_id}/confirm-schema", response_model=UploadBatchOut)
def confirm_schema(
    batch_id: str,
    payload: ConfirmSchemaRequest,
    db: Session = Depends(get_db),
):
    batch = db.get(UploadBatch, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Upload batch not found")
    if batch.status == BATCH_STATUS_DUPLICATE_BLOCKED:
        raise HTTPException(status_code=409, detail=f"Cannot normalize a {BATCH_STATUS_DUPLICATE_BLOCKED} batch")
    try:
        return normalize_batch_transactions(
            db,
            batch=batch,
            column_mapping=payload.column_mapping,
            amount_unit=payload.amount_unit,
            rrn_extraction_regex=payload.rrn_extraction_regex,
            rrn_source_column=payload.rrn_source_column,
            date_format_hint=payload.date_format_hint,
            actor=payload.actor,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/rules", response_model=list[RuleRevisionOut])
def list_rules(db: Session = Depends(get_db)):
    ensure_default_active_rule(db)
    return db.execute(select(RuleRevision).order_by(desc(RuleRevision.version))).scalars().all()


@router.get("/rules/active", response_model=RuleRevisionOut)
def get_active_rule(db: Session = Depends(get_db)):
    return ensure_default_active_rule(db)


@router.post("/rules/nl-parse", response_model=RuleRevisionOut)
def parse_nl_rule(payload: NLRuleParseRequest, db: Session = Depends(get_db)):
    try:
        return parse_nl_rule_to_pending(
            db,
            natural_language=payload.natural_language,
            name=payload.name,
            created_by=payload.created_by,
        )
    except PromptInjectionError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc


@router.post("/rules/{rule_id}/approve", response_model=RuleRevisionOut)
def approve_rule(rule_id: str, payload: RuleApprovalRequest, db: Session = Depends(get_db)):
    try:
        return approve_rule_revision(db, rule_id=rule_id, approved_by=payload.approved_by)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/rules/{rule_id}/reject", response_model=RuleRevisionOut)
def reject_rule(rule_id: str, payload: RuleRejectRequest, db: Session = Depends(get_db)):
    try:
        return reject_rule_revision(
            db,
            rule_id=rule_id,
            rejected_by=payload.rejected_by,
            reason=payload.reason,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/reconcile/run", response_model=ReconRunOut)
def execute_reconciliation(payload: RunReconcileRequest, db: Session = Depends(get_db)):
    try:
        return run_4way_reconciliation(
            db,
            run_label=payload.run_label,
            rule_revision_id=payload.rule_revision_id,
            batch_ids=payload.batch_ids,
            actor=payload.actor,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/runs", response_model=list[ReconRunOut])
def list_runs(db: Session = Depends(get_db)):
    return db.execute(select(ReconRun).order_by(desc(ReconRun.started_at))).scalars().all()


@router.get("/runs/{run_id}", response_model=ReconRunOut)
def get_run(run_id: str, db: Session = Depends(get_db)):
    run = db.get(ReconRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Reconciliation run not found")
    return run


@router.get("/runs/{run_id}/results")
def list_run_results(
    run_id: str,
    match_status: str | None = Query(default=None),
    reason_code: str | None = Query(default=None),
    rrn: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    run = db.get(ReconRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Reconciliation run not found")

    stmt = select(ReconResult).where(ReconResult.run_id == run_id)
    if match_status:
        stmt = stmt.where(ReconResult.match_status == match_status)
    if reason_code:
        stmt = stmt.where(ReconResult.unmatch_reason_code == reason_code)
    if rrn:
        stmt = stmt.where(ReconResult.rrn.contains(rrn.strip().upper()))

    items = db.execute(stmt.order_by(ReconResult.match_status.desc(), ReconResult.variance_amount.desc()).offset(offset).limit(limit)).scalars().all()
    return {
        "run_id": run_id,
        "count": len(items),
        "items": [
            {
                "id": r.id,
                "match_group_key": r.match_group_key,
                "rrn": r.rrn,
                "channel": r.channel,
                "batch_ref": r.batch_ref,
                "match_status": r.match_status,
                "match_pass": r.match_pass,
                "unmatch_reason_code": r.unmatch_reason_code,
                "reason_codes": r.reason_codes_json,
                "present_feeds": r.present_feeds_json,
                "missing_feeds": r.missing_feeds_json,
                "gateway_amount": float(r.gateway_amount) if r.gateway_amount is not None else None,
                "core_amount": float(r.core_amount) if r.core_amount is not None else None,
                "gl_amount": float(r.gl_amount) if r.gl_amount is not None else None,
                "settlement_amount": float(r.settlement_amount) if r.settlement_amount is not None else None,
                "expected_amount": float(r.expected_amount),
                "variance_amount": float(r.variance_amount),
                "variance_pct": r.variance_pct,
                "timing_diff_hours": r.timing_diff_hours,
                "variance_bucket": r.variance_bucket,
                "time_window": r.time_window,
                "evidence": r.evidence_json,
            }
            for r in items
        ],
    }


@router.post("/runs/{run_id}/investigate")
def investigate_run(
    run_id: str,
    actor: str = Query(default="analyst"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        clusters = investigate_run_clusters(db, run_id=run_id, actor=actor)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "run_id": run_id,
        "cluster_count": len(clusters),
        "clusters": [_serialize_cluster(c) for c in clusters],
    }


@router.get("/runs/{run_id}/clusters")
def get_run_clusters(run_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    run = db.get(ReconRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Reconciliation run not found")
    clusters = db.execute(
        select(ExceptionCluster)
        .where(ExceptionCluster.run_id == run_id)
        .order_by(desc(ExceptionCluster.record_count))
    ).scalars().all()
    return {
        "run_id": run_id,
        "cluster_count": len(clusters),
        "clusters": [_serialize_cluster(c) for c in clusters],
    }


@router.get("/audit-logs")
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    logs = db.execute(select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)).scalars().all()
    return [
        {
            "id": l.id,
            "actor": l.actor,
            "action": l.action,
            "entity_type": l.entity_type,
            "entity_id": l.entity_id,
            "details": l.details_json,
            "created_at": l.created_at.isoformat(),
        }
        for l in logs
    ]
