#!/usr/bin/env python3
"""Generate headerless sample files across all 4 banking feeds and multiple formats.

Produces CSV, pipe-delimited TXT, and XLSX files WITH NO HEADER ROW so you can
test automatic headerless detection (`col_1..col_N`), 2-example few-shot Groq
mapping, value-based fallback, and the interactive UI verification dropdowns.
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


def generate_headerless(output_dir: Path, count: int = 25) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    base_ts = datetime(2026, 12, 24, 9, 0, 0, tzinfo=timezone.utc)
    channels = ["CARD_POS", "CARD_ECOM", "UPI", "NEFT", "IMPS"]

    gw_rows: list[list] = []
    core_rows: list[list] = []
    gl_rows: list[list] = []
    settle_rows: list[list] = []

    for i in range(count):
        rrn = f"{635900000000 + i:012d}"
        ch = channels[i % len(channels)]
        gross = round(250.0 + i * 75.50, 2)
        gross_minor = int(round(gross * 100))
        fee = round(gross * 0.012, 2) if i % 4 == 0 else 0.0
        settled = round(gross - fee, 2)
        ts = base_ts + timedelta(minutes=i * 7)
        batch_ref = f"BATCH-NH-{i // 10 + 1:02d}"
        mid = f"MID{2000 + i}"
        branch = f"BR{201 + (i % 5)}"
        acct = f"GL{4010 + (i % 3) * 10}"
        pan = f"4111{1000 + i:04d}{2000 + i:04d}{3000 + i:04d}"

        # 1. Gateway (headerless CSV, minor units, PAN to verify masking)
        gw_rows.append([
            f"GWNH{i+1:05d}",
            rrn,
            gross_minor,
            "INR",
            ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ch,
            mid,
            batch_ref,
            pan,
            "APPROVED",
        ])

        # 2. Core Banking (headerless XLSX, major units)
        core_rows.append([
            f"CBNH{i+1:05d}",
            rrn,
            gross,
            "INR",
            (ts + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S"),
            "DR",
            branch,
            acct,
            ch,
            batch_ref,
        ])

        # 3. GL / ERP (headerless CSV, major units)
        gl_rows.append([
            f"GLNH{i+1:05d}",
            rrn,
            gross,
            fee,
            "INR",
            (ts + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            branch,
            acct,
            batch_ref,
            "DR",
        ])

        # 4. Settlement (headerless pipe-delimited TXT, embedded 12-digit RRN in narrative)
        settle_rows.append([
            f"STLNH{i+1:05d}",
            (ts + timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            settled,
            fee,
            "INR",
            "CREDIT",
            f"CLEARING/{ch}/MER {mid}/RRN {rrn}",
            ch,
        ])

    # Write headerless gateway CSV
    gw_path = output_dir / "gateway_no_header.csv"
    with gw_path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(gw_rows)

    # Write headerless core banking XLSX
    core_path = output_dir / "core_banking_no_header.xlsx"
    pd.DataFrame(core_rows).to_excel(core_path, index=False, header=False)

    # Write headerless GL CSV
    gl_path = output_dir / "gl_erp_no_header.csv"
    with gl_path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(gl_rows)

    # Write headerless pipe-delimited settlement TXT
    settle_path = output_dir / "settlement_no_header.txt"
    with settle_path.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f, delimiter="|").writerows(settle_rows)

    manifest = {
        "row_count": count,
        "headers_included": False,
        "files": {
            "gateway": {"path": str(gw_path), "format": "csv", "amount_unit": "minor"},
            "core_banking": {"path": str(core_path), "format": "xlsx", "amount_unit": "major"},
            "gl_erp": {"path": str(gl_path), "format": "csv", "amount_unit": "major"},
            "settlement": {"path": str(settle_path), "format": "txt (pipe-delimited)", "amount_unit": "major", "rrn_embedded_in": "col_7"},
        },
        "expected_column_order": {
            "gateway": ["external_txn_id", "rrn", "amount (minor)", "currency", "txn_timestamp", "channel", "merchant_id", "batch_ref", "card_pan_masked", "status_raw"],
            "core_banking": ["external_txn_id", "rrn", "amount", "currency", "txn_timestamp", "direction", "branch_code", "account_code", "channel", "batch_ref"],
            "gl_erp": ["external_txn_id", "rrn", "amount", "fee_amount", "currency", "txn_timestamp", "branch_code", "account_code", "batch_ref", "direction"],
            "settlement": ["external_txn_id", "txn_timestamp", "amount", "fee_amount", "currency", "direction", "narrative (embedded RRN)", "channel"],
        },
    }
    manifest_path = output_dir / "headerless_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate headerless 4-way test files (CSV, XLSX, pipe TXT).")
    parser.add_argument("--count", type=int, default=25, help="Number of rows per feed (default: 25)")
    parser.add_argument("--out", type=Path, default=Path("data/sample_headerless"), help="Output directory")
    args = parser.parse_args()

    manifest = generate_headerless(args.out, count=args.count)
    print(f"Generated {manifest['row_count']} headerless rows per feed in {args.out}:")
    for feed, info in manifest["files"].items():
        print(f"  - {feed}: {info['path']} ({info['format']}, unit={info['amount_unit']})")


if __name__ == "__main__":
    main()
