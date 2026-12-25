from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import (
    AMOUNT_QUANT,
    BATCH_STATUS_NORMALIZED,
    EXACT_AMOUNT_DIFF_TOLERANCE,
    FEED_TYPES as FEEDS,
    MATCH_STATUS_MATCH,
    MATCH_STATUS_PARTIAL,
    MATCH_STATUS_UNMATCH,
    MISSING_REASON_BY_FEED as MISSING_CODE_BY_FEED,
    PASS_1_EXACT,
    PASS_2_TOLERANCE,
    PASS_3_BATCH_OR_REVERSAL,
    PASS_4_UNMATCHED,
)
from app.models import CanonicalTransaction, ReconResult, ReconRun, RuleRevision, UploadBatch
from app.schemas import RuleConfig
from app.services.audit import log_audit
from app.services.rule_engine import ensure_default_active_rule


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _variance_bucket(variance_pct: float, missing_feeds: list[str]) -> str:
    if missing_feeds and variance_pct >= 99.0:
        return "FULL_MISSING"
    ap = abs(variance_pct)
    if ap <= 0.0001:
        return "NONE"
    if ap <= 0.5:
        return "WITHIN_0_5_PCT"
    if ap <= 1.5:
        return "0_5_TO_1_5_PCT"
    if ap <= 5.0:
        return "1_5_TO_5_PCT"
    return "OVER_5_PCT"


def _time_window_label(timestamps: list[datetime], cutoff_hour_utc: int) -> str:
    if not timestamps:
        return "UNKNOWN"
    utc_ts = [_to_utc(t) for t in timestamps]
    mn, mx = min(utc_ts), max(utc_ts)
    diff_hours = (mx - mn).total_seconds() / 3600.0
    near_cutoff = any(t.hour >= cutoff_hour_utc or t.hour <= 1 for t in utc_ts)
    if near_cutoff and mn.date() != mx.date():
        return "MIDNIGHT_CROSSING"
    if diff_hours <= 6:
        return "SAME_WINDOW_6H"
    if diff_hours <= 24:
        return "T_PLUS_1"
    if diff_hours <= 48:
        return "T_PLUS_2"
    return "MULTI_DAY_OVER_48H"


def _select_transactions_for_run(db: Session, batch_ids: list[str] | None) -> list[CanonicalTransaction]:
    if batch_ids:
        return db.execute(
            select(CanonicalTransaction).where(CanonicalTransaction.batch_id.in_(batch_ids))
        ).scalars().all()

    # Default: pick latest NORMALIZED batch for each feed_type (or all normalized batches if multiple files uploaded per feed)
    norm_batches = db.execute(
        select(UploadBatch).where(UploadBatch.status == BATCH_STATUS_NORMALIZED).order_by(UploadBatch.created_at.desc())
    ).scalars().all()
    selected_ids: list[str] = []
    seen_feeds: set[str] = set()
    for b in norm_batches:
        if b.feed_type not in seen_feeds:
            selected_ids.append(b.id)
            seen_feeds.add(b.feed_type)
    if not selected_ids:
        return []
    return db.execute(
        select(CanonicalTransaction).where(CanonicalTransaction.batch_id.in_(selected_ids))
    ).scalars().all()


