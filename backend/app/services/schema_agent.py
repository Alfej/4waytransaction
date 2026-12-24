from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.contract import load_contract
from app.guardrails import ANTI_INJECTION_SYSTEM_SUFFIX, sanitize_payload_strings
from app.llm_client import GroqJSONClient
from app.models import UploadBatch
from app.pii import mask_sample_rows_for_llm
from app.schemas import SchemaMappingProposal
from app.services.audit import log_audit

_ALIAS_MAP: dict[str, list[str]] = {
    "external_txn_id": ["txn_id", "transaction_id", "gateway_id", "core_id", "journal_id", "gl_id", "bank_ref", "entry_id", "id", "auth_id"],
    "rrn": ["rrn", "urn", "utr", "retrieval_ref", "reference_number", "ref_no", "txn_ref", "payment_ref"],
    "amount": ["amount", "amt", "gross_amount", "amount_cents", "amount_minor", "txn_amount", "settled_amount", "debit_amount", "posting_amount", "amt_minor"],
    "fee_amount": ["fee", "fee_amount", "mdr", "mdr_fee", "interchange", "commission", "charges", "processing_fee", "fee_cents"],
    "net_amount": ["net_amount", "net_amt", "settlement_amt", "net_settled"],
    "currency": ["currency", "ccy", "curr", "iso_currency"],
    "txn_timestamp": ["txn_timestamp", "timestamp", "created_at", "txn_time", "posting_time", "posted_at", "auth_time", "entry_time", "date_time", "datetime", "txn_date", "posting_date", "value_date"],
    "value_date": ["value_date", "val_date", "settlement_date", "settle_date", "posting_date", "entry_date", "gl_date"],
    "direction": ["direction", "dc_mark", "dr_cr", "drcr", "txn_type", "entry_type", "credit_debit", "side"],
    "merchant_id": ["merchant_id", "mid", "merchant", "terminal_merchant"],
    "branch_code": ["branch_code", "branch", "br_code", "sol_id"],
    "account_code": ["account_code", "gl_account", "acct_code", "account_no", "account_number", "ledger_account"],
    "channel": ["channel", "payment_channel", "network", "rail", "source_channel", "mode"],
    "batch_ref": ["batch_ref", "batch_id", "batch_no", "settlement_batch", "gl_batch"],
    "card_pan_masked": ["card_pan", "card_number", "pan", "masked_pan", "card_masked"],
    "narrative": ["narrative", "description", "remarks", "memo", "addtl_info", "remittance", "desc", "details", "particulars"],
    "status_raw": ["status", "txn_status", "raw_status", "state", "auth_status"],
}

_RRN_12_RE = re.compile(r"(?<!\d)(\d{12})(?!\d)")


