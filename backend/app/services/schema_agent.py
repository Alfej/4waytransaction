from __future__ import annotations

import re
from typing import Any

from dateutil import parser as date_parser
from sqlalchemy.orm import Session

from app.constants import (
    BATCH_REF_RE,
    BATCH_STATUS_SCHEMA_PROPOSED,
    BRANCH_CODE_RE,
    DATA_DATE_START_RE,
    DEFAULT_MAX_SAMPLE_ROWS_TO_LLM,
    DETERMINISTIC_FALLBACK_TAG,
    EXT_TXN_ID_RE,
    GL_ACCOUNT_RE,
    KNOWN_CHANNELS,
    KNOWN_CURRENCIES,
    KNOWN_DIRECTIONS,
    KNOWN_STATUSES,
    MASKED_OR_RAW_PAN_RE,
    MERCHANT_ID_RE,
    NUMERIC_RE,
    RRN_12_PATTERN,
    RRN_12_RE,
    are_headers_synthetic,
)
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

# 2 synthetic few-shot reference examples per feed type so Groq knows how real rows look
# even when column headers are missing or non-standard (col_1, col_2, ...).
FEED_FEW_SHOT_EXAMPLES: dict[str, list[dict[str, Any]]] = {
    "gateway": [
        {
            "example_type": "headed_gateway_minor_units",
            "headers": ["gateway_id", "rrn", "amount_cents", "currency", "auth_time", "channel", "merchant_id", "batch_id", "card_pan", "status"],
            "sample_row": {
                "gateway_id": "GW0000101", "rrn": "RRN_63XXXXXXXX01", "amount_cents": "125050",
                "currency": "INR", "auth_time": "2026-12-23T14:22:00Z", "channel": "CARD_POS",
                "merchant_id": "MID1004", "batch_id": "BATCH-001", "card_pan": "MASKED_XXXX4242", "status": "APPROVED",
            },
            "expected_mapping": {
                "external_txn_id": "gateway_id", "rrn": "rrn", "amount": "amount_cents", "currency": "currency",
                "txn_timestamp": "auth_time", "channel": "channel", "merchant_id": "merchant_id",
                "batch_ref": "batch_id", "card_pan_masked": "card_pan", "status_raw": "status",
            },
            "amount_unit": "minor",
        },
        {
            "example_type": "headerless_gateway_row",
            "headers": ["col_1", "col_2", "col_3", "col_4", "col_5", "col_6"],
            "sample_row": {
                "col_1": "GW0000202", "col_2": "RRN_63XXXXXXXX02", "col_3": "45000",
                "col_4": "INR", "col_5": "2026-12-23T23:45:10Z", "col_6": "CARD_ECOM",
            },
            "expected_mapping": {
                "external_txn_id": "col_1", "rrn": "col_2", "amount": "col_3",
                "currency": "col_4", "txn_timestamp": "col_5", "channel": "col_6",
            },
            "amount_unit": "minor",
        },
    ],
    "core_banking": [
        {
            "example_type": "headed_core_banking_major_units",
            "headers": ["core_id", "reference_number", "posting_amount", "ccy", "posting_time", "dr_cr", "branch_code", "account_code", "channel", "batch_ref"],
            "sample_row": {
                "core_id": "CB0000101", "reference_number": "RRN_63XXXXXXXX01", "posting_amount": "1250.50",
                "ccy": "INR", "posting_time": "2026-12-23 14:22:40", "dr_cr": "DR",
                "branch_code": "BR105", "account_code": "GL4010", "channel": "CARD_POS", "batch_ref": "BATCH-001",
            },
            "expected_mapping": {
                "external_txn_id": "core_id", "rrn": "reference_number", "amount": "posting_amount",
                "currency": "ccy", "txn_timestamp": "posting_time", "direction": "dr_cr",
                "branch_code": "branch_code", "account_code": "account_code", "channel": "channel", "batch_ref": "batch_ref",
            },
            "amount_unit": "major",
        },
        {
            "example_type": "headerless_core_banking_row",
            "headers": ["col_1", "col_2", "col_3", "col_4", "col_5", "col_6"],
            "sample_row": {
                "col_1": "CB0000202", "col_2": "RRN_63XXXXXXXX02", "col_3": "450.00",
                "col_4": "2026-12-23 23:46:00", "col_5": "DR", "col_6": "BR102",
            },
            "expected_mapping": {
                "external_txn_id": "col_1", "rrn": "col_2", "amount": "col_3",
                "txn_timestamp": "col_4", "direction": "col_5", "branch_code": "col_6",
            },
            "amount_unit": "major",
        },
    ],
    "gl_erp": [
        {
            "example_type": "headed_gl_journal",
            "headers": ["journal_id", "txn_ref", "debit_amount", "fee_amount", "currency", "entry_date", "branch_code", "gl_account", "gl_batch", "entry_type"],
            "sample_row": {
                "journal_id": "GL0000101", "txn_ref": "RRN_63XXXXXXXX01", "debit_amount": "1250.50",
                "fee_amount": "15.00", "currency": "INR", "entry_date": "2026-12-23T14:35:00Z",
                "branch_code": "BR105", "gl_account": "GL4010", "gl_batch": "BATCH-001", "entry_type": "DR",
            },
            "expected_mapping": {
                "external_txn_id": "journal_id", "rrn": "txn_ref", "amount": "debit_amount",
                "fee_amount": "fee_amount", "currency": "currency", "txn_timestamp": "entry_date",
                "branch_code": "branch_code", "account_code": "gl_account", "batch_ref": "gl_batch", "direction": "entry_type",
            },
            "amount_unit": "major",
        },
        {
            "example_type": "headerless_gl_row",
            "headers": ["col_1", "col_2", "col_3", "col_4", "col_5", "col_6"],
            "sample_row": {
                "col_1": "GL0000202", "col_2": "RRN_63XXXXXXXX02", "col_3": "450.00",
                "col_4": "0.00", "col_5": "2026-12-23T23:55:00Z", "col_6": "BATCH-002",
            },
            "expected_mapping": {
                "external_txn_id": "col_1", "rrn": "col_2", "amount": "col_3",
                "fee_amount": "col_4", "txn_timestamp": "col_5", "batch_ref": "col_6",
            },
            "amount_unit": "major",
        },
    ],
    "settlement": [
        {
            "example_type": "headed_settlement_embedded_rrn",
            "headers": ["bank_ref", "value_date", "settled_amount", "fee_amount", "currency", "dc_mark", "narrative", "channel"],
            "sample_row": {
                "bank_ref": "STL0000101", "value_date": "2026-12-24T00:25:00Z", "settled_amount": "1235.50",
                "fee_amount": "15.00", "currency": "INR", "dc_mark": "CREDIT",
                "narrative": "CLEARING/CARD_POS/MER MID1004/RRN RRN_63XXXXXXXX01/PAN PAN_4111XXXXXX1111", "channel": "CARD_POS",
            },
            "expected_mapping": {
                "external_txn_id": "bank_ref", "txn_timestamp": "value_date", "amount": "settled_amount",
                "fee_amount": "fee_amount", "currency": "currency", "direction": "dc_mark",
                "narrative": "narrative", "channel": "channel",
            },
            "amount_unit": "major",
            "rrn_source_column": "narrative",
            "rrn_extraction_regex": RRN_12_PATTERN,
        },
        {
            "example_type": "headerless_settlement_row",
            "headers": ["col_1", "col_2", "col_3", "col_4", "col_5"],
            "sample_row": {
                "col_1": "STL0000202", "col_2": "2026-12-24T00:30:00Z", "col_3": "445.00",
                "col_4": "INR", "col_5": "CLEARING/UPI/REF RRN_63XXXXXXXX02",
            },
            "expected_mapping": {
                "external_txn_id": "col_1", "txn_timestamp": "col_2", "amount": "col_3",
                "currency": "col_4", "narrative": "col_5",
            },
            "amount_unit": "major",
            "rrn_source_column": "col_5",
            "rrn_extraction_regex": RRN_12_PATTERN,
        },
    ],
}


