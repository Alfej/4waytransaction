from __future__ import annotations

from app.models import ReconResult
from app.services.ingestion import ingest_manual_upload, normalize_batch_transactions
from app.services.investigation_agent import investigate_run_clusters
from app.services.matcher_4way import run_4way_reconciliation


class _CountingFakeLLM:
    def __init__(self):
        self.calls = 0

    def call_json(self, _system_prompt, user_payload, temperature=0.0):
        self.calls += 1
        return {
            "root_cause_hypothesis": f"Grounded RCA for {user_payload['unmatch_reason_code']}",
            "confidence": 0.89,
            "financial_impact": {"currency": "INR", "total_exposure": 500.0, "affected_records": 2, "severity": "HIGH"},
            "recommended_actions": [{"priority": "HIGH", "owner": "Ops", "action": "Check batch"}],
            "evidence_refs": user_payload["anonymized_sample_refs"],
        }, "groq:mock-model"


def _upload_and_norm(db_session, feed_type: str, csv_text: str, mapping: dict, unit: str = "major"):
    b = ingest_manual_upload(db_session, feed_type=feed_type, filename=f"{feed_type}.csv", raw_bytes=csv_text.encode("utf-8"))
    return normalize_batch_transactions(
        db_session,
        batch=b,
        column_mapping=mapping,
        amount_unit=unit,
        rrn_source_column="narrative" if "narrative" in mapping else None,
        rrn_extraction_regex=r"(?<!\d)(\d{12})(?!\d)" if "narrative" in mapping else None,
    )


def test_4way_passes_and_single_call_per_cluster(db_session):
    # RRN 1001: exact match
    # RRN 1002: within 1.5% fee + midnight cutoff crossing (Pass 2 MATCH)
    # RRN 1003: fee outlier 3.0% (PARTIAL_MATCH / FEE_VARIANCE_EXCEEDED)
    # RRN 1004 & 1005: dropped batch BATCH-X in GL (UNMATCH / DROPPED_BATCH)
    # RRN 1006: reversal/chargeback (PASS_3_BATCH_OR_REVERSAL)
    gw = (
        "gateway_id,rrn,amount_cents,auth_time,batch_id,channel,status\n"
        "G1,635800001001,100000,2026-12-23T10:00:00Z,B1,CARD_POS,OK\n"
        "G2,635800001002,100000,2026-12-23T23:45:00Z,B1,CARD_POS,OK\n"
        "G3,635800001003,100000,2026-12-23T12:00:00Z,B1,CARD_ECOM,OK\n"
        "G4,635800001004,50000,2026-12-23T14:00:00Z,BATCH-X,CARD_POS,OK\n"
        "G5,635800001005,70000,2026-12-23T14:10:00Z,BATCH-X,CARD_POS,OK\n"
        "G6,635800001006,20000,2026-12-23T15:00:00Z,B1,CARD_POS,REVERSAL\n"
    )
    core = (
        "core_id,rrn,amount,posting_time,batch_ref,channel,direction\n"
        "C1,635800001001,1000.00,2026-12-23T10:01:00Z,B1,CARD_POS,DEBIT\n"
        "C2,635800001002,1000.00,2026-12-23T23:46:00Z,B1,CARD_POS,DEBIT\n"
        "C3,635800001003,1000.00,2026-12-23T12:01:00Z,B1,CARD_ECOM,DEBIT\n"
        "C4,635800001004,500.00,2026-12-23T14:01:00Z,BATCH-X,CARD_POS,DEBIT\n"
        "C5,635800001005,700.00,2026-12-23T14:11:00Z,BATCH-X,CARD_POS,DEBIT\n"
        "C6,635800001006,200.00,2026-12-23T15:01:00Z,B1,CARD_POS,REVERSAL\n"
    )
    gl = (
        "journal_id,rrn,amount,entry_date,batch_ref,entry_type\n"
        "L1,635800001001,1000.00,2026-12-23T10:05:00Z,B1,DEBIT\n"
        "L2,635800001002,1000.00,2026-12-24T00:25:00Z,B1,DEBIT\n"
        "L3,635800001003,1000.00,2026-12-23T12:05:00Z,B1,DEBIT\n"
        "L6,635800001006,200.00,2026-12-23T15:05:00Z,B1,REVERSAL\n"
    )
    settle = (
        "bank_ref,amount,value_date,narrative\n"
        "S1,1000.00,2026-12-23T11:00:00Z,SETTLE RRN 635800001001\n"
        "S2,988.00,2026-12-24T00:40:00Z,SETTLE RRN 635800001002\n"
        "S3,970.00,2026-12-23T13:00:00Z,SETTLE RRN 635800001003\n"
        "S4,500.00,2026-12-23T15:00:00Z,SETTLE RRN 635800001004\n"
        "S5,700.00,2026-12-23T15:10:00Z,SETTLE RRN 635800001005\n"
        "S6,200.00,2026-12-23T16:00:00Z,SETTLE RRN 635800001006\n"
    )

    _upload_and_norm(
        db_session,
        "gateway",
        gw,
        {"external_txn_id": "gateway_id", "rrn": "rrn", "amount": "amount_cents", "txn_timestamp": "auth_time", "batch_ref": "batch_id", "channel": "channel", "status_raw": "status"},
        unit="minor",
    )
    _upload_and_norm(
        db_session,
        "core_banking",
        core,
        {"external_txn_id": "core_id", "rrn": "rrn", "amount": "amount", "txn_timestamp": "posting_time", "batch_ref": "batch_ref", "channel": "channel", "direction": "direction"},
    )
    _upload_and_norm(
        db_session,
        "gl_erp",
        gl,
        {"external_txn_id": "journal_id", "rrn": "rrn", "amount": "amount", "txn_timestamp": "entry_date", "batch_ref": "batch_ref", "direction": "entry_type"},
    )
    _upload_and_norm(
        db_session,
        "settlement",
        settle,
        {"external_txn_id": "bank_ref", "amount": "amount", "txn_timestamp": "value_date", "narrative": "narrative"},
    )

    run = run_4way_reconciliation(db_session, run_label="Unit Test 4-Way")
    assert run.total_groups == 6
    assert run.matched_count == 2  # 1001 & 1002

    rows = {r.rrn: r for r in db_session.query(ReconResult).filter_by(run_id=run.id).all()}
    assert rows["635800001001"].match_pass == "PASS_1_EXACT"
    assert rows["635800001002"].match_pass == "PASS_2_TOLERANCE"
    assert rows["635800001003"].unmatch_reason_code == "FEE_VARIANCE_EXCEEDED"
    assert rows["635800001004"].unmatch_reason_code == "DROPPED_BATCH"
    assert rows["635800001005"].unmatch_reason_code == "DROPPED_BATCH"
    assert rows["635800001006"].unmatch_reason_code == "REVERSAL_OR_CHARGEBACK"

    fake_llm = _CountingFakeLLM()
    clusters = investigate_run_clusters(db_session, run_id=run.id, llm_client=fake_llm)
    assert len(clusters) == 3  # FEE_VARIANCE_EXCEEDED, DROPPED_BATCH (grouped 2 rows!), REVERSAL_OR_CHARGEBACK
    assert fake_llm.calls == len(clusters)  # Strictly 1 LLM call per cluster
