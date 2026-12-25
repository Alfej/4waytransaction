from __future__ import annotations

import csv
import hashlib
import io
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pandas as pd
from dateutil import parser as date_parser
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import (
    AMOUNT_QUANT,
    BATCH_STATUS_DUPLICATE_BLOCKED,
    BATCH_STATUS_NORMALIZED,
    BATCH_STATUS_UPLOADED,
    DATA_DATE_FULL_RE,
    DATA_ID_RE,
    DEFAULT_CHANNEL,
    DEFAULT_CURRENCY,
    HEADER_WORD_HINTS,
    KNOWN_CHANNELS,
    KNOWN_CURRENCIES,
    KNOWN_DIRECTIONS,
    KNOWN_STATUSES,
    NUMERIC_FLEX_RE,
    RRN_12_RE,
    RRN_TOKEN_RE,
    are_headers_synthetic,
)
from app.contract import load_contract
from app.models import CanonicalTransaction, QuarantinedRow, RawRow, UploadBatch
from app.pii import mask_card_pan, mask_text_pii
from app.services.audit import log_audit

_MT940_61_RE = re.compile(
    r"^:61:(\d{6})(\d{4})?([CD]R?|RC|RD)([A-Z])?([\d,\.]+)([A-Z0-9]{4})(.*)$"
)


def _cell_looks_like_data(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, (int, float, Decimal, datetime, date, pd.Timestamp)):
        return True
    s = str(val).strip()
    if not s:
        return False
    su = s.upper()
    if NUMERIC_FLEX_RE.fullmatch(s):
        return True
    if DATA_DATE_FULL_RE.fullmatch(s):
        return True
    if DATA_ID_RE.fullmatch(s):
        return True
    if su in KNOWN_CURRENCIES or su in KNOWN_CHANNELS or su in KNOWN_DIRECTIONS or su in KNOWN_STATUSES:
        return True
    digits = re.sub(r"\D", "", s)
    if 12 <= len(digits) <= 19 and len(digits) >= len(s) - 3:
        return True
    if "/" in s and RRN_12_RE.search(s):
        return True
    if "@" in s and "." in s:
        return True
    return False


def _cell_looks_like_header(val: Any) -> bool:
    if val is None or isinstance(val, (int, float, Decimal, datetime, date, pd.Timestamp)):
        return False
    s = str(val).strip()
    if not s or len(s) > 40:
        return False
    if _cell_looks_like_data(s):
        return False
    # Clean identifier-like label (e.g., "auth_time", "Posted Date", "txn_ref")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_ .-]*", s):
        tokens = [t for t in re.split(r"[\s_.-]+", s.lower()) if t]
        if any(t in HEADER_WORD_HINTS for t in tokens):
            return True
        if not re.search(r"\d{2,}", s):
            return True
    return False


def _looks_like_data_row(row_vals: list[Any], second_row_vals: list[Any] | None = None) -> bool:
    """Determine if the first non-empty row in a tabular file is data rather than column headers."""
    non_empty = [v for v in row_vals if v is not None and str(v).strip() != ""]
    if not non_empty:
        return False
    data_hits = sum(1 for v in non_empty if _cell_looks_like_data(v))
    header_hits = sum(1 for v in non_empty if _cell_looks_like_header(v))
    # Explicit header keyword matches win unless data signals dominate strongly
    explicit_kw_hits = sum(
        1 for v in non_empty
        if isinstance(v, str)
        and not _cell_looks_like_data(v)
        and any(t in HEADER_WORD_HINTS for t in re.split(r"[\s_.-]+", v.strip().lower()))
    )
    if explicit_kw_hits >= 2 and data_hits == 0:
        return False
    if data_hits >= 2:
        return True
    if data_hits >= 1 and explicit_kw_hits == 0 and header_hits <= len(non_empty) // 2:
        return True
    if second_row_vals:
        sec_non_empty = [v for v in second_row_vals if v is not None and str(v).strip() != ""]
        if len(sec_non_empty) == len(non_empty) and len(non_empty) >= 2:
            # Check if every non-numeric cell type matches row 2 (strong indicator of no header)
            same_data_mask = sum(
                1 for a, b in zip(row_vals, second_row_vals)
                if _cell_looks_like_data(a) == _cell_looks_like_data(b) and _cell_looks_like_data(a)
            )
            if same_data_mask >= 1 and explicit_kw_hits == 0:
                return True
    return False


