"""Single source of truth for static constants, regexes, domain vocabularies, and status tags.

Contract-governed bounds, feed definitions, and reason codes live in
`contracts/recon_schemas.json` (loaded via `app.contract.load_contract()`).
Shared runtime constants used across multiple backend modules live here so they
are defined exactly once.
"""
from __future__ import annotations

import re
from decimal import Decimal

# ---------------------------------------------------------------------------
# Feed & Contract Defaults
# ---------------------------------------------------------------------------
FEED_TYPES: tuple[str, ...] = ("gateway", "core_banking", "gl_erp", "settlement")
MISSING_REASON_BY_FEED: dict[str, str] = {
    "gateway": "MISSING_IN_GATEWAY",
    "core_banking": "MISSING_IN_CORE",
    "gl_erp": "MISSING_IN_GL",
    "settlement": "MISSING_IN_SETTLEMENT",
}

DEFAULT_CURRENCY = "INR"
DEFAULT_CHANNEL = "CARD_POS"
DEFAULT_MAX_SAMPLE_ROWS_TO_LLM = 5
MAX_SAMPLE_IDS_PER_CLUSTER = 8
MAX_PROMPT_LENGTH = 2000

# ---------------------------------------------------------------------------
# Numeric Precision & Thresholds
# ---------------------------------------------------------------------------
AMOUNT_QUANT = Decimal("0.0001")
MONEY_CENT_QUANT = Decimal("0.01")
EXACT_AMOUNT_DIFF_TOLERANCE = Decimal("0.01")

# ---------------------------------------------------------------------------
# Status, Pass & LLM Source Tags
# ---------------------------------------------------------------------------
DETERMINISTIC_FALLBACK_TAG = "deterministic_fallback"

BATCH_STATUS_UPLOADED = "UPLOADED"
BATCH_STATUS_DUPLICATE_BLOCKED = "DUPLICATE_BLOCKED"
BATCH_STATUS_SCHEMA_PROPOSED = "SCHEMA_PROPOSED"
BATCH_STATUS_NORMALIZED = "NORMALIZED"

RULE_STATUS_PENDING = "PENDING_APPROVAL"
RULE_STATUS_ACTIVE = "ACTIVE"
RULE_STATUS_REJECTED = "REJECTED"
RULE_STATUS_SUPERSEDED = "SUPERSEDED"

MATCH_STATUS_MATCH = "MATCH"
MATCH_STATUS_PARTIAL = "PARTIAL_MATCH"
MATCH_STATUS_UNMATCH = "UNMATCH"

PASS_1_EXACT = "PASS_1_EXACT"
PASS_2_TOLERANCE = "PASS_2_TOLERANCE"
PASS_3_BATCH_OR_REVERSAL = "PASS_3_BATCH_OR_REVERSAL"
PASS_4_UNMATCHED = "PASS_4_UNMATCHED"

RULE_NUMERIC_FIELDS: tuple[str, ...] = (
    "timing_window_days",
    "fee_variance_pct",
    "absolute_amount_tolerance",
    "midnight_cutoff_hour_utc",
    "midnight_grace_minutes",
    "max_batch_size",
)
RULE_BOOLEAN_FIELDS: tuple[str, ...] = (
    "allow_batch_aggregation",
    "allow_reversal_pairing",
    "enable_fee_deduction_match",
)

# ---------------------------------------------------------------------------
# Domain Value Vocabularies (shared by header detection & value-based mapper)
# ---------------------------------------------------------------------------
KNOWN_CURRENCIES: frozenset[str] = frozenset({"INR", "USD", "EUR", "GBP", "AED", "SGD", "JPY"})
KNOWN_CHANNELS: frozenset[str] = frozenset({"CARD_POS", "CARD_ECOM", "UPI", "NEFT", "RTGS", "IMPS"})
KNOWN_DIRECTIONS: frozenset[str] = frozenset(
    {"DR", "CR", "DEBIT", "CREDIT", "REV", "REVERSAL", "CHARGEBACK", "REFUND"}
)
KNOWN_STATUSES: frozenset[str] = frozenset(
    {"APPROVED", "SUCCESS", "PENDING", "FAILED", "SETTLED", "REVERSAL", "CHARGEBACK_REVERSAL", "OK"}
)
HEADER_WORD_HINTS: frozenset[str] = frozenset(
    {
        "id", "txn", "transaction", "rrn", "urn", "utr", "ref", "reference", "amount", "amt",
        "fee", "mdr", "net", "currency", "ccy", "date", "time", "timestamp", "posting", "value",
        "val", "direction", "dr", "cr", "type", "merchant", "mid", "branch", "account", "acct",
        "gl", "channel", "batch", "pan", "card", "narrative", "description", "desc", "remarks",
        "status", "journal", "gateway", "core", "bank", "settled", "entry", "debit", "credit",
    }
)

# ---------------------------------------------------------------------------
# Compiled Patterns (shared across ingestion, PII masking & schema discovery)
# ---------------------------------------------------------------------------
RRN_12_PATTERN = r"(?<!\d)(\d{12})(?!\d)"
RRN_12_RE = re.compile(RRN_12_PATTERN)
RRN_TOKEN_RE = re.compile(r"(?:RRN|URN|REF|UTR)[:/\s-]*([A-Z0-9]{10,16})", re.IGNORECASE)
SYNTHETIC_HEADER_RE = re.compile(r"^(?:col_\d+|column_?\d+|unnamed:\s*\d+|\d+)$", re.IGNORECASE)

NUMERIC_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
NUMERIC_FLEX_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")
DATA_DATE_FULL_RE = re.compile(
    r"^(?:\d{4}[-/]\d{2}[-/]\d{2}|\d{2}[-/]\d{2}[-/]\d{4})"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)
DATA_DATE_START_RE = re.compile(r"^\d{4}[-/]\d{2}[-/]\d{2}|^\d{2}[-/]\d{2}[-/]\d{4}")
DATA_ID_RE = re.compile(r"^(?:GW|CB|GL|STL|TXN|MID|BR|BATCH|ACCT)[_-]?[A-Z0-9-]*\d+$", re.IGNORECASE)
EXT_TXN_ID_RE = re.compile(r"^(?:GW|CB|GL|STL|TXN|AUTH)[_-]?\d+[A-Z0-9]*$", re.IGNORECASE)
BATCH_REF_RE = re.compile(r"^BATCH[_-][A-Z0-9-]+$", re.IGNORECASE)
MERCHANT_ID_RE = re.compile(r"^MID[_-]?\d+$", re.IGNORECASE)
BRANCH_CODE_RE = re.compile(r"^BR[_-]?\d+$", re.IGNORECASE)
GL_ACCOUNT_RE = re.compile(r"^GL\d{3,}$", re.IGNORECASE)
MASKED_OR_RAW_PAN_RE = re.compile(r"\d{4}[\dXx* -]{5,15}\d{4}")


def are_headers_synthetic(headers: list[str]) -> bool:
    """Return True when the majority of column headers are synthetic/unnamed (e.g., col_1, Unnamed: 0)."""
    if not headers:
        return True
    synthetic_count = sum(1 for h in headers if SYNTHETIC_HEADER_RE.match(str(h).strip()))
    return synthetic_count >= max(1, (len(headers) + 1) // 2)
