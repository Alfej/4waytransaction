from __future__ import annotations

from app.models import QuarantinedRow
from app.pii import mask_sample_rows_for_llm, mask_text_pii
from app.services.ingestion import ingest_manual_upload, normalize_batch_transactions
from app.services.schema_agent import infer_batch_schema


def test_csv_dedup_and_quarantine(db_session):
    csv_bytes = (
        "gateway_id,rrn,amount_cents,auth_time,card_pan,status\n"
        "GW1,635800000001,10000,2026-12-23T10:00:00Z,4111111111111111,APPROVED\n"
        "GW2,BAD_EXTRA,1,2,3,4,5,6,7\n"
    ).encode("utf-8")

    b1 = ingest_manual_upload(db_session, feed_type="gateway", filename="gw.csv", raw_bytes=csv_bytes)
    assert b1.status == "UPLOADED"
    assert b1.row_count_valid == 1
    assert b1.row_count_quarantined == 1
    assert db_session.query(QuarantinedRow).filter_by(batch_id=b1.id).count() == 1

    # Exact duplicate blocked via sha256
    b2 = ingest_manual_upload(db_session, feed_type="gateway", filename="gw_copy.csv", raw_bytes=csv_bytes)
    assert b2.status == "DUPLICATE_BLOCKED"
    assert b2.is_duplicate is True
    assert b2.duplicate_of_batch_id == b1.id


def test_mt940_and_xml_parsing(db_session):
    mt940_bytes = (
        ":20:REF123\n"
        ":60F:C261223INR0,00\n"
        ":61:261223C100,00NTRFSTL0001\n"
        ":86:/ORDP/CARD_POS/REF 635800000001/TEST\n"
    ).encode("utf-8")
    b_sta = ingest_manual_upload(db_session, feed_type="settlement", filename="stmt.sta", raw_bytes=mt940_bytes)
    assert b_sta.file_format == "sta"
    assert b_sta.row_count_valid == 1

    b_sta = infer_batch_schema(db_session, batch=b_sta)
    prop = b_sta.proposed_mapping_json
    assert prop["rrn_extraction_regex"] is not None

    b_sta = normalize_batch_transactions(
        db_session,
        batch=b_sta,
        column_mapping=prop["column_mapping"],
        amount_unit="major",
        rrn_extraction_regex=prop["rrn_extraction_regex"],
        rrn_source_column=prop["rrn_source_column"],
    )
    assert b_sta.status == "NORMALIZED"
    assert b_sta.canonical_transactions[0].rrn == "635800000001"
    assert b_sta.canonical_transactions[0].rrn_source == "REGEX_NARRATIVE"

    xml_bytes = (
        b"<Document><Ntry><Amt Ccy='INR'>250.50</Amt><ValDt>2026-12-23</ValDt>"
        b"<AddtlInfo>SETTLE RRN 635800000002</AddtlInfo></Ntry></Document>"
    )
    b_xml = ingest_manual_upload(db_session, feed_type="settlement", filename="camt053.xml", raw_bytes=xml_bytes)
    assert b_xml.file_format == "xml"
    assert b_xml.row_count_valid == 1


def test_pii_masking_before_llm():
    raw = "Card 4111111111111111 acct 12345678901234 mail alice@bank.test RRN 635800000099"
    masked = mask_text_pii(raw, preserve_rrn=True)
    assert "4111111111111111" not in masked
    assert "alice@bank.test" not in masked
    assert "12345678901234" not in masked

    rows = [{"card_pan": "4111111111111111", "narrative": raw} for _ in range(8)]
    safe_rows = mask_sample_rows_for_llm(rows, max_rows=5)
    assert len(safe_rows) == 5
    assert "4111111111111111" not in str(safe_rows)
