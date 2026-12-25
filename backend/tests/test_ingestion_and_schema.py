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


def test_headerless_csv_single_numeric_and_value_inference(db_session):
    # Only 1 numeric column (1250.50); date, id, currency, channel must trigger headerless detection
    csv_bytes = (
        "GW001,2026-12-23T10:00:00Z,1250.50,INR,CARD_POS,635800000001\n"
        "GW002,2026-12-23T11:00:00Z,2400.00,INR,UPI,635800000002\n"
    ).encode("utf-8")

    b = ingest_manual_upload(db_session, feed_type="gateway", filename="no_header.csv", raw_bytes=csv_bytes)
    assert b.headers_json == ["col_1", "col_2", "col_3", "col_4", "col_5", "col_6"]
    assert b.row_count_valid == 2  # row 1 was NOT swallowed as header

    b = infer_batch_schema(db_session, batch=b)
    prop = b.proposed_mapping_json
    assert prop["headers_detected"] is False
    assert prop["needs_manual_verification"] is True
    cm = prop["column_mapping"]
    assert cm["external_txn_id"] == "col_1"
    assert cm["txn_timestamp"] == "col_2"
    assert cm["amount"] == "col_3"
    assert cm["currency"] == "col_4"
    assert cm["channel"] == "col_5"
    assert cm["rrn"] == "col_6"


def test_headerless_pipe_txt_and_xlsx(db_session):
    import io
    import pandas as pd

    txt_bytes = (
        "STL001|2026-12-23T12:00:00Z|999.50|INR|CLEARING/UPI/REF 635800000011\n"
        "STL002|2026-12-23T12:05:00Z|1200.00|INR|CLEARING/CARD_POS/REF 635800000012\n"
    ).encode("utf-8")
    b_txt = ingest_manual_upload(db_session, feed_type="settlement", filename="no_header.txt", raw_bytes=txt_bytes)
    assert b_txt.headers_json == ["col_1", "col_2", "col_3", "col_4", "col_5"]
    assert b_txt.row_count_valid == 2
    b_txt = infer_batch_schema(db_session, batch=b_txt)
    p_txt = b_txt.proposed_mapping_json
    assert p_txt["headers_detected"] is False
    assert p_txt["column_mapping"]["narrative"] == "col_5"
    assert p_txt["rrn_source_column"] == "col_5"
    assert p_txt["rrn_extraction_regex"] is not None

    # Headerless Excel XLSX
    df = pd.DataFrame([
        ["CB001", "635800000021", 500.25, "2026-12-23 14:00:00", "DR", "BR101"],
        ["CB002", "635800000022", 750.00, "2026-12-23 14:05:00", "CR", "BR102"],
    ])
    buf = io.BytesIO()
    df.to_excel(buf, index=False, header=False)
    b_xlsx = ingest_manual_upload(db_session, feed_type="core_banking", filename="no_header.xlsx", raw_bytes=buf.getvalue())
    assert b_xlsx.headers_json == ["col_1", "col_2", "col_3", "col_4", "col_5", "col_6"]
    assert b_xlsx.row_count_valid == 2
    b_xlsx = infer_batch_schema(db_session, batch=b_xlsx)
    p_xlsx = b_xlsx.proposed_mapping_json
    assert p_xlsx["headers_detected"] is False
    assert p_xlsx["column_mapping"]["rrn"] == "col_2"
    assert p_xlsx["column_mapping"]["amount"] == "col_3"
    assert p_xlsx["column_mapping"]["direction"] == "col_5"


def test_schema_agent_sends_2_few_shot_examples_and_max_5_masked_rows(db_session):
    captured = {}

    class _SpyLLM:
        def call_json(self, _sys_prompt, user_payload, temperature=0.0):
            captured.update(user_payload)
            return {
                "column_mapping": {"external_txn_id": "col_1", "amount": "col_2", "txn_timestamp": "col_3"},
                "amount_unit": "major",
                "confidence": 0.78,
                "rationale": "Mapped from few-shot examples and value shapes.",
            }, "groq:spy"

    csv_bytes = "\n".join(
        f"GW{i:03d},{100 + i}.00,2026-12-23T10:0{i}:00Z,63580000000{i}"
        for i in range(8)
    ).encode("utf-8")
    b = ingest_manual_upload(db_session, feed_type="gateway", filename="many_rows_no_hdr.csv", raw_bytes=csv_bytes)
    b = infer_batch_schema(db_session, batch=b, llm_client=_SpyLLM())

    assert len(captured["few_shot_examples"]) == 2
    assert len(captured["masked_sample_rows"]) == 5
    assert captured["headers_detected"] is False
    # RRN shape preserved in synthetic col_4 without exposing full raw 12-digit number
    assert "635800000000" not in str(captured["masked_sample_rows"])
    assert "RRN_63XXXXXXXX00" in str(captured["masked_sample_rows"])
    assert b.proposed_mapping_json["needs_manual_verification"] is True

