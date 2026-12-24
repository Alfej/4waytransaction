#!/usr/bin/env python3
"""Deterministic 4-way reconciliation sample data generator.

Generates realistic files across all 4 banking feeds (CSV, XLSX, MT940) plus a
ground_truth.json manifest for automated validation and live demos.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


def _fake_pan(rng: random.Random) -> str:
    prefix = rng.choice(["4111", "5200", "4532", "6070"])
    return f"{prefix}{rng.randint(1000,9999)}{rng.randint(1000,9999)}{rng.randint(1000,9999)}"


def generate(output_dir: Path, count: int = 6000, seed: int = 42) -> dict:
    rng = random.Random(seed)
    output_dir.mkdir(parents=True, exist_ok=True)

    base_day = datetime(2026, 12, 23, 8, 0, 0, tzinfo=timezone.utc)
    channels = ["CARD_POS", "CARD_ECOM", "UPI", "NEFT", "IMPS"]

    gw_rows: list[dict] = []
    core_rows: list[dict] = []
    gl_rows: list[dict] = []
    settle_rows: list[dict] = []
    mt940_lines: list[str] = [":20:RECON20261224", ":25:123456789012", ":28C:00001/001", ":60F:C261223INR0,00"]

    ground_truth_counts: dict[str, int] = {}
    sample_scenarios: dict[str, list[str]] = {}

    def _record(label: str, rrn: str) -> None:
        ground_truth_counts[label] = ground_truth_counts.get(label, 0) + 1
        sample_scenarios.setdefault(label, [])
        if len(sample_scenarios[label]) < 10:
            sample_scenarios[label].append(rrn)

    dropped_batch_ref = "BATCH-DROP-01"
    dropped_batch_quota = max(25, int(count * 0.02))
    fee_outlier_quota = max(20, int(count * 0.02))
    fee_ok_quota = max(30, int(count * 0.04))
    midnight_ok_quota = max(30, int(count * 0.05))
    midnight_exceeded_quota = max(10, int(count * 0.01))
    reversal_quota = max(15, int(count * 0.015))
    dup_quota = max(5, int(count * 0.005))
    missing_settle_quota = max(10, int(count * 0.01))

    # Build scenario assignment deck deterministically
    deck: list[str] = (
        ["DROPPED_BATCH"] * dropped_batch_quota
        + ["FEE_OUTLIER"] * fee_outlier_quota
        + ["FEE_WITHIN_TOLERANCE"] * fee_ok_quota
        + ["MIDNIGHT_WITHIN_TOLERANCE"] * midnight_ok_quota
        + ["TIMING_EXCEEDED"] * midnight_exceeded_quota
        + ["REVERSAL"] * reversal_quota
        + ["DUPLICATE_GW"] * dup_quota
        + ["MISSING_SETTLEMENT"] * missing_settle_quota
    )
    remaining = max(0, count - len(deck))
    deck.extend(["EXACT_MATCH"] * remaining)
    deck = deck[:count]
    rng.shuffle(deck)

    for i in range(count):
        scenario = deck[i]
        rrn = f"{635800000000 + i:012d}"
        channel = rng.choice(channels)
        merchant_id = f"MID{rng.randint(1000, 1050)}"
        branch_code = f"BR{rng.randint(101, 115)}"
        account_code = f"GL{rng.choice(['4010', '4020', '4030'])}"
        batch_ref = dropped_batch_ref if scenario == "DROPPED_BATCH" else f"BATCH-{i // 500 + 1:03d}"

        gross = round(rng.uniform(150.0, 12500.0), 2)
        gross_minor = int(round(gross * 100))
        pan = _fake_pan(rng)

        if scenario in ("MIDNIGHT_WITHIN_TOLERANCE", "TIMING_EXCEEDED"):
            gw_ts = datetime(2026, 12, 23, 23, rng.randint(25, 55), rng.randint(0, 59), tzinfo=timezone.utc)
        else:
            gw_ts = base_day + timedelta(seconds=rng.randint(0, 46800))

        core_ts = gw_ts + timedelta(seconds=rng.randint(10, 180))
        gl_ts = gw_ts + timedelta(minutes=rng.randint(5, 45))
        settle_ts = gw_ts + timedelta(minutes=rng.randint(15, 120))
        settle_amt = gross
        fee_amt = 0.0
        status_raw = "APPROVED"
        direction = "DEBIT"

        if scenario == "MIDNIGHT_WITHIN_TOLERANCE":
            # Crosses midnight -> T+1 within ~1.5 hours (well inside 1-day + 120m grace)
            settle_ts = datetime(2026, 12, 24, 0, rng.randint(15, 58), 0, tzinfo=timezone.utc)
            gl_ts = settle_ts
        elif scenario == "TIMING_EXCEEDED":
            # 3+ days late (exceeds default 1-day + 120m grace)
            settle_ts = gw_ts + timedelta(hours=rng.randint(76, 98))
        elif scenario == "FEE_WITHIN_TOLERANCE":
            fee_pct = rng.uniform(0.008, 0.014)
            fee_amt = round(gross * fee_pct, 2)
            settle_amt = round(gross - fee_amt, 2)
            channel = rng.choice(["CARD_POS", "CARD_ECOM"])
        elif scenario == "FEE_OUTLIER":
            fee_pct = rng.uniform(0.024, 0.036)
            fee_amt = round(gross * fee_pct, 2)
            settle_amt = round(gross - fee_amt, 2)
            channel = rng.choice(["CARD_POS", "CARD_ECOM"])
        elif scenario == "REVERSAL":
            status_raw = "CHARGEBACK_REVERSAL"
            direction = "REVERSAL"

        gw_record = {
            "gateway_id": f"GW{i+1:07d}",
            "rrn": rrn,
            "amount_cents": gross_minor,
            "currency": "INR",
            "auth_time": gw_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "channel": channel,
            "merchant_id": merchant_id,
            "batch_id": batch_ref,
            "card_pan": pan,
            "status": status_raw,
        }
        gw_rows.append(gw_record)
        if scenario == "DUPLICATE_GW":
            dup = dict(gw_record)
            dup["gateway_id"] = f"GW{i+1:07d}R"
            gw_rows.append(dup)

        core_rows.append({
            "core_id": f"CB{i+1:07d}",
            "reference_number": rrn,
            "posting_amount": gross,
            "ccy": "INR",
            "posting_time": core_ts.strftime("%Y-%m-%d %H:%M:%S"),
            "dr_cr": "REV" if scenario == "REVERSAL" else "DR",
            "branch_code": branch_code,
            "account_code": account_code,
            "channel": channel,
            "batch_ref": batch_ref,
        })

        if scenario != "DROPPED_BATCH":
            gl_rows.append({
                "journal_id": f"GL{i+1:07d}",
                "txn_ref": rrn,
                "debit_amount": gross,
                "fee_amount": fee_amt,
                "currency": "INR",
                "entry_date": gl_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "branch_code": branch_code,
                "gl_account": account_code,
                "gl_batch": batch_ref,
                "entry_type": "REV" if scenario == "REVERSAL" else "DR",
            })

        if scenario != "MISSING_SETTLEMENT":
            narrative = f"CLEARING/{channel}/MER {merchant_id}/RRN {rrn}/PAN {pan[:4]}XXXX{pan[-4:]}"
            settle_rows.append({
                "bank_ref": f"STL{i+1:07d}",
                "value_date": settle_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "settled_amount": settle_amt,
                "fee_amount": fee_amt,
                "currency": "INR",
                "dc_mark": "CREDIT" if direction != "REVERSAL" else "REVERSAL",
                "narrative": narrative,
                "channel": channel,
            })
            # Emit compact MT940 sample (first 250 lines so file stays crisp for MT940 upload demo)
            if i < 250:
                yymmdd = settle_ts.strftime("%y%m%d")
                amt_comma = f"{settle_amt:.2f}".replace(".", ",")
                dc_char = "C" if direction != "REVERSAL" else "DR"
                mt940_lines.append(f":61:{yymmdd}{dc_char}{amt_comma}NTRFSTL{i+1:06d}")
                mt940_lines.append(f":86:/ORDP/{channel}/REF {rrn}/MID {merchant_id}")

        _record(scenario, rrn)

    mt940_lines.append(":62F:C261224INR100000,00")

    # Write gateway CSV (+ 2 intentionally corrupted rows for quarantine demo)
    gw_path = output_dir / "gateway_feed.csv"
    gw_fields = list(gw_rows[0].keys())
    with gw_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=gw_fields)
        writer.writeheader()
        writer.writerows(gw_rows)
        f.write("GW_BAD_1,635899999999,BROKEN_EXTRA_COL,1,2,3,4,5,6,7,8,9\n")
        f.write("GW_BAD_2,635899999998\n")

    # Write core banking XLSX
    core_path = output_dir / "core_banking_feed.xlsx"
    pd.DataFrame(core_rows).to_excel(core_path, index=False)

    # Write GL/ERP CSV
    gl_path = output_dir / "gl_erp_feed.csv"
    with gl_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(gl_rows[0].keys()))
        writer.writeheader()
        writer.writerows(gl_rows)

    # Write Settlement CSV (full set with embedded RRN in narrative)
    settle_csv_path = output_dir / "settlement_statement.csv"
    with settle_csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(settle_rows[0].keys()))
        writer.writeheader()
        writer.writerows(settle_rows)

    # Write MT940 subset for format-demo upload
    mt940_path = output_dir / "settlement_sample.sta"
    mt940_path.write_text("\n".join(mt940_lines) + "\n", encoding="utf-8")

    manifest = {
        "seed": seed,
        "total_transactions": count,
        "dropped_batch_ref": dropped_batch_ref,
        "corrupted_gateway_rows_injected": 2,
        "files": {
            "gateway": str(gw_path),
            "core_banking": str(core_path),
            "gl_erp": str(gl_path),
            "settlement": str(settle_csv_path),
            "settlement_mt940_sample": str(mt940_path),
        },
        "scenario_counts": ground_truth_counts,
        "sample_rrns_by_scenario": sample_scenarios,
    }
    manifest_path = output_dir / "ground_truth.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic 4-way banking reconciliation feeds.")
    parser.add_argument("--count", type=int, default=6000, help="Number of base transactions (default: 6000)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    parser.add_argument("--out", type=Path, default=Path("data/sample"), help="Output directory")
    args = parser.parse_args()

    manifest = generate(args.out, count=args.count, seed=args.seed)
    print(f"Generated {manifest['total_transactions']} base 4-way transactions in {args.out}")
    print("Scenario breakdown:", json.dumps(manifest["scenario_counts"], indent=2))


if __name__ == "__main__":
    main()
