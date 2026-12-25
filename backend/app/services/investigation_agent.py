from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import (
    AMOUNT_QUANT,
    DEFAULT_CURRENCY,
    DETERMINISTIC_FALLBACK_TAG,
    MATCH_STATUS_MATCH,
    MAX_SAMPLE_IDS_PER_CLUSTER,
    MONEY_CENT_QUANT,
)
from app.guardrails import ANTI_INJECTION_SYSTEM_SUFFIX, sanitize_payload_strings
from app.llm_client import GroqJSONClient
from app.models import ExceptionCluster, ReconResult, ReconRun
from app.schemas import InvestigationReport
from app.services.audit import log_audit


def _mask_rrn(rrn: str | None) -> str:
    if not rrn:
        return "MISSING_RRN"
    if len(rrn) >= 8:
        return f"{rrn[:4]}XXXX{rrn[-4:]}"
    return rrn


def _fallback_rca(
    *,
    reason_code: str,
    feed_gap: str,
    variance_bucket: str,
    time_window: str,
    record_count: int,
    total_impact: float,
    dominant_channel: str,
    batch_refs: list[str],
    sample_refs: list[str],
) -> InvestigationReport:
    templates: dict[str, tuple[str, float, list[dict[str, Any]]]] = {
        "DROPPED_BATCH": (
            f"{record_count} transactions in batch(es) {batch_refs[:3] or ['unknown']} appear in upstream feeds "
            f"({feed_gap}) without a corresponding GL/ERP journal posting, indicating a dropped or stuck ERP batch job.",
            0.91,
            [
                {"priority": "HIGH", "owner": "ERP / GL Operations", "action": "Re-trigger GL batch interface export and verify journal posting status."},
                {"priority": "MEDIUM", "owner": "Finance Ops", "action": "Place affected settlement batch on hold until ERP posting balances."},
            ],
        ),
        "FEE_VARIANCE_EXCEEDED": (
            f"{record_count} {dominant_channel} transactions exhibit fee variance in bucket {variance_bucket}, "
            "exceeding the active policy threshold. Likely caused by an acquiring/interchange MDR tariff change or cross-border surcharge.",
            0.86,
            [
                {"priority": "HIGH", "owner": "Payments Commercials", "action": "Verify latest acquiring bank MDR schedule for the affected BIN/channel."},
                {"priority": "MEDIUM", "owner": "Recon Lead", "action": "Draft a bounded NL rule revision if the new fee tier is contractually approved."},
            ],
        ),
        "TIMING_CUTOFF_EXCEEDED": (
            f"{record_count} transactions crossed {time_window} beyond the configured T+N midnight cutoff window, "
            "suggesting delayed correspondent bank clearing or timezone shift in feed export.",
            0.84,
            [
                {"priority": "MEDIUM", "owner": "Treasury Ops", "action": "Confirm next-day clearing statement (T+1/T+2) settlement status."},
                {"priority": "LOW", "owner": "Platform Engineering", "action": "Audit source feed export cutoffs and UTC timestamp normalization."},
            ],
        ),
        "REVERSAL_OR_CHARGEBACK": (
            f"{record_count} records contain reversal or chargeback legs requiring explicit contra-entry netting across all four ledgers.",
            0.88,
            [
                {"priority": "HIGH", "owner": "Disputes & Chargebacks", "action": "Verify customer refund and merchant clawback entries match settlement debit."},
                {"priority": "MEDIUM", "owner": "GL Accounting", "action": "Post reversal clearing suspense adjustment if T+1 settlement is still pending."},
            ],
        ),
        "DUPLICATE_ENTRY": (
            f"{record_count} RRN groups contain duplicate non-reversal records within the same feed, likely from an overlapping retry or double upload.",
            0.90,
            [
                {"priority": "HIGH", "owner": "Feed Operations", "action": "Inspect source batch extraction window and suppress duplicate replay rows."},
                {"priority": "MEDIUM", "owner": "Internal Audit", "action": "Confirm no duplicate customer debit or merchant payout occurred."},
            ],
        ),
        "MISSING_IN_SETTLEMENT": (
            f"{record_count} transactions are missing in the clearing/settlement statement ({feed_gap}), consistent with in-transit settlement or rejected clearing file lines.",
            0.79,
            [
                {"priority": "HIGH", "owner": "Treasury Ops", "action": "Query correspondent bank for pending MT940/ISO 20022 settlement items."},
                {"priority": "MEDIUM", "owner": "Finance Ops", "action": "Re-run reconciliation after importing the next clearing statement cycle."},
            ],
        ),
        "INVALID_OR_MISSING_RRN": (
            f"{record_count} records lack a valid 12-digit RRN/URN after column and narrative regex extraction, preventing deterministic 4-way linkage.",
            0.82,
            [
                {"priority": "MEDIUM", "owner": "Data Engineering", "action": "Review narrative format and update the feed schema RRN regex pattern."},
                {"priority": "LOW", "owner": "Ops Analyst", "action": "Inspect quarantined/unlinked sample rows for secondary reference keys."},
            ],
        ),
    }

    hyp, conf, actions = templates.get(
        reason_code,
        (
            f"{record_count} {dominant_channel} records flagged as {reason_code} ({feed_gap}, variance={variance_bucket}, window={time_window}). Requires targeted ledger verification.",
            0.72,
            [
                {"priority": "MEDIUM", "owner": "Finance Operations", "action": f"Reconcile sample records for {reason_code} across {feed_gap}."},
                {"priority": "LOW", "owner": "IT Support", "action": "Validate feed extraction completeness for the affected time window."},
            ],
        ),
    )

    return InvestigationReport(
        root_cause_hypothesis=hyp,
        confidence=conf,
        financial_impact={
            "currency": DEFAULT_CURRENCY,
            "total_exposure": round(total_impact, 2),
            "affected_records": record_count,
            "severity": "CRITICAL" if total_impact >= 100000 or record_count >= 100 else ("HIGH" if total_impact >= 10000 else "MEDIUM"),
        },
        recommended_actions=actions,
        evidence_refs=sample_refs[:MAX_SAMPLE_IDS_PER_CLUSTER],
    )