def run_4way_reconciliation(
    db: Session,
    *,
    run_label: str | None = None,
    rule_revision_id: str | None = None,
    batch_ids: list[str] | None = None,
    actor: str = "analyst",
) -> ReconRun:
    """Deterministic 4-pass 4-way reconciliation across gateway, core_banking, gl_erp, and settlement."""
    if rule_revision_id:
        rule_rev = db.get(RuleRevision, rule_revision_id)
        if not rule_rev:
            raise LookupError(f"RuleRevision '{rule_revision_id}' not found")
    else:
        rule_rev = ensure_default_active_rule(db)

    cfg = RuleConfig(**rule_rev.config_json)
    txns = _select_transactions_for_run(db, batch_ids)

    run = ReconRun(
        run_label=run_label or f"4-Way Run (Rule v{rule_rev.version})",
        rule_revision_id=rule_rev.id,
        status="RUNNING",
        started_at=datetime.now(timezone.utc),
    )
    db.add(run)
    db.flush()

    if not txns:
        run.status = "COMPLETED"
        run.completed_at = datetime.now(timezone.utc)
        run.summary_json = {
            "note": "No normalized canonical transactions available. Upload and confirm schemas first.",
            "by_pass": {},
            "by_reason": {},
            "by_status": {},
            "rule_version": rule_rev.version,
        }
        db.commit()
        db.refresh(run)
        return run

    # Channel scope filter if not ALL
    scope_set = set(cfg.channel_scope)
    if "ALL" not in scope_set:
        txns = [t for t in txns if t.channel in scope_set]

    # Index GL batch-level postings (many-to-one aggregation support)
    gl_batch_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    gl_batch_txns: dict[str, list[CanonicalTransaction]] = defaultdict(list)
    gw_batch_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    gw_batch_rrns: dict[str, set[str]] = defaultdict(set)

    by_rrn: dict[str, dict[str, list[CanonicalTransaction]]] = defaultdict(lambda: defaultdict(list))
    orphan_no_rrn: list[CanonicalTransaction] = []

    for t in txns:
        if t.feed_type == "gl_erp" and t.batch_ref:
            gl_batch_totals[t.batch_ref] += Decimal(t.amount)
            gl_batch_txns[t.batch_ref].append(t)
        if t.feed_type == "gateway" and t.batch_ref:
            gw_batch_totals[t.batch_ref] += Decimal(t.amount)
            if t.rrn:
                gw_batch_rrns[t.batch_ref].add(t.rrn)
        if not t.rrn:
            # Skip GL summary batch headers from orphan list if they aggregate multiple gateway txns
            if t.feed_type == "gl_erp" and t.batch_ref and (t.external_txn_id or "").startswith("BATCH"):
                continue
            orphan_no_rrn.append(t)
            continue
        by_rrn[t.rrn][t.feed_type].append(t)

    # Identify dropped GL batches: batch_ref present in gateway/core with >=2 RRNs and 0 GL entries
    batch_missing_gl_counts: Counter[str] = Counter()
    batch_has_gl: set[str] = {bref for bref, rows in gl_batch_txns.items() if rows}
    for rrn, feed_map in by_rrn.items():
        if "gl_erp" not in feed_map:
            for ft in ("gateway", "core_banking", "settlement"):
                for t in feed_map.get(ft, []):
                    if t.batch_ref:
                        batch_missing_gl_counts[t.batch_ref] += 1
    dropped_batches = {
        bref for bref, cnt in batch_missing_gl_counts.items()
        if cnt >= 2 and bref not in batch_has_gl
    }

    # Check which GL batch aggregates reconcile cleanly against gateway batch totals
    reconciled_batches: set[str] = set()
    if cfg.allow_batch_aggregation:
        for bref, gl_total in gl_batch_totals.items():
            gw_total = gw_batch_totals.get(bref)
            if gw_total is None or gw_total == 0:
                continue
            batch_size = len(gw_batch_rrns.get(bref, set()))
            if batch_size < 2 or batch_size > cfg.max_batch_size:
                continue
            diff = abs(gw_total - gl_total)
            pct = float((diff / gw_total) * Decimal("100"))
            if diff <= Decimal(str(cfg.absolute_amount_tolerance)) or (
                cfg.enable_fee_deduction_match and pct <= cfg.fee_variance_pct
            ):
                reconciled_batches.add(bref)

    results_to_insert: list[dict[str, Any]] = []
    status_counter: Counter[str] = Counter()
    pass_counter: Counter[str] = Counter()
    reason_counter: Counter[str] = Counter()
    total_gross = Decimal("0")
    total_variance = Decimal("0")

    max_timing_hours_allowed = cfg.timing_window_days * 24.0 + (cfg.midnight_grace_minutes / 60.0)
    abs_tol = Decimal(str(cfg.absolute_amount_tolerance))

    for rrn, feed_map in by_rrn.items():
        present = [f for f in FEEDS if feed_map.get(f)]
        missing = [f for f in FEEDS if not feed_map.get(f)]
        all_rows = [t for f in present for t in feed_map[f]]

        # Primary representative row per feed
        rep: dict[str, CanonicalTransaction] = {}
        dup_feeds: list[str] = []
        has_reversal = False

        for f in present:
            rows = feed_map[f]
            non_rev = [x for x in rows if x.direction != "REVERSAL"]
            rev = [x for x in rows if x.direction == "REVERSAL"]
            if rev:
                has_reversal = True
            if len(non_rev) > 1:
                dup_feeds.append(f)
            rep[f] = non_rev[0] if non_rev else rev[0]

        channel = (
            rep.get("gateway") or rep.get("core_banking") or rep.get("settlement") or rep.get("gl_erp")
        ).channel
        batch_ref = next((rep[f].batch_ref for f in FEEDS if f in rep and rep[f].batch_ref), None)

        currencies = {rep[f].currency for f in present}
        timestamps = [_to_utc(rep[f].txn_timestamp) for f in present]
        timing_diff_hours = round((max(timestamps) - min(timestamps)).total_seconds() / 3600.0, 2) if len(timestamps) >= 2 else 0.0
        time_win = _time_window_label(timestamps, cfg.midnight_cutoff_hour_utc)

        gw_amt = Decimal(rep["gateway"].amount) if "gateway" in rep else None
        core_amt = Decimal(rep["core_banking"].amount) if "core_banking" in rep else None
        gl_amt = Decimal(rep["gl_erp"].amount) if "gl_erp" in rep else None
        settle_amt = Decimal(rep["settlement"].amount) if "settlement" in rep else None

        expected_amt = gw_amt if gw_amt is not None else (core_amt if core_amt is not None else (gl_amt if gl_amt is not None else (settle_amt or Decimal("0"))))
        settled_amt = settle_amt if settle_amt is not None else (gl_amt if gl_amt is not None else core_amt)

        present_amts = [a for a in (gw_amt, core_amt, gl_amt, settle_amt) if a is not None]
        if len(present_amts) >= 2:
            variance_amt = (max(present_amts) - min(present_amts)).quantize(AMOUNT_QUANT)
        else:
            variance_amt = expected_amt.quantize(AMOUNT_QUANT)

        variance_pct = round(float((variance_amt / expected_amt) * Decimal("100")), 4) if expected_amt > 0 else 0.0
        if missing and len(present) == 1:
            variance_pct = 100.0

        reasons: list[str] = []
        match_status = MATCH_STATUS_UNMATCH
        match_pass = PASS_4_UNMATCHED
        evidence: dict[str, Any] = {
            "rrn": rrn,
            "present_feeds": present,
            "missing_feeds": missing,
            "timing_diff_hours": timing_diff_hours,
            "variance_pct": variance_pct,
        }

        # Check batch-level GL substitution
        batch_gl_matched = False
        if missing == ["gl_erp"] and batch_ref and batch_ref in reconciled_batches:
            batch_gl_matched = True
            evidence["gl_batch_aggregation"] = {
                "batch_ref": batch_ref,
                "gl_batch_total": str(gl_batch_totals[batch_ref]),
                "gw_batch_total": str(gw_batch_totals[batch_ref]),
            }

        # PASS 1: Exact 4-way match
        if (
            not missing
            and not dup_feeds
            and not has_reversal
            and len(currencies) == 1
            and variance_amt <= EXACT_AMOUNT_DIFF_TOLERANCE
            and timing_diff_hours <= 24.0
        ):
            match_status = MATCH_STATUS_MATCH
            match_pass = PASS_1_EXACT
            evidence["check"] = "Exact RRN, currency, and amount match across all 4 feeds"

        # PASS 2: Tolerance match (fee variance + timing/midnight window)
        elif (
            not missing
            and not dup_feeds
            and not has_reversal
            and len(currencies) == 1
            and (
                variance_amt <= abs_tol
                or (cfg.enable_fee_deduction_match and variance_pct <= cfg.fee_variance_pct)
            )
            and timing_diff_hours <= max_timing_hours_allowed
        ):
            match_status = MATCH_STATUS_MATCH
            match_pass = PASS_2_TOLERANCE
            evidence["check"] = "Matched within configured fee variance and midnight cutoff window"
            evidence["applied_fee_tolerance_pct"] = cfg.fee_variance_pct
            evidence["applied_timing_hours_limit"] = round(max_timing_hours_allowed, 2)

        # PASS 3: Batch aggregation OR Reversal pairing
        elif batch_gl_matched and not dup_feeds and not has_reversal and len(currencies) == 1:
            if variance_amt <= abs_tol or (cfg.enable_fee_deduction_match and variance_pct <= cfg.fee_variance_pct):
                if timing_diff_hours <= max_timing_hours_allowed:
                    match_status = MATCH_STATUS_MATCH
                    match_pass = PASS_3_BATCH_OR_REVERSAL
                    missing = []
                    evidence["check"] = "Matched via GL many-to-one batch aggregation"

        elif has_reversal:
            match_pass = PASS_3_BATCH_OR_REVERSAL
            reasons.append("REVERSAL_OR_CHARGEBACK")
            # Check if reversal nets out cleanly across gateway/core/settlement
            if cfg.allow_reversal_pairing and not missing:
                match_status = MATCH_STATUS_PARTIAL
                evidence["check"] = "Reversal/chargeback paired across feeds; awaiting settlement netting confirmation"
            else:
                match_status = MATCH_STATUS_UNMATCH
                evidence["check"] = "Unresolved reversal or chargeback detected"

        # PASS 4: Deterministic classification of remaining exceptions
        if match_status != MATCH_STATUS_MATCH and not reasons:
            if dup_feeds:
                reasons.append("DUPLICATE_ENTRY")
                evidence["duplicate_feeds"] = dup_feeds

            if len(currencies) > 1:
                reasons.append("CURRENCY_MISMATCH")
                evidence["currencies"] = sorted(currencies)

            if "gl_erp" in missing and batch_ref and batch_ref in dropped_batches:
                reasons.append("DROPPED_BATCH")
                evidence["dropped_batch_ref"] = batch_ref

            for mf in missing:
                if mf == "gl_erp" and "DROPPED_BATCH" in reasons:
                    continue
                reasons.append(MISSING_CODE_BY_FEED[mf])

            if not missing and timing_diff_hours > max_timing_hours_allowed:
                reasons.append("TIMING_CUTOFF_EXCEEDED")

            if not missing and variance_amt > abs_tol:
                if variance_pct > cfg.fee_variance_pct and variance_pct <= 5.0:
                    reasons.append("FEE_VARIANCE_EXCEEDED")
                elif variance_pct > 5.0:
                    reasons.append("AMOUNT_MISMATCH")
                elif variance_pct > cfg.fee_variance_pct:
                    reasons.append("FEE_VARIANCE_EXCEEDED")

            # Unmapped branch/account check for GL/Core
            for f_check in ("core_banking", "gl_erp"):
                if f_check in rep and (rep[f_check].branch_code in ("UNKNOWN", "UNMAPPED", "") or rep[f_check].account_code in ("UNKNOWN", "UNMAPPED", "")):
                    reasons.append("UNMAPPED_BRANCH_OR_ACCOUNT")
                    break

            if not reasons:
                reasons.append("AMOUNT_MISMATCH")

            # Decide PARTIAL_MATCH vs UNMATCH
            if missing and len(present) >= 2 and "DROPPED_BATCH" not in reasons and "DUPLICATE_ENTRY" not in reasons:
                match_status = MATCH_STATUS_PARTIAL
            elif not missing and "FEE_VARIANCE_EXCEEDED" in reasons and "TIMING_CUTOFF_EXCEEDED" not in reasons:
                match_status = MATCH_STATUS_PARTIAL
            else:
                match_status = MATCH_STATUS_UNMATCH

        primary_reason = "NONE" if match_status == MATCH_STATUS_MATCH else reasons[0]
        v_bucket = _variance_bucket(variance_pct, missing) if match_status != MATCH_STATUS_MATCH else "NONE"

        status_counter[match_status] += 1
        pass_counter[match_pass] += 1
        reason_counter[primary_reason] += 1
        total_gross += expected_amt
        if match_status != MATCH_STATUS_MATCH:
            total_variance += variance_amt

        results_to_insert.append(
            {
                "run_id": run.id,
                "match_group_key": f"RRN:{rrn}",
                "rrn": rrn,
                "channel": channel,
                "batch_ref": batch_ref,
                "match_status": match_status,
                "match_pass": match_pass,
                "unmatch_reason_code": primary_reason,
                "reason_codes_json": reasons if match_status != "MATCH" else ["NONE"],
                "present_feeds_json": present,
                "missing_feeds_json": missing,
                "gateway_txn_id": rep["gateway"].id if "gateway" in rep else None,
                "core_txn_id": rep["core_banking"].id if "core_banking" in rep else None,
                "gl_txn_id": rep["gl_erp"].id if "gl_erp" in rep else None,
                "settlement_txn_id": rep["settlement"].id if "settlement" in rep else None,
                "gateway_amount": gw_amt,
                "core_amount": core_amt,
                "gl_amount": gl_amt,
                "settlement_amount": settle_amt,
                "expected_amount": expected_amt.quantize(AMOUNT_QUANT),
                "settled_amount": settled_amt.quantize(AMOUNT_QUANT) if settled_amt is not None else None,
                "variance_amount": variance_amt,
                "variance_pct": variance_pct,
                "timing_diff_hours": timing_diff_hours,
                "variance_bucket": v_bucket,
                "time_window": time_win,
                "evidence_json": evidence,
            }
        )

    # Orphan transactions with missing/unparseable RRN
    for o in orphan_no_rrn:
        missing = [f for f in FEEDS if f != o.feed_type]
        amt = Decimal(o.amount).quantize(AMOUNT_QUANT)
        status_counter[MATCH_STATUS_UNMATCH] += 1
        pass_counter[PASS_4_UNMATCHED] += 1
        reason_counter["INVALID_OR_MISSING_RRN"] += 1
        total_gross += amt
        total_variance += amt
        results_to_insert.append(
            {
                "run_id": run.id,
                "match_group_key": f"ORPHAN:{o.feed_type}:{o.id[:8]}",
                "rrn": None,
                "channel": o.channel,
                "batch_ref": o.batch_ref,
                "match_status": MATCH_STATUS_UNMATCH,
                "match_pass": PASS_4_UNMATCHED,
                "unmatch_reason_code": "INVALID_OR_MISSING_RRN",
                "reason_codes_json": ["INVALID_OR_MISSING_RRN"],
                "present_feeds_json": [o.feed_type],
                "missing_feeds_json": missing,
                "gateway_txn_id": o.id if o.feed_type == "gateway" else None,
                "core_txn_id": o.id if o.feed_type == "core_banking" else None,
                "gl_txn_id": o.id if o.feed_type == "gl_erp" else None,
                "settlement_txn_id": o.id if o.feed_type == "settlement" else None,
                "gateway_amount": amt if o.feed_type == "gateway" else None,
                "core_amount": amt if o.feed_type == "core_banking" else None,
                "gl_amount": amt if o.feed_type == "gl_erp" else None,
                "settlement_amount": amt if o.feed_type == "settlement" else None,
                "expected_amount": amt,
                "settled_amount": None,
                "variance_amount": amt,
                "variance_pct": 100.0,
                "timing_diff_hours": 0.0,
                "variance_bucket": "FULL_MISSING",
                "time_window": "UNKNOWN",
                "evidence_json": {
                    "note": "No RRN found in dedicated column or narrative regex.",
                    "feed_type": o.feed_type,
                },
            }
        )

    if results_to_insert:
        db.bulk_insert_mappings(ReconResult, results_to_insert)

    total_groups = len(results_to_insert)
    matched = status_counter[MATCH_STATUS_MATCH]
    partial = status_counter[MATCH_STATUS_PARTIAL]
    unmatched = status_counter[MATCH_STATUS_UNMATCH]
    match_rate = round((matched / total_groups) * 100.0, 2) if total_groups > 0 else 0.0

    run.total_groups = total_groups
    run.matched_count = matched
    run.partial_match_count = partial
    run.unmatched_count = unmatched
    run.match_rate_pct = match_rate
    run.total_gross_amount = total_gross.quantize(AMOUNT_QUANT)
    run.total_variance_amount = total_variance.quantize(AMOUNT_QUANT)
    run.status = "COMPLETED"
    run.completed_at = datetime.now(timezone.utc)
    run.summary_json = {
        "rule_version": rule_rev.version,
        "rule_name": rule_rev.name,
        "rule_config": cfg.model_dump(),
        "by_status": dict(status_counter),
        "by_pass": dict(pass_counter),
        "by_reason": dict(reason_counter),
        "dropped_batches": sorted(dropped_batches),
        "reconciled_batches": sorted(reconciled_batches),
    }

    log_audit(
        db,
        actor=actor,
        action="RECON_RUN_COMPLETED",
        entity_type="recon_run",
        entity_id=run.id,
        details={
            "rule_revision_id": rule_rev.id,
            "rule_version": rule_rev.version,
            "total_groups": total_groups,
            "matched": matched,
            "partial": partial,
            "unmatched": unmatched,
            "match_rate_pct": match_rate,
        },
    )
    db.commit()
    db.refresh(run)
    return run
