# Recon AI — Production Architecture Design (1 Crore+ Daily Transactions)

> **Design Principle:** *Deterministic Core, Agentic Edges.*
> Financial joins, tolerance math, fee deductions, deduplication, and audit trails are 100% deterministic SQL/Spark/Python. LLMs are strictly confined to bounded, PII-masked edge workflows: schema discovery, natural-language policy translation, and **one-call-per-cluster** root-cause analysis.

---

## 1. End-to-End System Architecture

At **1 Cr+ (10M+) daily transactions across 4 feeds** (~40M raw rows/day, ~15–25 GB/day compressed), the POC's single-node FastAPI + PostgreSQL ingestion transitions to a partitioned lakehouse + distributed compute architecture while preserving the exact same static contract (`contracts/recon_schemas.json`):

```mermaid
flowchart LR
    subgraph Sources["4 Banking Feeds (T+0 / T+1)"]
        GW["Payment Gateway / Card Switch"]
        CB["Core Banking Subledger"]
        GL["GL / ERP Journals"]
        ST["Clearing & Settlement (MT940 / ISO 20022)"]
    end

    subgraph Ingest["Ingestion & Governance Plane"]
        OBJ["Encrypted Object Store (Raw Landing Zone)"]
        DEDUP["SHA-256 Registry & Quarantine Table"]
        SCHEMA["AI Schema Agent (Headers + <=5 Masked Rows)"]
    end

    subgraph Lake["Lakehouse / Partitioned Store"]
        BRONZE["Bronze: Raw Immutable Parquets"]
        SILVER["Silver: Canonical Transactions (Partitioned by value_date, channel)"]
        GOLD["Gold: Recon Results & Exception Clusters"]
    end

    subgraph Core["Deterministic 4-Way Engine"]
        RULES["Rule Registry (Maker-Checker ACTIVE)"]
        MATCH["Distributed Multi-Pass Matcher (Spark / Trino / Partitioned PG)"]
    end

    subgraph Agents["Bounded Agentic Plane (Groq / Hosted LLM)"]
        NL["NL-to-Rule Translator (Pydantic Clamped)"]
        CLUST["Deterministic Clusterer"]
        RCA["Investigation Agent (1 Call / Cluster)"]
    end

    UI["Operations Workbench & Audit Console"]

    Sources --> OBJ --> DEDUP --> BRONZE
    BRONZE --> SCHEMA --> SILVER
    SILVER --> MATCH
    RULES --> MATCH
    MATCH --> GOLD
    GOLD --> CLUST --> RCA --> UI
    NL --> RULES
    UI --> NL
```

### Key Architectural Choices at 1 Cr+/Day
- **Zero Row-by-Row LLM Processing:** Even a 1% exception rate on 10M transactions equals 100,000 exception rows. Calling an LLM per row would cost 100,000 calls/day and blow latency SLAs. Deterministic clustering collapses 100,000 exceptions into ~20–80 systemic clusters (e.g., 1 dropped ERP batch = 15,000 rows → **1 LLM call**).
- **Storage Partitioning:** Partition `canonical_transactions` and `recon_results` by `(value_date, feed_type)` with Bloom/Z-order indexing on `rrn` and `batch_ref`. Keep hot 90-day settlement windows in PostgreSQL/AlloyDB or Iceberg; archive 7-year regulatory history in immutable WORM object storage.
- **Idempotency & Replay:** Every file carries a `file_sha256` fingerprint; every canonical row carries a `record_hash`. Re-running a settlement cycle with a newly approved `rule_revision_id` creates a new `recon_run_id` without mutating historical results.

---

## 2. Matching Engine (4-Pass Deterministic Pipeline)

The matching engine executes strictly deterministic, SQL/DataFrame set-based passes driven by the active `RuleConfig` contract:

| Pass | Strategy | Criteria | Output Status |
| :--- | :--- | :--- | :--- |
| **Pass 1** | Exact 4-Way Join | Same `rrn` + `currency` across all 4 feeds, `|Δamount| <= 0.01`, `Δtime <= 24h`, no reversals/duplicates. | `MATCH` (`PASS_1_EXACT`) |
| **Pass 2** | Tolerance & Cutoff Join | All 4 feeds present, same currency, fee variance `<= fee_variance_pct` or `|Δamount| <= absolute_amount_tolerance`, timing within `timing_window_days` + `midnight_grace_minutes` across `midnight_cutoff_hour_utc`. | `MATCH` (`PASS_2_TOLERANCE`) |
| **Pass 3** | Batch & Reversal Netting | Many-to-one GL `batch_ref` sum aggregation matching gateway batch total within tolerance; explicit reversal/chargeback leg pairing. | `MATCH` (balanced batch) or `PARTIAL_MATCH`/`UNMATCH` (`REVERSAL_OR_CHARGEBACK`) |
| **Pass 4** | Deterministic Classifier | Assigns contract-locked `unmatch_reason_codes` (`DROPPED_BATCH`, `MISSING_IN_*`, `FEE_VARIANCE_EXCEEDED`, `TIMING_CUTOFF_EXCEEDED`, `DUPLICATE_ENTRY`, `CURRENCY_MISMATCH`, `INVALID_OR_MISSING_RRN`, `UNMAPPED_BRANCH_OR_ACCOUNT`). | `PARTIAL_MATCH` or `UNMATCH` |

