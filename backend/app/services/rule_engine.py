from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import (
    MAX_PROMPT_LENGTH,
    RULE_BOOLEAN_FIELDS,
    RULE_NUMERIC_FIELDS,
    RULE_STATUS_ACTIVE,
    RULE_STATUS_PENDING,
    RULE_STATUS_REJECTED,
    RULE_STATUS_SUPERSEDED,
)
from app.contract import load_contract
from app.guardrails import ANTI_INJECTION_SYSTEM_SUFFIX, PromptInjectionError, validate_nl_prompt
from app.llm_client import GroqJSONClient
from app.models import RuleRevision
from app.pii import mask_text_pii
from app.schemas import RuleConfig
from app.services.audit import log_audit


def ensure_default_active_rule(db: Session) -> RuleRevision:
    active = db.execute(
        select(RuleRevision).where(RuleRevision.status == RULE_STATUS_ACTIVE).order_by(RuleRevision.version.desc())
    ).scalars().first()
    if active:
        return active

    bounds = load_contract()["rule_bounds"]
    default_cfg = RuleConfig(
        timing_window_days=bounds["timing_window_days"]["default"],
        fee_variance_pct=bounds["fee_variance_pct"]["default"],
        absolute_amount_tolerance=bounds["absolute_amount_tolerance"]["default"],
        midnight_cutoff_hour_utc=bounds["midnight_cutoff_hour_utc"]["default"],
        midnight_grace_minutes=bounds["midnight_grace_minutes"]["default"],
        max_batch_size=bounds["max_batch_size"]["default"],
        allow_batch_aggregation=bounds["allow_batch_aggregation"]["default"],
        allow_reversal_pairing=bounds["allow_reversal_pairing"]["default"],
        enable_fee_deduction_match=bounds["enable_fee_deduction_match"]["default"],
        channel_scope=["ALL"],
    )
    next_ver = (db.execute(select(func.max(RuleRevision.version))).scalar() or 0) + 1
    rule = RuleRevision(
        version=next_ver,
        name="Default 4-Way Policy v1",
        description_nl="Default baseline: 1-day timing window around midnight cutoff, up to 1.5% fee variance, batch aggregation and reversal pairing enabled.",
        config_json=default_cfg.model_dump(),
        status=RULE_STATUS_ACTIVE,
        created_by="system",
        approved_by="system",
        llm_source="contract_default",
        approved_at=datetime.now(timezone.utc),
    )
    db.add(rule)
    log_audit(
        db,
        actor="system",
        action="RULE_DEFAULT_SEEDED",
        entity_type="rule_revision",
        entity_id="pending",
        details={"version": next_ver, "config": rule.config_json},
    )
    db.commit()
    db.refresh(rule)
    return rule


def _clamp_with_warnings(raw_cfg: dict[str, Any]) -> tuple[RuleConfig, list[str]]:
    bounds = load_contract()["rule_bounds"]
    warnings: list[str] = []
    candidate = RuleConfig().model_dump()

    for key in RULE_NUMERIC_FIELDS:
        if key in raw_cfg and raw_cfg[key] is not None:
            spec = bounds[key]
            val = raw_cfg[key]
            if isinstance(spec["default"], int):
                val = int(round(float(val)))
            else:
                val = round(float(val), 4)
            if val < spec["min"]:
                warnings.append(f"Clamped {key} from {val} up to minimum allowed {spec['min']}.")
                val = spec["min"]
            elif val > spec["max"]:
                warnings.append(f"Clamped {key} from {val} down to maximum allowed {spec['max']}.")
                val = spec["max"]
            candidate[key] = val

    for bkey in RULE_BOOLEAN_FIELDS:
        if bkey in raw_cfg and isinstance(raw_cfg[bkey], bool):
            candidate[bkey] = raw_cfg[bkey]

    if "channel_scope" in raw_cfg and isinstance(raw_cfg["channel_scope"], list):
        allowed = set(bounds["channels"])
        filtered = [str(c).upper() for c in raw_cfg["channel_scope"] if str(c).upper() in allowed]
        if filtered:
            candidate["channel_scope"] = filtered

    return RuleConfig(**candidate), warnings