def _detect_embedded_rrn_column(headers: list[str], sample_rows: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    for col in headers:
        hits = 0
        for row in sample_rows[:5]:
            val = row.get(col)
            if val is not None and _RRN_12_RE.search(str(val)):
                hits += 1
        if hits >= 1:
            return col, r"(?<!\d)(\d{12})(?!\d)"
    return None, None


def _detect_amount_unit(feed_type: str, amount_col: str | None, sample_rows: list[dict[str, Any]]) -> str:
    if amount_col:
        cl = amount_col.lower()
        if any(tok in cl for tok in ("cent", "paise", "minor", "pence")):
            return "minor"
    if feed_type == "gateway" and amount_col:
        vals = [row.get(amount_col) for row in sample_rows[:5] if row.get(amount_col) is not None]
        if vals and all(re.fullmatch(r"-?\d+", str(v).strip()) for v in vals):
            return "minor"
    return "major"


def _heuristic_infer(feed_type: str, headers: list[str], sample_rows: list[dict[str, Any]]) -> SchemaMappingProposal:
    mapping: dict[str, str] = {}
    used_cols: set[str] = set()
    lower_headers = {h: h.lower().strip() for h in headers}

    for canon_field, aliases in _ALIAS_MAP.items():
        # Exact match first
        for h, hl in lower_headers.items():
            if h in used_cols:
                continue
            if hl in aliases:
                mapping[canon_field] = h
                used_cols.add(h)
                break
        if canon_field in mapping:
            continue
        # Substring fallback
        for h, hl in lower_headers.items():
            if h in used_cols:
                continue
            if any(a in hl for a in aliases if len(a) >= 4):
                mapping[canon_field] = h
                used_cols.add(h)
                break

    rrn_src_col: str | None = None
    rrn_regex: str | None = None
    if "rrn" not in mapping:
        rrn_src_col, rrn_regex = _detect_embedded_rrn_column(headers, sample_rows)
        if rrn_src_col and rrn_src_col == mapping.get("narrative"):
            rrn_regex = r"(?<!\d)(\d{12})(?!\d)"
    else:
        rrn_src_col = mapping["rrn"]

    amount_unit = _detect_amount_unit(feed_type, mapping.get("amount"), sample_rows)
    confidence = round(min(0.96, 0.50 + 0.08 * len(mapping)), 2)

    return SchemaMappingProposal(
        column_mapping=mapping,
        amount_unit=amount_unit,
        rrn_extraction_regex=rrn_regex,
        rrn_source_column=rrn_src_col,
        confidence=confidence,
        rationale=(
            f"Deterministic alias/regex inference mapped {len(mapping)}/{len(headers)} columns "
            f"(amount_unit={amount_unit}, rrn_source={rrn_src_col or 'none'})."
        ),
    )


def infer_batch_schema(
    db: Session,
    *,
    batch: UploadBatch,
    actor: str = "analyst",
    llm_client: GroqJSONClient | None = None,
) -> UploadBatch:
    contract = load_contract()
    canonical_fields = contract["canonical_fields"]
    headers = batch.headers_json or []
    sample_rows = batch.sample_rows_json or []
    masked_samples = mask_sample_rows_for_llm(sample_rows, max_rows=5)

    # Always compute deterministic baseline for validation/fallback
    baseline = _heuristic_infer(batch.feed_type, headers, sample_rows)

    system_prompt = (
        "You are a Banking Reconciliation Schema Discovery Agent. "
        "Given ONLY file headers and <=5 PII-masked sample rows for a feed, propose a JSON mapping "
        "to the canonical fields. Return ONLY a JSON object with keys: "
        "column_mapping (object mapping canonical_field -> source_header), "
        "amount_unit ('major' or 'minor'), rrn_extraction_regex (string or null), "
        "rrn_source_column (string or null), date_format_hint (strftime or null), "
        "confidence (float 0..1), rationale (short string). "
        "Do NOT invent source headers that are not in the input headers list."
        + ANTI_INJECTION_SYSTEM_SUFFIX
    )
    user_payload = {
        "feed_type": batch.feed_type,
        "feed_description": contract["feed_types"][batch.feed_type]["description"],
        "canonical_fields": canonical_fields,
        "headers": sanitize_payload_strings(headers, max_str_len=80),
        "masked_sample_rows": sanitize_payload_strings(masked_samples, max_str_len=180),
    }

    client = llm_client or GroqJSONClient()
    parsed, source_tag = client.call_json(system_prompt, user_payload, temperature=0.0)

    proposal = baseline
    if parsed:
        try:
            raw_map = parsed.get("column_mapping") or {}
            # Guardrail: keep only valid canonical keys and real source headers
            header_set = set(headers)
            canon_set = set(canonical_fields)
            safe_map = {
                ck: sv for ck, sv in raw_map.items()
                if ck in canon_set and isinstance(sv, str) and sv in header_set
            }
            if safe_map:
                proposal = SchemaMappingProposal(
                    column_mapping=safe_map,
                    amount_unit=parsed.get("amount_unit") or baseline.amount_unit,
                    rrn_extraction_regex=parsed.get("rrn_extraction_regex") or baseline.rrn_extraction_regex,
                    rrn_source_column=parsed.get("rrn_source_column") or baseline.rrn_source_column,
                    date_format_hint=parsed.get("date_format_hint"),
                    confidence=float(parsed.get("confidence", 0.85)),
                    rationale=str(parsed.get("rationale", "Groq schema inference")),
                )
        except Exception:
            proposal = baseline
            source_tag = "deterministic_fallback"

    batch.proposed_mapping_json = proposal.model_dump()
    batch.schema_confidence = proposal.confidence
    batch.schema_llm_source = source_tag
    batch.status = "SCHEMA_PROPOSED"

    log_audit(
        db,
        actor=actor,
        action="SCHEMA_INFERRED",
        entity_type="upload_batch",
        entity_id=batch.id,
        details={
            "llm_source": source_tag,
            "confidence": proposal.confidence,
            "mapped_fields": list(proposal.column_mapping.keys()),
            "amount_unit": proposal.amount_unit,
            "masked_sample_count": len(masked_samples),
        },
    )
    db.commit()
    db.refresh(batch)
    return batch