### Scaling to 10M+ Rows per Day
- **Broadcast/Sort-Merge Joins on `rrn`:** Hash-partition all 4 feeds by `hash(rrn) % 256` so each executor processes a disjoint slice of ~40k RRNs completely in memory.
- **Midnight Cutoff Boundary Handling:** Extend each daily run's lookup window with a ±1 day spillover partition from `canonical_transactions` (`T-1` and `T+1`) so T+1 settlements never generate false `MISSING_IN_SETTLEMENT` alerts.
- **SLA Target:** 10M × 4 rows processed in <12 minutes on a 16-node Spark/DuckDB/Trino cluster; zero floating-point rounding drift using `DECIMAL(18, 4)`.

---

## 3. Scalable Agentic Investigation

1. **Deterministic Pre-Clustering:** Group non-`MATCH` rows by `(unmatch_reason_code, feed_gap, variance_bucket, time_window)`.
2. **Evidence Packing:** Compute aggregate statistics strictly in SQL/Python: `record_count`, `total_financial_impact`, `avg_variance_pct`, `max_timing_diff_hours`, dominant channel, affected `batch_ref`s, and ≤8 **anonymized** sample references (`6358XXXX0012`).
3. **1 Call per Cluster:** Dispatch bounded async worker pool (concurrency capped at provider TPM/RPM limits) calling Groq's OpenAI-compatible API with `response_format={"type": "json_object"}`.
4. **Grounded Output Contract:** Validate every response through Pydantic (`InvestigationReport`: `root_cause_hypothesis`, `confidence`, `financial_impact`, `recommended_actions`, `evidence_refs`). Reject hallucinated fields or unreferenced IDs.
5. **Deterministic Fallback:** If Groq times out or hits rate limits, fall back to contract-aligned templated RCA grounded in the exact computed metrics so Ops never loses visibility during an outage.

---

## 4. Guardrails, Security & Human-in-the-Loop (HITL)

| Layer | Control |
| :--- | :--- |
| **PII / PCI-DSS Masking** | Card PANs (`4111****1111`), account numbers, emails, and customer names are masked **before** any LLM request leaves the boundary. Raw PANs are never stored unmasked in prompts or logs. |
| **Prompt Injection Defense** | Unstructured payment narratives are truncated, sanitized, and passed strictly inside JSON data fields—never concatenated into system instructions. |
| **Schema & Rule Bounds** | `contracts/recon_schemas.json` enforces hard caps (e.g., `fee_variance_pct ∈ [0.0, 5.0]`, `timing_window_days ∈ [0, 7]`). LLM outputs outside bounds are clamped with explicit audit warnings. |
| **Maker-Checker (HITL)** | Schema proposals require explicit analyst confirmation (`POST /api/uploads/{id}/confirm-schema`). Rule revisions enter `PENDING_APPROVAL` and cannot become `ACTIVE` until a distinct checker (`approved_by != created_by`) approves. |
| **Immutable Audit Trail** | Every upload, duplicate block, schema proposal, normalization, rule change, approval/rejection, run execution, and RCA call is appended to `audit_logs` with actor, timestamp, and payload diff. |
| **Access Controls (Production)** | mTLS + OIDC/SSO RBAC separating `RECON_MAKER`, `RECON_CHECKER`, `OPS_ANALYST`, and `AUDITOR`; envelope encryption (KMS) at rest and TLS 1.3 in transit. |

---

## 5. LLMOps, Resilience & Evaluation

### Resilience & Cost Control
- **Model Routing:** Use fast, low-cost Groq-hosted models (`llama-3.3-70b-versatile` or smaller distilled models for schema mapping) behind an OpenAI-compatible adapter so swapping providers requires only env-var changes (`GROQ_BASE_URL`, `GROQ_MODEL`).
- **Retry / Backoff / Circuit Breaker:** Bounded retries with exponential backoff on HTTP 429/5xx, strict per-call timeout (`GROQ_TIMEOUT_SECONDS=30`), and automatic fallback to deterministic heuristics when a circuit opens.
- **Caching:** Cache schema mapping proposals by `(feed_type, header_signature_sha256)` so repeat daily file layouts require **0 LLM calls**.

### Continuous Evaluation Framework
| Agent | Golden Dataset & Metric | Target |
| :--- | :--- | :--- |
| **Schema Agent** | 50+ historical banking feed layouts across CSV/XLSX/Parquet/MT940/XML — field mapping exact-match F1 & RRN regex recall | ≥ 97% F1, 100% no-hallucinated-columns |
| **NL Rule Engine** | 100 analyst prompts (including adversarial out-of-bounds requests like "allow 50% fee variance") — JSON validity, parameter accuracy, clamping rate | 100% bounds compliance, ≥ 95% intent accuracy |
| **Investigation Agent** | Synthetic `ground_truth.json` clusters + analyst blind scoring — groundedness (claims backed by `metrics_json`), owner/action relevance, zero PII leakage | 0 PII leaks, ≥ 90% groundedness |
| **4-Way Deterministic Core** | Regression suite against `ground_truth.json` — precision/recall per `unmatch_reason_code` | 100% exact determinism across reruns |

### Production Observability
Emit OpenTelemetry traces and Prometheus metrics: `recon_upload_quarantine_ratio`, `recon_run_duration_seconds`, `recon_match_rate_pct`, `recon_unmatched_exposure_inr`, `llm_request_latency_ms`, `llm_fallback_rate`, `llm_tokens_per_cluster`, and `rule_clamping_events_total`.
