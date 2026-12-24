# Recon AI — 4-Way Bank Reconciliation Platform (POC)

A runnable Proof of Concept for **AI-Powered 4-Way Bank Reconciliation** built with **Python, FastAPI, PostgreSQL (Docker Compose), an OpenAI-compatible Groq LLM client, and a lightweight browser dashboard**.

> **Scope Guarantee:** All data enters strictly via **manual file upload** (`POST /api/uploads/{feed_type}` or the UI). No Kafka, Airflow, cron scrapers, S3 watchers, or streaming consumers are included.
> **Core Principle:** *Deterministic Core, Agentic Edges* — 4-way joins, tolerance/fee math, deduplication, quarantine, and clustering are 100% auditable SQL/Python driven by [`contracts/recon_schemas.json`](contracts/recon_schemas.json).

---

## Repository Structure

```text
├── contracts/recon_schemas.json        # Single-source-of-truth contract (statuses, reason codes, rule bounds)
├── docker-compose.yml                  # PostgreSQL 16 + FastAPI app
├── .env.example                        # Database & Groq configuration template
├── docs/ARCHITECTURE_1CR.md            # Part 1: 1 Crore+/day production architecture, HITL, LLMOps & evals
├── scripts/generate_sample_data.py     # Deterministic 4-way feed generator + ground_truth.json
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py                     # FastAPI entrypoint + UI static/template mounting
│   │   ├── config.py                   # Pydantic settings
│   │   ├── contract.py                 # Runtime loader for contracts/recon_schemas.json
│   │   ├── db.py                       # SQLAlchemy 2.0 engine (PostgreSQL or SQLite local/test)
│   │   ├── models.py                   # Upload, quarantine, canonical, rules, runs, results, clusters, audit
│   │   ├── schemas.py                  # Pydantic validation & contract bounds enforcement
│   │   ├── pii.py                      # PAN / account / email masking before LLM calls
│   │   ├── llm_client.py               # OpenAI-compatible Groq client + retry/backoff + fallback
│   │   ├── services/
│   │   │   ├── ingestion.py            # CSV, XLSX, Parquet, TXT, MT940, XML + sha256 dedup + quarantine
│   │   │   ├── schema_agent.py         # PII-masked column mapper + regex RRN detector
│   │   │   ├── rule_engine.py          # NL-to-rule parser + clamping + maker-checker approval
│   │   │   ├── matcher_4way.py         # 4-pass deterministic matcher + unmatch reason classifier
│   │   │   ├── investigation_agent.py  # Deterministic clustering + 1 Groq call/cluster RCA
│   │   │   └── audit.py                # Immutable audit trail helper
│   │   └── api/routes.py               # REST API endpoints
│   └── tests/                          # pytest unit & end-to-end integration tests
└── ui/                                 # Zero-build Jinja2 + vanilla JS FinTech workbench
```

> **Note on `contracts/recon_schemas.json`:** Because the placeholder `<PASTE THE JSON ABOVE HERE>` in the prompt did not include an external file payload, a complete canonical schema contract aligned with every required feed, status (`MATCH`, `PARTIAL_MATCH`, `UNMATCH`), reason code, and rule bound was authored in `contracts/recon_schemas.json`. You can replace it if you maintain a separate copy.

---

## Quick Start (Docker Compose — PostgreSQL + FastAPI)

1. **Configure environment:**
   ```bash
   cp .env.example .env
   # Optionally add GROQ_API_KEY to enable live Groq inference.
   # If left blank, the POC automatically runs in deterministic fallback mode.
   ```
2. **Start PostgreSQL and FastAPI:**
   ```bash
   docker compose up --build
   ```
3. **Open the dashboard & OpenAPI docs:**
   - Dashboard UI: http://localhost:8000/
   - Interactive OpenAPI Docs: http://localhost:8000/docs
   - Health check: http://localhost:8000/health

---

## Local Development Without Docker (SQLite)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -r backend/requirements.txt

# Generate sample 4-way dataset (6,000 base transactions + ground_truth.json)
python scripts/generate_sample_data.py --count 6000 --seed 42 --out data/sample