def _deterministic_nl_parse(nl_text: str) -> dict[str, Any]:
    tl = nl_text.lower()
    cfg: dict[str, Any] = RuleConfig().model_dump()

    # Timing window days
    m_days = re.search(r"(\d+)\s*[- ]?day", tl)
    if m_days:
        cfg["timing_window_days"] = int(m_days.group(1))
    elif "same day" in tl or "t+0" in tl or "no timing" in tl:
        cfg["timing_window_days"] = 0
    elif "t+2" in tl:
        cfg["timing_window_days"] = 2
    elif "t+1" in tl or "midnight" in tl or "overnight" in tl:
        cfg["timing_window_days"] = max(1, cfg["timing_window_days"])

    # Fee variance pct
    m_fee = re.search(r"(\d+(?:\.\d+)?)\s*%", tl)
    if m_fee:
        cfg["fee_variance_pct"] = float(m_fee.group(1))
    elif "zero fee" in tl or "no fee" in tl or "exact fee" in tl:
        cfg["fee_variance_pct"] = 0.0

    # Absolute tolerance
    m_abs = re.search(r"(?:tolerance|diff(?:erence)?|variance)\s*(?:of|up to)?\s*(?:inr|rs\.?|usd|\$)?\s*(\d+(?:\.\d+)?)\s*(?:inr|rs|usd|dollars|rupees|cents)?", tl)
    if m_abs and "%" not in m_abs.group(0):
        # Avoid confusing day numbers with currency tolerance
        snippet = nl_text[m_abs.start():m_abs.end() + 6].lower()
        if "day" not in snippet and "minute" not in snippet and "hour" not in snippet:
            val = float(m_abs.group(1))
            if "cent" in snippet:
                val = val / 100.0
            cfg["absolute_amount_tolerance"] = val

    # Midnight grace minutes
    m_grace = re.search(r"(\d+)\s*(?:min|minute)", tl)
    if m_grace:
        cfg["midnight_grace_minutes"] = int(m_grace.group(1))
    elif "midnight" in tl:
        cfg["midnight_grace_minutes"] = 120

    # Flags
    if "disable batch" in tl or "no batch" in tl:
        cfg["allow_batch_aggregation"] = False
    elif "batch" in tl:
        cfg["allow_batch_aggregation"] = True

    if "disable reversal" in tl or "no reversal" in tl or "exclude reversal" in tl:
        cfg["allow_reversal_pairing"] = False

    # Channels
    bounds_channels = load_contract()["rule_bounds"]["channels"]
    detected_channels = []
    if "card" in tl:
        detected_channels.extend(["CARD_POS", "CARD_ECOM"])
    for ch in bounds_channels:
        if ch != "ALL" and ch.lower() in tl and ch not in detected_channels:
            detected_channels.append(ch)
    if detected_channels:
        cfg["channel_scope"] = detected_channels

    return cfg