def investigate_run_clusters(
    db: Session,
    *,
    run_id: str,
    actor: str = "analyst",
    llm_client: GroqJSONClient | None = None,
) -> list[ExceptionCluster]:
    """Deterministically cluster unmatched/partial records and call Groq ONCE per cluster."""
    run = db.get(ReconRun, run_id)
    if not run:
        raise LookupError(f"ReconRun '{run_id}' not found")

    # Clear previous clusters for idempotent re-investigation
    db.query(ExceptionCluster).filter(ExceptionCluster.run_id == run_id).delete()
    db.flush()

    exceptions = db.execute(
        select(ReconResult).where(
            ReconResult.run_id == run_id,
            ReconResult.match_status != MATCH_STATUS_MATCH,
        )
    ).scalars().all()

    if not exceptions:
        log_audit(
            db,
            actor=actor,
            action="INVESTIGATION_NO_EXCEPTIONS",
            entity_type="recon_run",
            entity_id=run_id,
            details={"clusters_created": 0},
        )
        db.commit()
        return []

    grouped: dict[tuple[str, str, str, str], list[ReconResult]] = defaultdict(list)
    for res in exceptions:
        missing = sorted(res.missing_feeds_json or [])
        feed_gap = f"MISSING:{'+'.join(missing)}" if missing else "ALL_FEEDS_PRESENT"
        key = (res.unmatch_reason_code, feed_gap, res.variance_bucket, res.time_window)
        grouped[key].append(res)

    client = llm_client or GroqJSONClient()
    created_clusters: list[ExceptionCluster] = []
    llm_calls_made = 0

    system_prompt = (
        "You are a Senior Banking Reconciliation Root-Cause Analyst. "
        "You receive aggregate metrics and anonymized sample IDs for ONE exception cluster. "
        "Return ONLY a JSON object with these exact keys: "
        "root_cause_hypothesis (concise grounded explanation referencing the metrics), "
        "confidence (float 0..1), "
        "financial_impact (object with keys: currency, total_exposure, affected_records, severity), "
        "recommended_actions (list of objects with keys: priority, owner, action), "
        "evidence_refs (list of anonymized sample reference strings from the input)."
        + ANTI_INJECTION_SYSTEM_SUFFIX
    )

    for (reason_code, feed_gap, variance_bucket, time_window), items in sorted(
        grouped.items(),
        key=lambda kv: -len(kv[1]),
    ):
        record_count = len(items)
        total_variance = sum(Decimal(x.variance_amount) for x in items)
        total_gross_exposure = sum(Decimal(x.expected_amount) for x in items)
        # For amount/fee variance exceptions, exposure is the variance delta;
        # for missing-leg / dropped-batch / duplicate / reversal / cutoff exceptions, exposure is the gross at-risk amount.
        if reason_code in ("FEE_VARIANCE_EXCEEDED", "AMOUNT_MISMATCH") and total_variance > 0:
            total_impact = total_variance
        else:
            total_impact = total_gross_exposure if total_gross_exposure > 0 else total_variance
        avg_var_pct = round(sum(x.variance_pct for x in items) / record_count, 4)
        max_timing = round(max(x.timing_diff_hours for x in items), 2)
        channels = Counter(x.channel for x in items)
        dominant_channel = channels.most_common(1)[0][0]
        batch_refs = sorted({x.batch_ref for x in items if x.batch_ref})[:10]
        sample_ids = [x.id for x in items[:MAX_SAMPLE_IDS_PER_CLUSTER]]
        sample_rrns_masked = [_mask_rrn(x.rrn) for x in items[:MAX_SAMPLE_IDS_PER_CLUSTER]]

        metrics = {
            "record_count": record_count,
            "total_financial_impact": float(total_impact.quantize(MONEY_CENT_QUANT)),
            "total_variance_amount": float(total_variance.quantize(MONEY_CENT_QUANT)),
            "total_gross_at_risk": float(total_gross_exposure.quantize(MONEY_CENT_QUANT)),
            "avg_variance_pct": avg_var_pct,
            "max_timing_diff_hours": max_timing,
            "channel_breakdown": dict(channels),
            "affected_batch_refs": batch_refs,
            "sample_count_provided": len(sample_ids),
        }

        cluster_key = f"{reason_code}|{feed_gap}|{variance_bucket}|{time_window}"
        user_payload = sanitize_payload_strings(
            {
                "cluster_key": cluster_key,
                "unmatch_reason_code": reason_code,
                "feed_gap": feed_gap,
                "variance_bucket": variance_bucket,
                "time_window": time_window,
                "metrics": metrics,
                "anonymized_sample_refs": sample_rrns_masked,
            },
            max_str_len=120,
        )

        # EXACTLY 1 LLM call per cluster
        llm_calls_made += 1
        parsed, source_tag = client.call_json(system_prompt, user_payload, temperature=0.1)

        fallback_report = _fallback_rca(
            reason_code=reason_code,
            feed_gap=feed_gap,
            variance_bucket=variance_bucket,
            time_window=time_window,
            record_count=record_count,
            total_impact=float(total_impact),
            dominant_channel=dominant_channel,
            batch_refs=batch_refs,
            sample_refs=sample_rrns_masked,
        )

        report = fallback_report
        if parsed:
            try:
                report = InvestigationReport(
                    root_cause_hypothesis=str(parsed["root_cause_hypothesis"]),
                    confidence=float(parsed["confidence"]),
                    financial_impact=parsed.get("financial_impact") or fallback_report.financial_impact,
                    recommended_actions=parsed.get("recommended_actions") or fallback_report.recommended_actions,
                    evidence_refs=parsed.get("evidence_refs") or sample_rrns_masked,
                )
            except Exception:
                report = fallback_report
                source_tag = DETERMINISTIC_FALLBACK_TAG

        cluster = ExceptionCluster(
            run_id=run_id,
            cluster_key=cluster_key,
            unmatch_reason_code=reason_code,
            feed_gap=feed_gap,
            variance_bucket=variance_bucket,
            time_window=time_window,
            channel=dominant_channel,
            record_count=record_count,
            total_financial_impact=total_impact.quantize(AMOUNT_QUANT),
            sample_rrns_json=sample_rrns_masked,
            sample_result_ids_json=sample_ids,
            metrics_json=metrics,
            root_cause_hypothesis=report.root_cause_hypothesis,
            confidence=report.confidence,
            financial_impact_json=report.financial_impact,
            recommended_actions_json=report.recommended_actions,
            evidence_refs_json=report.evidence_refs,
            llm_source=source_tag,
            investigated_at=datetime.now(timezone.utc),
        )
        db.add(cluster)
        created_clusters.append(cluster)

    log_audit(
        db,
        actor=actor,
        action="CLUSTERS_INVESTIGATED",
        entity_type="recon_run",
        entity_id=run_id,
        details={
            "total_exceptions": len(exceptions),
            "clusters_created": len(created_clusters),
            "llm_calls_attempted": llm_calls_made,
        },
    )
    db.commit()
    for c in created_clusters:
        db.refresh(c)
    return created_clusters