# Run the FastAPI server (defaults to SQLite at ./data/recon_ai.db)
cd backend
uvicorn app.main:app --reload --port 8000
```

---

## Groq Environment Configuration

```env
GROQ_API_KEY=gsk_...
GROQ_BASE_URL=https://api.groq.com/openai/v1
GROQ_MODEL=openai/gpt-oss-120b
GROQ_TIMEOUT_SECONDS=30
GROQ_MAX_RETRIES=2
```

- Uses the official `openai` Python SDK configured with `base_url=GROQ_BASE_URL`.
- Masks card PANs, account numbers, and emails **before** calling Groq.
- Parses structured JSON (`response_format={"type": "json_object"}`), retries with exponential backoff, and falls back deterministically whenever `GROQ_API_KEY` is unset or Groq is unavailable.

---

## End-to-End Manual Demo Flow

1. **Generate sample data** (writes `gateway_feed.csv`, `core_banking_feed.xlsx`, `gl_erp_feed.csv`, `settlement_statement.csv`, `settlement_sample.sta`, and `ground_truth.json` into `data/sample/`):
   ```bash
   python scripts/generate_sample_data.py --count 6000 --seed 42 --out data/sample
   ```
2. **Tab 1 — Uploads & Schema:**
   - Upload `gateway_feed.csv` (`gateway`), `core_banking_feed.xlsx` (`core_banking`), `gl_erp_feed.csv` (`gl_erp`), and `settlement_statement.csv` (or `settlement_sample.sta` for MT940 demo) (`settlement`).
   - Observe the **2 intentionally corrupted gateway rows** quarantined in `quarantined_rows`.
   - Re-upload `gateway_feed.csv` to verify **SHA-256 duplicate blocking** (`DUPLICATE_BLOCKED`).
   - Click **Infer Schema** on each batch (note `amount_unit: "minor"` detected for gateway and embedded 12-digit RRN regex detected for settlement narratives), then **Confirm & Normalize Rows**.
3. **Tab 2 — NL Rules:**
   - Submit an English rule such as *"Allow a 1-day timing difference around midnight and up to 1.5% card processing fee variance"* (creates `PENDING_APPROVAL`).
   - Try approving with the same maker ID (blocked with HTTP `403`), then approve with a different checker ID to promote to `ACTIVE`.
4. **Tab 3 — 4-Way Match:**
   - Click **Execute 4-Way Engine**. Inspect breakdown by status (`MATCH`, `PARTIAL_MATCH`, `UNMATCH`), pass (`PASS_1_EXACT` → `PASS_4_UNMATCHED`), and reason codes (`DROPPED_BATCH`, `FEE_VARIANCE_EXCEEDED`, `REVERSAL_OR_CHARGEBACK`, `DUPLICATE_ENTRY`, `MISSING_IN_SETTLEMENT`, `TIMING_CUTOFF_EXCEEDED`).
5. **Tab 4 — Cluster RCA:**
   - Click **Investigate Clusters** to deterministically cluster all exceptions and invoke Groq **exactly once per cluster** for grounded root-cause hypotheses, financial exposure, recommended actions, and masked evidence references.
6. **Tab 5 — Audit Log:**
   - Inspect the immutable audit trail across every step.

---

## Running Tests

```bash
pytest backend/tests -v
```

Covers:
- Multi-format ingestion (CSV, MT940, XML), SHA-256 duplicate blocking, corrupted row quarantine, and PII masking.
- Contract Pydantic bounds enforcement, NL rule clamping, maker-checker approval/rejection, and self-approval blocking.
- 4-way reconciliation Passes 1–4 (minor units, embedded RRN regex, fee tolerance, midnight cutoff, dropped batch, reversal detection).
- Deterministic exception clustering guaranteeing **strictly 1 LLM call per cluster**.
- Full end-to-end FastAPI integration flow.

---

## Key Design Trade-Offs

- **SQLAlchemy dialect-agnostic models (no Postgres-only `ARRAY`/`JSONB`):** Enables seamless PostgreSQL deployment in Docker Compose while allowing zero-infrastructure SQLite testing locally.
- **Zero-build UI (Jinja2 + vanilla JS):** Keeps the POC fast to launch, accessible, and offline-friendly with zero Node/Vite toolchain friction.
- **Deterministic fallback built-in:** Allows interview panels to demo the entire pipeline immediately without provisioning API keys, while flipping to live Groq with a single `GROQ_API_KEY` env var.
- **Single-node bulk inserts in POC:** Fast for 5k–25k rows; [`docs/ARCHITECTURE_1CR.md`](docs/ARCHITECTURE_1CR.md) details the partitioned lakehouse + Spark/Trino evolution for 1 Cr+/day.