def _detect_embedded_rrn_column(headers: list[str], sample_rows: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    for col in headers:
        hits = 0
        for row in sample_rows[:DEFAULT_MAX_SAMPLE_ROWS_TO_LLM]:
            val = row.get(col)
            if val is not None and RRN_12_RE.search(str(val)):
                hits += 1
        if hits >= 1:
            return col, RRN_12_PATTERN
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


def _is_parseable_date(s: str) -> bool:
    if not DATA_DATE_START_RE.match(s):
        return False
    try:
        date_parser.parse(s)
        return True
    except Exception:
        return False


def _infer_by_values(
    headers: list[str],
    sample_rows: list[dict[str, Any]],
    existing_mapping: dict[str, str],
) -> dict[str, str]:
    """Infer canonical fields from cell value shapes (essential for headerless col_1..col_N files)."""
    mapping = dict(existing_mapping)
    used_cols = set(mapping.values())
    numeric_candidates: list[tuple[str, float, bool]] = []

    for col in headers:
        if col in used_cols:
            continue
        vals = [str(r.get(col)).strip() for r in sample_rows[:DEFAULT_MAX_SAMPLE_ROWS_TO_LLM] if r.get(col) is not None and str(r.get(col)).strip() != ""]
        if not vals:
            continue
        n = len(vals)
        vals_upper = [v.upper() for v in vals]

        if "currency" not in mapping and sum(1 for v in vals_upper if v in KNOWN_CURRENCIES) >= max(1, n // 2):
            mapping["currency"] = col
            used_cols.add(col)
            continue
        if "channel" not in mapping and sum(1 for v in vals_upper if v in KNOWN_CHANNELS) >= max(1, n // 2):
            mapping["channel"] = col
            used_cols.add(col)
            continue
        if "direction" not in mapping and sum(1 for v in vals_upper if v in KNOWN_DIRECTIONS) >= max(1, n // 2):
            mapping["direction"] = col
            used_cols.add(col)
            continue
        if "status_raw" not in mapping and sum(1 for v in vals_upper if v in KNOWN_STATUSES) >= max(1, n // 2):
            mapping["status_raw"] = col
            used_cols.add(col)
            continue
        if "txn_timestamp" not in mapping and sum(1 for v in vals if _is_parseable_date(v)) >= max(1, n // 2):
            mapping["txn_timestamp"] = col
            used_cols.add(col)
            continue
        if "batch_ref" not in mapping and sum(1 for v in vals if BATCH_REF_RE.match(v)) >= max(1, n // 2):
            mapping["batch_ref"] = col
            used_cols.add(col)
            continue
        if "merchant_id" not in mapping and sum(1 for v in vals if MERCHANT_ID_RE.match(v)) >= max(1, n // 2):
            mapping["merchant_id"] = col
            used_cols.add(col)
            continue
        if "branch_code" not in mapping and sum(1 for v in vals if BRANCH_CODE_RE.match(v)) >= max(1, n // 2):
            mapping["branch_code"] = col
            used_cols.add(col)
            continue
        if "account_code" not in mapping and sum(1 for v in vals if GL_ACCOUNT_RE.match(v)) >= max(1, n // 2):
            mapping["account_code"] = col
            used_cols.add(col)
            continue
        if "external_txn_id" not in mapping and sum(1 for v in vals if EXT_TXN_ID_RE.match(v)) >= max(1, n // 2):
            mapping["external_txn_id"] = col
            used_cols.add(col)
            continue
        # Card PAN (13-19 digits, possibly with X/spaces)
        if "card_pan_masked" not in mapping and sum(1 for v in vals if MASKED_OR_RAW_PAN_RE.fullmatch(v) and 13 <= len(re.sub(r"[ -]", "", v)) <= 19) >= max(1, n // 2):
            mapping["card_pan_masked"] = col
            used_cols.add(col)
            continue
        # Exact 12-digit numeric RRN (check before generic numeric amounts!)
        if "rrn" not in mapping and sum(1 for v in vals if re.fullmatch(r"\d{12}", v)) >= max(1, n // 2):
            mapping["rrn"] = col
            used_cols.add(col)
            continue
        # Numeric amount candidates
        if all(NUMERIC_RE.fullmatch(v) for v in vals):
            nums = [abs(float(v)) for v in vals]
            avg_mag = sum(nums) / len(nums)
            has_decimal = any("." in v for v in vals)
            numeric_candidates.append((col, avg_mag, has_decimal))
            continue
        # Narrative / unstructured description containing spaces or slashes
        if "narrative" not in mapping and sum(1 for v in vals if ("/" in v or " " in v) and len(v) >= 8) >= max(1, n // 2):
            mapping["narrative"] = col
            used_cols.add(col)
            continue

    # Assign remaining numeric columns: largest magnitude -> amount, next smaller -> fee_amount
    if numeric_candidates:
        numeric_candidates.sort(key=lambda t: t[1], reverse=True)
        for col, _mag, _dec in numeric_candidates:
            if "amount" not in mapping:
                mapping["amount"] = col
            elif "fee_amount" not in mapping:
                mapping["fee_amount"] = col

    return mapping


def _heuristic_infer(feed_type: str, headers: list[str], sample_rows: list[dict[str, Any]]) -> SchemaMappingProposal:
    headers_detected = not are_headers_synthetic(headers)
    mapping: dict[str, str] = {}
    used_cols: set[str] = set()

    if headers_detected:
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

    # Value-based inference fills ALL columns for headerless files (col_1..col_N)
    # and rescues any weirdly-named columns in headed files!
    mapping = _infer_by_values(headers, sample_rows, mapping)

    rrn_src_col: str | None = None
    rrn_regex: str | None = None
    if "rrn" not in mapping:
        rrn_src_col, rrn_regex = _detect_embedded_rrn_column(headers, sample_rows)
        if rrn_src_col and rrn_src_col == mapping.get("narrative"):
            rrn_regex = RRN_12_PATTERN
    else:
        rrn_src_col = mapping["rrn"]

    amount_unit = _detect_amount_unit(feed_type, mapping.get("amount"), sample_rows)
    base_conf = 0.50 if headers_detected else 0.40
    confidence = round(min(0.95 if headers_detected else 0.82, base_conf + 0.07 * len(mapping)), 2)
    needs_verify = (not headers_detected) or confidence < 0.75 or "amount" not in mapping or "txn_timestamp" not in mapping

    header_note = "Headers detected." if headers_detected else "NO headers detected — inferred from sample cell values; please verify before confirming."
    return SchemaMappingProposal(
        column_mapping=mapping,
        amount_unit=amount_unit,
        rrn_extraction_regex=rrn_regex,
        rrn_source_column=rrn_src_col,
        confidence=confidence,
        headers_detected=headers_detected,
        needs_manual_verification=needs_verify,
        rationale=(
            f"{header_note} Deterministic mapper mapped {len(mapping)}/{len(headers)} columns "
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
    headers_detected = not are_headers_synthetic(headers)
    masked_samples = mask_sample_rows_for_llm(sample_rows, max_rows=DEFAULT_MAX_SAMPLE_ROWS_TO_LLM)
    few_shot = FEED_FEW_SHOT_EXAMPLES.get(batch.feed_type, [])[:2]

    # Always compute deterministic baseline for validation/fallback
    baseline = _heuristic_infer(batch.feed_type, headers, sample_rows)

    system_prompt = (
        "You are a Banking Reconciliation Schema Discovery Agent. "
        "You receive: (1) 2 reference `few_shot_examples` showing how data looks for this feed type "
        "(including headerless examples), (2) `headers` (may be synthetic `col_1..col_N` if headers were missing), "
        "and (3) up to 5 PII-masked `masked_sample_rows` from the uploaded file. "
        "Identify which source column corresponds to each canonical field using BOTH column names (if meaningful) "
        "AND actual cell value patterns (timestamps, currencies, channels, directions, 12-digit RRN_XX... references, "
        "PAN masks, minor vs major amounts, narratives with embedded RRNs). "
        "Return ONLY a JSON object with keys: "
        "column_mapping (object mapping canonical_field -> source_header), "
        "amount_unit ('major' or 'minor'), rrn_extraction_regex (string or null), "
        "rrn_source_column (string or null), date_format_hint (strftime or null), "
        "confidence (float 0..1), rationale (short string explaining the mapping and flagging uncertainty if headers are missing). "
        "Do NOT invent source headers that are not in the input headers list."
        + ANTI_INJECTION_SYSTEM_SUFFIX
    )
    user_payload = {
        "feed_type": batch.feed_type,
        "feed_description": contract["feed_types"][batch.feed_type]["description"],
        "canonical_fields": canonical_fields,
        "headers_detected": headers_detected,
        "few_shot_examples": few_shot,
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
                conf = float(parsed.get("confidence", 0.85))
                needs_verify = (
                    (not headers_detected)
                    or conf < 0.75
                    or "amount" not in safe_map
                    or "txn_timestamp" not in safe_map
                )
                proposal = SchemaMappingProposal(
                    column_mapping=safe_map,
                    amount_unit=parsed.get("amount_unit") or baseline.amount_unit,
                    rrn_extraction_regex=parsed.get("rrn_extraction_regex") or baseline.rrn_extraction_regex,
                    rrn_source_column=parsed.get("rrn_source_column") or baseline.rrn_source_column,
                    date_format_hint=parsed.get("date_format_hint"),
                    confidence=conf,
                    headers_detected=headers_detected,
                    needs_manual_verification=needs_verify,
                    rationale=str(parsed.get("rationale", "Groq schema inference")),
                )
        except Exception:
            proposal = baseline
            source_tag = DETERMINISTIC_FALLBACK_TAG

    batch.proposed_mapping_json = proposal.model_dump()
    batch.schema_confidence = proposal.confidence
    batch.schema_llm_source = source_tag
    batch.status = BATCH_STATUS_SCHEMA_PROPOSED

    log_audit(
        db,
        actor=actor,
        action="SCHEMA_INFERRED",
        entity_type="upload_batch",
        entity_id=batch.id,
        details={
            "llm_source": source_tag,
            "headers_detected": headers_detected,
            "needs_manual_verification": proposal.needs_manual_verification,
            "confidence": proposal.confidence,
            "mapped_fields": list(proposal.column_mapping.keys()),
            "amount_unit": proposal.amount_unit,
            "few_shot_count": len(few_shot),
            "masked_sample_count": len(masked_samples),
        },
    )
    db.commit()
    db.refresh(batch)
    return batch