def compute_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_file_format(filename: str) -> str:
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext in {"csv", "xlsx", "xls", "parquet", "txt", "mt940", "sta", "xml"}:
        return "xlsx" if ext == "xls" else ext
    if ext in {"tsv", "psv", "dat"}:
        return "txt"
    return "csv"


def _looks_like_mt940(text: str) -> bool:
    return ":61:" in text and (":20:" in text or ":86:" in text)


def _clean_cell(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    if isinstance(val, (pd.Timestamp, datetime)):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, (int, float, bool, Decimal)):
        return val
    s = str(val).replace("\x00", "").strip()
    return s if s != "" else None


def _parse_csv_or_txt(raw_bytes: bytes, delimiter: str | None = None) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    """Returns (headers, valid_rows, quarantined_tuples[row_index, raw_line, error_code, error_reason])."""
    quarantined: list[tuple[int, str, str, str]] = []
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1", errors="replace")
        quarantined.append((0, "[FILE_ENCODING]", "ENCODING_FALLBACK", "File had non-UTF8 bytes; decoded with latin-1 replacement."))

    if _looks_like_mt940(text):
        return _parse_mt940_text(text, quarantined)

    lines = text.splitlines()
    non_empty_lines = [(idx + 1, line) for idx, line in enumerate(lines) if line.strip() != ""]
    if not non_empty_lines:
        raise ValueError("Uploaded file is empty")

    sample = "\n".join(line for _, line in non_empty_lines[:10])
    if delimiter is None:
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",|\t;")
            delimiter = dialect.delimiter
        except csv.Error:
            counts = {d: sample.count(d) for d in (",", "|", "\t", ";")}
            delimiter = max(counts, key=counts.get) if max(counts.values()) > 0 else ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows_list: list[tuple[int, list[str]]] = []
    for row_num, cols in enumerate(reader, start=1):
        raw_line = delimiter.join(cols)
        if not cols or all(c.strip() == "" for c in cols):
            continue
        if "\ufffd" in raw_line or "\x00" in raw_line:
            quarantined.append((row_num, raw_line[:500], "CORRUPTED_BYTES", "Row contains null or undecodable replacement bytes."))
            continue
        raw_rows_list.append((row_num, cols))

    if not raw_rows_list:
        raise ValueError("Uploaded file contains no readable rows")

    first_row = raw_rows_list[0][1]
    second_row = raw_rows_list[1][1] if len(raw_rows_list) > 1 else None
    is_headerless = _looks_like_data_row(first_row, second_row)

    if is_headerless:
        headers = [f"col_{i+1}" for i in range(len(first_row))]
        data_rows = raw_rows_list
    else:
        headers = [c.strip() or f"col_{i+1}" for i, c in enumerate(first_row)]
        data_rows = raw_rows_list[1:]

    valid_rows: list[dict[str, Any]] = []
    for row_num, cols in data_rows:
        raw_line = delimiter.join(cols)
        if len(cols) != len(headers):
            quarantined.append(
                (
                    row_num,
                    raw_line[:500],
                    "COLUMN_COUNT_MISMATCH",
                    f"Expected {len(headers)} columns, got {len(cols)}.",
                )
            )
            continue

        row_dict = {headers[i]: _clean_cell(cols[i]) for i in range(len(headers))}
        valid_rows.append(row_dict)

    return headers, valid_rows, quarantined