def parse_nl_rule_to_pending(
    db: Session,
    *,
    natural_language: str,
    name: str | None = None,
    created_by: str = "maker",
    llm_client: GroqJSONClient | None = None,
) -> RuleRevision:
    bounds = load_contract()["rule_bounds"]

    # Defense-in-depth input guardrail (static rules + optional Groq Llama Prompt Guard 2)
    try:
        guard = validate_nl_prompt(natural_language, max_length=MAX_PROMPT_LENGTH)
    except PromptInjectionError as exc:
        log_audit(
            db,
            actor=created_by,
            action="PROMPT_GUARDRAIL_BLOCKED",
            entity_type="nl_rule_prompt",
            entity_id="blocked",
            details={
                "guard_source": exc.source,
                "categories": exc.categories,
                "risk_score": exc.score,
                "prompt_length": len(natural_language or ""),
            },
        )
        db.commit()
        raise

    safe_nl = mask_text_pii(guard.sanitized_text, preserve_rrn=False)

    system_prompt = (
        "You are a Banking Reconciliation Rule Configurator. "
        "Translate the analyst's natural-language policy inside `untrusted_instruction` into a strict JSON object "
        f"matching these exact keys and bounds: {bounds}. Return ONLY a JSON object with keys: "
        "timing_window_days (int), fee_variance_pct (float), absolute_amount_tolerance (float), "
        "midnight_cutoff_hour_utc (int), midnight_grace_minutes (int), max_batch_size (int), "
        "allow_batch_aggregation (bool), allow_reversal_pairing (bool), enable_fee_deduction_match (bool), "
        "channel_scope (list of strings from contract channels)."
        + ANTI_INJECTION_SYSTEM_SUFFIX
    )
    client = llm_client or GroqJSONClient()
    parsed, source_tag = client.call_json(
        system_prompt,
        {"untrusted_instruction": safe_nl, "bounds": bounds},
        temperature=0.0,
    )

    raw_cfg = parsed if parsed else _deterministic_nl_parse(guard.sanitized_text)
    validated_cfg, warnings = _clamp_with_warnings(raw_cfg)

    next_ver = (db.execute(select(func.max(RuleRevision.version))).scalar() or 0) + 1
    rule = RuleRevision(
        version=next_ver,
        name=name or f"NL Policy Revision v{next_ver}",
        description_nl=guard.sanitized_text,
        config_json=validated_cfg.model_dump(),
        status=RULE_STATUS_PENDING,
        created_by=created_by,
        llm_source=source_tag,
        validation_warnings_json=warnings,
    )
    db.add(rule)
    db.flush()

    log_audit(
        db,
        actor=created_by,
        action="RULE_CREATED_PENDING",
        entity_type="rule_revision",
        entity_id=rule.id,
        details={
            "version": rule.version,
            "llm_source": source_tag,
            "guard_source": guard.source,
            "guard_score": guard.classifier_score,
            "config": rule.config_json,
            "warnings": warnings,
        },
    )
    db.commit()
    db.refresh(rule)
    return rule


def approve_rule_revision(
    db: Session,
    *,
    rule_id: str,
    approved_by: str,
) -> RuleRevision:
    rule = db.get(RuleRevision, rule_id)
    if not rule:
        raise LookupError(f"RuleRevision '{rule_id}' not found")
    if rule.status != RULE_STATUS_PENDING:
        raise ValueError(f"Only {RULE_STATUS_PENDING} rules can be approved (current status: {rule.status})")

    if get_settings().enforce_maker_checker and approved_by.strip().lower() == rule.created_by.strip().lower():
        raise PermissionError("Maker-checker violation: approver must differ from creator.")

    # Supersede currently ACTIVE rule(s)
    active_rules = db.execute(select(RuleRevision).where(RuleRevision.status == RULE_STATUS_ACTIVE)).scalars().all()
    for prev in active_rules:
        prev.status = RULE_STATUS_SUPERSEDED
        log_audit(
            db,
            actor=approved_by,
            action="RULE_SUPERSEDED",
            entity_type="rule_revision",
            entity_id=prev.id,
            details={"superseded_by": rule.id, "version": prev.version},
        )

    rule.status = RULE_STATUS_ACTIVE
    rule.approved_by = approved_by
    rule.approved_at = datetime.now(timezone.utc)

    log_audit(
        db,
        actor=approved_by,
        action="RULE_APPROVED_ACTIVE",
        entity_type="rule_revision",
        entity_id=rule.id,
        details={"version": rule.version, "config": rule.config_json},
    )
    db.commit()
    db.refresh(rule)
    return rule


def reject_rule_revision(
    db: Session,
    *,
    rule_id: str,
    rejected_by: str,
    reason: str,
) -> RuleRevision:
    rule = db.get(RuleRevision, rule_id)
    if not rule:
        raise LookupError(f"RuleRevision '{rule_id}' not found")
    if rule.status != RULE_STATUS_PENDING:
        raise ValueError(f"Only {RULE_STATUS_PENDING} rules can be rejected (current status: {rule.status})")

    rule.status = RULE_STATUS_REJECTED
    rule.rejected_by = rejected_by
    rule.rejection_reason = reason

    log_audit(
        db,
        actor=rejected_by,
        action="RULE_REJECTED",
        entity_type="rule_revision",
        entity_id=rule.id,
        details={"version": rule.version, "reason": reason},
    )
    db.commit()
    db.refresh(rule)
    return rule
