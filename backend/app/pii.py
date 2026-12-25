from __future__ import annotations

import re
from typing import Any

from app.constants import (
    DEFAULT_MAX_SAMPLE_ROWS_TO_LLM,
    RRN_12_RE,
    SYNTHETIC_HEADER_RE,
)
from app.contract import load_contract

_PAN_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
_ACCT_RE = re.compile(r"\b\d{9,18}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_SENSITIVE_KEY_HINTS = ("pan", "card", "account", "acct", "iban", "email", "phone", "mobile", "customer")
_NARRATIVE_KEY_HINTS = ("narr", "desc", "memo", "rem", "text", "info", "detail")


def mask_card_pan(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) < 12:
        return value
    return f"{digits[:4]}****{digits[-4:]}"


def mask_text_pii(text: str, preserve_rrn: bool = True) -> str:
    """Mask card PANs, account numbers, and emails before sending anything to an LLM.

    When preserve_rrn=True, 12-digit numeric references (RRN/URN) are temporarily
    kept intact as tokens so schema inference can still detect embedded RRNs.
    """
    if not text:
        return text

    saved_rrns: dict[str, str] = {}
    masked = text
    if preserve_rrn:
        def _stash(m: re.Match[str]) -> str:
            token = f"__RRN{len(saved_rrns)}__"
            saved_rrns[token] = m.group(1)
            return token

        masked = RRN_12_RE.sub(_stash, masked)

    masked = _EMAIL_RE.sub("[MASKED_EMAIL]", masked)

    def _pan_repl(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19:
            return f"PAN_{digits[:4]}XXXXXX{digits[-4:]}"
        return m.group(0)

    masked = _PAN_RE.sub(_pan_repl, masked)

    def _acct_repl(m: re.Match[str]) -> str:
        s = m.group(0)
        if 9 <= len(s) <= 18:
            return f"ACCT_XXXX{s[-4:]}"
        return s

    masked = _ACCT_RE.sub(_acct_repl, masked)

    if preserve_rrn:
        for token, val in saved_rrns.items():
            # Keep structural shape for schema detection without exposing full raw value
            if token in masked:
                masked = masked.replace(token, f"RRN_{val[:2]}XXXXXXXX{val[-2:]}")
    return masked


def mask_sample_rows_for_llm(rows: list[dict[str, Any]], max_rows: int | None = None) -> list[dict[str, Any]]:
    policy = load_contract().get("pii_masking_policy", {})
    limit = max_rows or int(policy.get("max_sample_rows_to_llm", DEFAULT_MAX_SAMPLE_ROWS_TO_LLM))
    safe_rows: list[dict[str, Any]] = []
    for row in rows[:limit]:
        clean: dict[str, Any] = {}
        for k, v in row.items():
            if v is None:
                clean[k] = None
                continue
            sv = str(v)
            kl = k.lower()
            if any(h in kl for h in _SENSITIVE_KEY_HINTS):
                digits = re.sub(r"\D", "", sv)
                if "email" in kl:
                    clean[k] = "[MASKED_EMAIL]"
                elif len(digits) >= 9:
                    clean[k] = f"MASKED_XXXX{digits[-4:]}"
                else:
                    clean[k] = mask_text_pii(sv, preserve_rrn=False)
            elif any(h in kl for h in _NARRATIVE_KEY_HINTS) or SYNTHETIC_HEADER_RE.match(k.strip()):
                # Preserve 12-digit RRN shape (masked) in narrative & headerless col_N cells
                # so the LLM can still distinguish RRNs from PANs/accounts/amounts.
                clean[k] = mask_text_pii(sv, preserve_rrn=True)[:180]
            else:
                clean[k] = mask_text_pii(sv, preserve_rrn=False)[:120]
        safe_rows.append(clean)
    return safe_rows