def _parse_mt940_text(
    text: str,
    quarantined: list[tuple[int, str, str, str]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    q = quarantined if quarantined is not None else []
    headers = ["value_date", "dc_mark", "amount", "txn_type", "bank_ref", "narrative", "currency"]
    rows: list[dict[str, Any]] = []
    current_currency = "INR"
    current_row: dict[str, Any] | None = None

    for idx, line in enumerate(text.splitlines(), start=1):
        s = line.strip()
        if not s:
            continue
        if s.startswith(":60F:") or s.startswith(":60M:"):
            # e.g., :60F:C261224INR100000,00
            m_curr = re.search(r"[CD]\d{6}([A-Z]{3})", s[5:])
            if m_curr:
                current_currency = m_curr.group(1)
            continue
        if s.startswith(":61:"):
            if current_row is not None:
                rows.append(current_row)
                current_row = None
            m = _MT940_61_RE.match(s)
            if not m:
                q.append((idx, s[:500], "INVALID_MT940_LINE", "Unable to parse :61: statement line."))
                continue
            yymmdd, _entry, dc, _funds, amt_str, txn_type, ref_tail = m.groups()
            try:
                dt = datetime.strptime(yymmdd, "%y%m%d").date().isoformat()
            except ValueError:
                q.append((idx, s[:500], "INVALID_DATE", f"Invalid MT940 date '{yymmdd}'."))
                continue
            amt_norm = amt_str.replace(",", ".")
            if amt_norm.endswith("."):
                amt_norm += "00"
            current_row = {
                "value_date": dt,
                "dc_mark": "CREDIT" if dc.startswith("C") else "DEBIT",
                "amount": amt_norm,
                "txn_type": txn_type,
                "bank_ref": ref_tail.strip(),
                "narrative": "",
                "currency": current_currency,
            }
        elif s.startswith(":86:") and current_row is not None:
            current_row["narrative"] = s[4:].strip()
        elif current_row is not None and not s.startswith(":"):
            current_row["narrative"] = (current_row["narrative"] + " " + s).strip()

    if current_row is not None:
        rows.append(current_row)
    return headers, rows, q


def _parse_xml_bytes(raw_bytes: bytes) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    q: list[tuple[int, str, str, str]] = []
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed XML file: {exc}") from exc

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1] if "}" in tag else tag

    # Support ISO 20022 camt.053 (<Ntry>) or generic record nodes (<Transaction>, <Record>, <Row>)
    candidates = [
        el for el in root.iter()
        if _strip_ns(el.tag).lower() in {"ntry", "transaction", "record", "row", "entry", "tx"}
    ]
    if not candidates:
        candidates = list(root)

    rows: list[dict[str, Any]] = []
    header_set: list[str] = []

    for idx, node in enumerate(candidates, start=1):
        flat: dict[str, Any] = {}
        for child in node.iter():
            if child is node:
                continue
            txt = (child.text or "").strip()
            if txt:
                key = _strip_ns(child.tag)
                if key in flat:
                    flat[key] = f"{flat[key]} | {txt}"
                else:
                    flat[key] = txt
                if "Ccy" in child.attrib:
                    flat.setdefault("currency", child.attrib["Ccy"])
        if not flat:
            q.append((idx, ET.tostring(node, encoding="unicode")[:300], "EMPTY_XML_NODE", "XML entry had no leaf values."))
            continue
        for k in flat:
            if k not in header_set:
                header_set.append(k)
        rows.append(flat)

    return header_set, rows, q


def _parse_xlsx_bytes(raw_bytes: bytes) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    q: list[tuple[int, str, str, str]] = []
    # Read with header=None first so we can explicitly detect whether row 1 is headers or data
    df_raw = pd.read_excel(io.BytesIO(raw_bytes), header=None, dtype=object)
    df_raw = df_raw.dropna(how="all")
    if df_raw.empty:
        raise ValueError("Uploaded Excel file is empty")

    first_vals = [_clean_cell(v) for v in df_raw.iloc[0].tolist()]
    second_vals = [_clean_cell(v) for v in df_raw.iloc[1].tolist()] if len(df_raw) > 1 else None
    is_headerless = _looks_like_data_row(first_vals, second_vals)

    if is_headerless:
        headers = [f"col_{i+1}" for i in range(len(first_vals))]
        data_df = df_raw
        start_row = 1
    else:
        headers = [str(v).strip() if v is not None and str(v).strip() else f"col_{i+1}" for i, v in enumerate(first_vals)]
        data_df = df_raw.iloc[1:]
        start_row = 2

    data_df = data_df.copy()
    data_df.columns = headers
    rows: list[dict[str, Any]] = []
    for idx, rec in enumerate(data_df.to_dict(orient="records"), start=start_row):
        cleaned = {k: _clean_cell(v) for k, v in rec.items()}
        if all(v is None for v in cleaned.values()):
            continue
        if any(isinstance(v, str) and "\x00" in v for v in cleaned.values()):
            q.append((idx, str(cleaned)[:500], "CORRUPTED_BYTES", "Excel row contains null bytes."))
            continue
        rows.append(cleaned)
    return headers, rows, q


def _parse_parquet_bytes(raw_bytes: bytes) -> tuple[list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    q: list[tuple[int, str, str, str]] = []
    df = pd.read_parquet(io.BytesIO(raw_bytes))
    raw_cols = [str(c).strip() for c in df.columns]
    # Normalize generic integer/Unnamed Parquet column names to col_1..col_N
    if are_headers_synthetic(raw_cols):
        headers = [f"col_{i+1}" for i in range(len(raw_cols))]
    else:
        headers = [c or f"col_{i+1}" for i, c in enumerate(raw_cols)]
    df.columns = headers
    rows: list[dict[str, Any]] = []
    for idx, rec in enumerate(df.to_dict(orient="records"), start=1):
        cleaned = {k: _clean_cell(v) for k, v in rec.items()}
        if all(v is None for v in cleaned.values()):
            continue
        rows.append(cleaned)
    return headers, rows, q


def parse_uploaded_file(filename: str, raw_bytes: bytes) -> tuple[str, list[str], list[dict[str, Any]], list[tuple[int, str, str, str]]]:
    fmt = detect_file_format(filename)
    if fmt in {"mt940", "sta"}:
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")
        headers, rows, q = _parse_mt940_text(text)
        return fmt, headers, rows, q
    if fmt == "xml":
        headers, rows, q = _parse_xml_bytes(raw_bytes)
        return fmt, headers, rows, q
    if fmt == "xlsx":
        headers, rows, q = _parse_xlsx_bytes(raw_bytes)
        return fmt, headers, rows, q
    if fmt == "parquet":
        headers, rows, q = _parse_parquet_bytes(raw_bytes)
        return fmt, headers, rows, q
    headers, rows, q = _parse_csv_or_txt(raw_bytes)
    return fmt, headers, rows, q


def ingest_manual_upload(
    db: Session,
    *,
    feed_type: str,
    filename: str,
    raw_bytes: bytes,
    uploaded_by: str = "analyst",
    allow_duplicate: bool = False,
) -> UploadBatch:
    contract = load_contract()
    if feed_type not in contract["feed_types"]:
        raise ValueError(f"Unsupported feed_type '{feed_type}'. Allowed: {list(contract['feed_types'].keys())}")

    if not raw_bytes:
        raise ValueError("Uploaded file has 0 bytes")

    file_sha256 = compute_sha256(raw_bytes)
    existing = db.execute(
        select(UploadBatch).where(
            UploadBatch.file_sha256 == file_sha256,
            UploadBatch.status != BATCH_STATUS_DUPLICATE_BLOCKED,
        ).order_by(UploadBatch.created_at.asc())
    ).scalars().first()

    if existing and not allow_duplicate:
        dup_batch = UploadBatch(
            feed_type=feed_type,
            original_filename=filename,
            file_format=detect_file_format(filename),
            file_sha256=file_sha256,
            file_size_bytes=len(raw_bytes),
            status=BATCH_STATUS_DUPLICATE_BLOCKED,
            is_duplicate=True,
            duplicate_of_batch_id=existing.id,
            uploaded_by=uploaded_by,
        )
        db.add(dup_batch)
        db.flush()
        log_audit(
            db,
            actor=uploaded_by,
            action="UPLOAD_DUPLICATE_BLOCKED",
            entity_type="upload_batch",
            entity_id=dup_batch.id,
            details={"duplicate_of": existing.id, "sha256": file_sha256, "feed_type": feed_type},
        )
        db.commit()
        db.refresh(dup_batch)
        return dup_batch

    storage_dir = Path(get_settings().upload_storage_dir)
    storage_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)
    stored_path = storage_dir / f"{file_sha256[:12]}_{safe_name}"
    stored_path.write_bytes(raw_bytes)

    fmt, headers, valid_rows, quarantined_tuples = parse_uploaded_file(filename, raw_bytes)

    batch = UploadBatch(
        feed_type=feed_type,
        original_filename=filename,
        stored_path=str(stored_path),
        file_format=fmt,
        file_sha256=file_sha256,
        file_size_bytes=len(raw_bytes),
        status=BATCH_STATUS_UPLOADED,
        is_duplicate=bool(existing),
        duplicate_of_batch_id=existing.id if existing else None,
        row_count_raw=len(valid_rows) + len(quarantined_tuples),
        row_count_valid=len(valid_rows),
        row_count_quarantined=len(quarantined_tuples),
        headers_json=headers,
        sample_rows_json=valid_rows[:5],
        uploaded_by=uploaded_by,
    )
    db.add(batch)
    db.flush()

    db.bulk_insert_mappings(
        RawRow,
        [{"batch_id": batch.id, "row_index": i, "raw_payload_json": row} for i, row in enumerate(valid_rows, start=1)],
    )
    if quarantined_tuples:
        db.bulk_insert_mappings(
            QuarantinedRow,
            [
                {
                    "batch_id": batch.id,
                    "row_index": row_idx,
                    "raw_line": raw_line,
                    "error_code": err_code,
                    "error_reason": err_reason,
                }
                for row_idx, raw_line, err_code, err_reason in quarantined_tuples
            ],
        )

    log_audit(
        db,
        actor=uploaded_by,
        action="UPLOAD_INGESTED",
        entity_type="upload_batch",
        entity_id=batch.id,
        details={
            "feed_type": feed_type,
            "filename": filename,
            "format": fmt,
            "sha256": file_sha256,
            "raw_rows": batch.row_count_raw,
            "valid_rows": batch.row_count_valid,
            "quarantined_rows": batch.row_count_quarantined,
            "duplicate_override": bool(existing and allow_duplicate),
        },
    )
    db.commit()
    db.refresh(batch)
    return batch


def _parse_decimal(value: Any, *, minor_units: bool = False) -> Decimal:
    if value is None or str(value).strip() == "":
        raise ValueError("Missing numeric amount")
    cleaned = re.sub(r"[^0-9.\-,]", "", str(value).strip())
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount '{value}'") from exc
    if minor_units:
        dec = dec / Decimal("100")
    return dec.quantize(AMOUNT_QUANT)


def _parse_timestamp(value: Any, date_hint: str | None = None) -> datetime:
    if value is None or str(value).strip() == "":
        raise ValueError("Missing timestamp")
    s = str(value).strip()
    if date_hint:
        try:
            dt = datetime.strptime(s, date_hint)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt = date_parser.parse(s)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid timestamp '{value}'") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_rrn(
    raw_rrn: Any,
    narrative: Any,
    custom_regex: str | None = None,
) -> tuple[str | None, str]:
    if raw_rrn is not None and str(raw_rrn).strip():
        cand = str(raw_rrn).strip().upper()
        # If the dedicated column already looks clean, keep it
        m_12 = RRN_12_RE.search(cand)
        if m_12:
            return m_12.group(1), "COLUMN"
        if len(cand) >= 6:
            return cand, "COLUMN"

    if narrative is not None and str(narrative).strip():
        text = str(narrative)
        if custom_regex:
            try:
                m_custom = re.search(custom_regex, text)
                if m_custom:
                    grp = m_custom.group(1) if m_custom.lastindex else m_custom.group(0)
                    return grp.strip().upper(), "REGEX_NARRATIVE"
            except re.error:
                pass
        m_tok = RRN_TOKEN_RE.search(text)
        if m_tok:
            return m_tok.group(1).strip().upper(), "REGEX_NARRATIVE"
        m_12 = RRN_12_RE.search(text)
        if m_12:
            return m_12.group(1).strip().upper(), "REGEX_NARRATIVE"

    return None, "MISSING"


def normalize_batch_transactions(
    db: Session,
    *,
    batch: UploadBatch,
    column_mapping: dict[str, str],
    amount_unit: str = "major",
    rrn_extraction_regex: str | None = None,
    rrn_source_column: str | None = None,
    date_format_hint: str | None = None,
    actor: str = "analyst",
) -> UploadBatch:
    """Normalize RawRows into CanonicalTransactions using the analyst-confirmed mapping."""
    # Clear prior canonical rows if re-normalizing the same batch
    db.query(CanonicalTransaction).filter(CanonicalTransaction.batch_id == batch.id).delete()

    raw_rows = db.execute(
        select(RawRow).where(RawRow.batch_id == batch.id).order_by(RawRow.row_index.asc())
    ).scalars().all()

    is_minor = amount_unit == "minor"
    # Invert mapping if caller passed source_col -> canonical_field or canonical_field -> source_col
    contract_fields = set(load_contract()["canonical_fields"])
    canon_to_src: dict[str, str] = {}
    for k, v in column_mapping.items():
        if k in contract_fields:
            canon_to_src[k] = v
        elif v in contract_fields:
            canon_to_src[v] = k

    def _get(payload: dict[str, Any], field: str) -> Any:
        src = canon_to_src.get(field)
        return payload.get(src) if src else None

    canonical_records: list[dict[str, Any]] = []
    quarantine_records: list[dict[str, Any]] = []

    for r in raw_rows:
        p = r.raw_payload_json
        try:
            amount_raw = _get(p, "amount")
            amount = _parse_decimal(amount_raw, minor_units=is_minor)
            if amount < 0:
                direction_default = "REVERSAL"
                amount = abs(amount)
            else:
                direction_default = "DEBIT"

            fee_raw = _get(p, "fee_amount")
            fee_amount = _parse_decimal(fee_raw, minor_units=is_minor) if fee_raw not in (None, "") else Decimal("0.0000")

            net_raw = _get(p, "net_amount")
            net_amount = (
                _parse_decimal(net_raw, minor_units=is_minor)
                if net_raw not in (None, "")
                else (amount - abs(fee_amount)).quantize(AMOUNT_QUANT)
            )

            ts_raw = _get(p, "txn_timestamp") or _get(p, "value_date")
            txn_ts = _parse_timestamp(ts_raw, date_hint=date_format_hint)

            val_date_raw = _get(p, "value_date")
            val_date = _parse_timestamp(val_date_raw, date_hint=date_format_hint).date() if val_date_raw else txn_ts.date()

            dir_raw = str(_get(p, "direction") or direction_default).upper()
            if "REV" in dir_raw or "CBK" in dir_raw or "CHARGEBACK" in dir_raw or "REFUND" in dir_raw:
                direction = "REVERSAL"
            elif dir_raw.startswith("C"):
                direction = "CREDIT"
            else:
                direction = "DEBIT"

            status_raw = str(_get(p, "status_raw") or "") or None
            if status_raw and any(tok in status_raw.upper() for tok in ("REV", "CHARGEBACK", "CBK", "REFUND")):
                direction = "REVERSAL"

            narrative_raw = _get(p, "narrative")
            rrn_raw = _get(p, "rrn")
            narr_for_rrn = p.get(rrn_source_column) if rrn_source_column else narrative_raw
            rrn, rrn_source = extract_rrn(rrn_raw, narr_for_rrn, rrn_extraction_regex)

            pan_raw = _get(p, "card_pan_masked")
            pan_masked = mask_card_pan(str(pan_raw)) if pan_raw else None
            narrative_masked = mask_text_pii(str(narrative_raw), preserve_rrn=True) if narrative_raw else None

            currency = str(_get(p, "currency") or DEFAULT_CURRENCY).upper()[:8]
            channel = str(_get(p, "channel") or DEFAULT_CHANNEL).upper()[:32]
            ext_id = str(_get(p, "external_txn_id"))[:128] if _get(p, "external_txn_id") is not None else None
            batch_ref = str(_get(p, "batch_ref"))[:64] if _get(p, "batch_ref") is not None else None
            merchant_id = str(_get(p, "merchant_id"))[:64] if _get(p, "merchant_id") is not None else None
            branch_code = str(_get(p, "branch_code"))[:32] if _get(p, "branch_code") is not None else None
            account_code = str(_get(p, "account_code"))[:64] if _get(p, "account_code") is not None else None

            hash_material = f"{batch.feed_type}|{rrn or ''}|{ext_id or ''}|{amount}|{txn_ts.isoformat()}|{direction}"
            rec_hash = hashlib.sha256(hash_material.encode("utf-8")).hexdigest()

            canonical_records.append(
                {
                    "batch_id": batch.id,
                    "feed_type": batch.feed_type,
                    "row_index": r.row_index,
                    "external_txn_id": ext_id,
                    "rrn": rrn,
                    "rrn_source": rrn_source,
                    "amount": amount,
                    "fee_amount": abs(fee_amount),
                    "net_amount": net_amount,
                    "currency": currency,
                    "txn_timestamp": txn_ts,
                    "value_date": val_date,
                    "direction": direction,
                    "merchant_id": merchant_id,
                    "branch_code": branch_code,
                    "account_code": account_code,
                    "channel": channel,
                    "batch_ref": batch_ref,
                    "card_pan_masked": pan_masked,
                    "narrative_masked": narrative_masked,
                    "status_raw": status_raw,
                    "record_hash": rec_hash,
                }
            )
        except Exception as exc:
            quarantine_records.append(
                {
                    "batch_id": batch.id,
                    "row_index": r.row_index,
                    "raw_line": str(p)[:500],
                    "error_code": "NORMALIZATION_ERROR",
                    "error_reason": str(exc)[:400],
                }
            )

    if canonical_records:
        db.bulk_insert_mappings(CanonicalTransaction, canonical_records)
    if quarantine_records:
        db.bulk_insert_mappings(QuarantinedRow, quarantine_records)

    batch.confirmed_mapping_json = {
        "column_mapping": canon_to_src,
        "amount_unit": amount_unit,
        "rrn_extraction_regex": rrn_extraction_regex,
        "rrn_source_column": rrn_source_column,
        "date_format_hint": date_format_hint,
    }
    batch.row_count_valid = len(canonical_records)
    batch.row_count_quarantined = db.query(QuarantinedRow).filter(QuarantinedRow.batch_id == batch.id).count()
    batch.status = BATCH_STATUS_NORMALIZED

    log_audit(
        db,
        actor=actor,
        action="SCHEMA_CONFIRMED_AND_NORMALIZED",
        entity_type="upload_batch",
        entity_id=batch.id,
        details={
            "normalized_rows": len(canonical_records),
            "quarantined_during_norm": len(quarantine_records),
            "amount_unit": amount_unit,
            "mapping": canon_to_src,
        },
    )
    db.commit()
    db.refresh(batch)
    return batch
