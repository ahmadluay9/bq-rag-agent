# Kemenkum SOP Hybrid RAG Agent

An Enterprise **Hybrid RAG + Strict Metadata Filtering + Deterministic ADK Workflow** agent for Standard Operating Procedure (SOP) documents of the Ministry of Law of the Republic of Indonesia (*Kementerian Hukum / Kemenkum*), built with **Google ADK (`google-adk`)**, **Google BigQuery**, **Gemini Decision 2**, **MLflow**, and deployed to **Google Cloud Agent Runtime**.

## Key Features

- **BigQuery-Native Hybrid RAG:** Combines lexical search (`SEARCH` + `SEARCH INDEX`) for SOP codes, application names, forms, regulations, and SLAs with semantic vector search (`VECTOR_SEARCH` over `gemini-embedding-001` embeddings with exact brute-force fallback for small datasets) fused via **Reciprocal Rank Fusion (RRF)**.
- **Strict Hierarchical Metadata Filtering:** Filters by `kanwil`, `unit_kerja` (Divisi / Bagian / UPT), and active `status` (`Berlaku`) to prevent cross-region procedure contamination.
- **Deterministic ADK Graph Workflow:**
  ```text
  START
    └─► extract_scope (LlmAgent, gemini-3.5-flash-lite, output_schema=ScopeExtraction)
          └─► guardrail_and_route (async hard guardrail + GeminiDecisionsClassifier)
                ├── out_of_scope ─► out_of_scope_response
                ├── clarify      ─► clarify_response (calls list_filter_options)
                └── retrieve     ─► retrieve_sop_node (search_sop + get_sop_by_id)
                                      ├── not_found  ─► not_found_response
                                      └── synthesize ─► synthesize_answer ─► verify_grounding_node
  ```
- **Calibrated Guardrails (`google.adk.labs.classifiers`):** Uses `GeminiDecisionsClassifier` (`gemini-decision-2`, **0 output tokens**) to evaluate `is_out_of_scope`, `has_kanwil_or_unit`, and `reset_scope` in a single prefill pass.
- **Session State Persistence:** Remembers active `kanwil` and `unit_kerja` across turns via ADK session state (`state_delta`).
- **Observability:** Exports ADK, LLM, and tool spans to **MLflow** via OTLP/HTTP (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`).
- **Citation & Grounding Guarantees:** Every SOP answer cites **Judul SOP**, **Nomor SOP**, **Kanwil**, **Unit Kerja**, and **source URL**. Actors extracted from PDF headers are listed separately (`Daftar Pelaksana`) so the LLM never guesses per-step ownership.
- **Production Deployment:** Deployed to **Google Cloud Agent Runtime** (`agent_runtime`) via `agents-cli` and auto-registered in **Agent Registry**.

## Architecture

### Full End-to-End Pipeline

```mermaid
flowchart TB
    subgraph ING["1. Ingestion & Indexing (ingestion/)"]
        SRC["sop.kemenkum.go.id<br/>(or local data/raw/)"]
        CRAWL["crawler.py<br/>Polite 10-SOP Crawler<br/>(1 per Kanwil + Unit Kerja)"]
        CHUNK["chunker.py<br/>Structure-Aware PDF Extractor<br/>& Chunker"]
        EMB["pipeline.py<br/>Batch Embeddings<br/>gemini-embedding-001 (us-central1)<br/>+ HttpRetryOptions"]
        SRC --> CRAWL --> CHUNK --> EMB
    end

    subgraph BQ["2. BigQuery Storage & Hybrid Search (sql/, retrieval/)"]
        TBL[("kemenkum_sop_rag.sop_chunks<br/>CLUSTER BY kanwil, unit_kerja, status<br/>Idempotent Staging + MERGE")]
        LEX["SEARCH + SEARCH INDEX<br/>(SOP codes, apps, forms, SLAs)"]
        VEC["VECTOR_SEARCH<br/>(exact fallback for small datasets)"]
        RRF["Reciprocal Rank Fusion (RRF)<br/>+ Strict Metadata Filtering"]
        EMB --> TBL
        TBL --> LEX
        TBL --> VEC
        LEX --> RRF
        VEC --> RRF
    end

    subgraph RT["3. Google Cloud Agent Runtime (app/)"]
        AR["ADK FastAPI / A2A Server<br/>(AGENT_IDENTITY + Least-Privilege BQ IAM)"]
        WF["Deterministic ADK Graph Workflow<br/>gemini-3.5-flash-lite + gemini-decision-2"]
        REG["Agent Registry<br/>(auto-registered on deploy)"]
        AR --> WF
        AR -.-> REG
    end

    subgraph OPS["4. Evaluation & Observability"]
        EVAL["Vertex AI Evaluation Service<br/>(agents-cli eval, gemini-4-hydrogen judge)<br/>6/6 cases PASS (1.00)"]
        MLF["MLflow Server<br/>OTLP/HTTP Traces & Spans"]
    end

    subgraph CLIENTS["5. Users & UI"]
        ST["streamlit_app.py (Optional)<br/>Cascading Kanwil & Unit Kerja Filters"]
        CLI["agents-cli run / API Clients"]
    end

    RRF <-->|"Parameterized SQL<br/>(maximum_bytes_billed)"| WF
    ST -->|"POST /sessions + /run_sse<br/>(ADC / Bearer Token)"| AR
    CLI --> AR
    WF -->|"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"| MLF
    EVAL -.->|"Pre-deploy gate"| WF
```

### Deterministic ADK Agent Workflow

```mermaid
flowchart TD
    START(["START (User Query + Session State)"])
    EXT["extract_scope<br/>(LlmAgent: gemini-3.5-flash-lite)<br/>output_schema=ScopeExtraction"]
    GRD{"guardrail_and_route<br/>(GeminiDecisionsClassifier: gemini-decision-2,<br/>0 output tokens + active state_delta)"}
    OOS["out_of_scope_response<br/>(Decline politely, no hallucination)"]
    CLR["clarify_response<br/>(Calls list_filter_options;<br/>asks for Kanwil / Unit Kerja)"]
    RET["retrieve_sop_node<br/>(Emits ADK tool trace events:<br/>search_sop + get_sop_by_id)"]
    CHK{"Documents<br/>found?"}
    NF["not_found_response<br/>(Explicitly state not found)"]
    SYN["synthesize_answer<br/>(LlmAgent: gemini-3.5-flash-lite)<br/>Bahasa Indonesia + Daftar Pelaksana<br/>+ Citations & Source URL"]
    VER["verify_grounding_node<br/>(GeminiDecisionsClassifier: gemini-decision-2,<br/>0 output tokens)"]
    END(["END (Grounded Response + Updated state_delta)"])

    START --> EXT --> GRD
    GRD -->|"is_out_of_scope = true"| OOS --> END
    GRD -->|"missing kanwil/unit_kerja<br/>(or reset_scope = true)"| CLR --> END
    GRD -->|"scope valid / compare_targets"| RET --> CHK
    CHK -->|"not_found"| NF --> END
    CHK -->|"synthesize"| SYN --> VER --> END
```

## Project Structure

```text
bq-rag-agent/
├── app/
│   ├── agent.py                # ADK graph Workflow, nodes, guardrails, and citations
│   ├── decision_guardrail.py   # GeminiDecisionsClassifier (gemini-decision-2) guardrail
│   ├── tools.py                # Focused tools & session state helpers
│   ├── fast_api_app.py         # FastAPI + A2A + reasoning engine routes
│   └── app_utils/              # Template serving/session utilities
├── ingestion/
│   ├── crawler.py              # Polite 10-document crawler for sop.kemenkum.go.id
│   ├── chunker.py              # Structure/heading-aware PDF extractor & chunker
│   └── pipeline.py             # Batch embedding (gemini-embedding-001) + BigQuery MERGE
├── retrieval/
│   └── hybrid.py               # Parameterized SEARCH + VECTOR_SEARCH + RRF
├── sql/
│   ├── schema.sql              # BigQuery table DDL, SEARCH INDEX, & VECTOR INDEX notes
│   └── hybrid_search.sql       # Parameterized Hybrid RAG SQL template
├── eval/
│   ├── dataset.json            # 6 evaluation scenarios (single-unit, procedural, UPT, ambiguous, exact, OOS)
│   └── eval_config.yaml        # Vertex Eval config (publishers/google/models/gemini-4-hydrogen judge)
├── tests/
│   └── unit/                   # Unit tests for retrieval, chunking, session state & guardrails
├── scripts/
│   ├── cleanup_gcp.ps1         # 8-step safe cleanup script (PowerShell, BigQuery REST API)
│   ├── cleanup_gcp.sh          # 8-step safe cleanup script (Git Bash / Linux / macOS)
│   ├── run_e2e.sh              # End-to-end runner (ingest, test, eval, deploy + auto .env/IAM)
│   └── setup_sync_and_alerts.sh # Idempotent Cloud Run Job, Scheduler & Monitoring alerts setup
├── infra/
│   └── alert_policy.json       # Cloud Monitoring alert policy (job failure + circuit breaker)
├── streamlit_app.py            # Streamlit UI with Kanwil & Unit Kerja filters calling Agent Runtime
├── data/raw/                   # Downloaded PDFs & local manifest (gitignored)
├── .env.example                # Safe environment variable template
├── Dockerfile                  # Python 3.12-slim container image
├── agents-cli-manifest.yaml    # Agent Runtime manifest (framework: google-adk)
└── GEMINI.md                   # Project guidelines & operational rules
```

## Setup

### 1. Prerequisites
- Python `>=3.12` (managed with [`uv`](https://docs.astral.sh/uv/))
- Google Cloud CLI (`gcloud`) with Application Default Credentials (`gcloud auth application-default login`)
- `agents-cli` (`uv tool install google-agents-cli`)

### 2. Configure Environment
Copy `.env.example` to `.env` (never commit `.env`):

```powershell
Copy-Item .env.example .env
```

Key environment variables:
```env
GOOGLE_GENAI_USE_VERTEXAI=TRUE
GOOGLE_CLOUD_PROJECT=your-gcp-project-id
GOOGLE_CLOUD_LOCATION=global
EMBEDDING_LOCATION=us-central1
BIGQUERY_DATASET=kemenkum_sop_rag
BIGQUERY_LOCATION=asia-southeast2
BIGQUERY_TABLE_CHUNKS=sop_chunks

MLFLOW_TRACKING_URI=https://your-mlflow-server-url/
MLFLOW_EXPERIMENT_NAME=kemenkum-sop-rag
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://your-mlflow-server-url/v1/traces
```

> **Region note:** `gemini-3.5-flash-lite` and `gemini-decision-2` run on `global`, while `gemini-embedding-001` requires a regional endpoint such as `us-central1`.

### 3. Install Dependencies
```powershell
uv sync
```

## Ingestion & Indexing (10-Document Scope)

The crawler politely downloads **10 active SOP documents** (1 unique `(kanwil, unit_kerja)` pair each, prioritizing the evaluation scenarios), chunks them preserving procedural structure, batch-embeds with `gemini-embedding-001` (`HttpRetryOptions`), and merges idempotently into BigQuery:

```powershell
uv run python -m ingestion.pipeline --max-docs 10
```

To re-run offline from already-downloaded files in `data/raw/`:
```powershell
uv run python -m ingestion.pipeline --local-only --skip-schema
```

## Testing & Evaluation

### Unit Tests
```powershell
uv run pytest tests/unit -v
```

### Local Smoke Run
```powershell
agents-cli run "Bagaimana prosedur Penggunaan Aplikasi Peminjaman Ruangan di Kanwil Kalimantan Barat pada Bagian Tata Usaha dan Umum?"
```

### Evaluation Suite (`agents-cli eval`)
```powershell
agents-cli eval generate --dataset eval/dataset.json
agents-cli eval grade --traces artifacts/traces/<latest>.json --config eval/eval_config.yaml --region global --metrics final_response_quality,kemenkum_sop_claims --qps 2
```

Latest verified results (all 6/6 cases valid, 0 errors):
- `final_response_quality_v3`: **1.0000** (`stdev=0.0000`, `pass_rate=1.0000`)
- `kemenkum_sop_claims`: **1.0000** (`stdev=0.0000`, `pass_rate=1.0000`)

## Deployment (Agent Runtime & Agent Registry)

```powershell
# Preview deployment without modifying cloud resources
agents-cli deploy --dry-run --project <PROJECT_ID>

# Deploy to Agent Runtime (auto-registers in Agent Registry)
agents-cli deploy --project <PROJECT_ID>

# Verify deployed endpoint
agents-cli run --url <BASE_URL> --mode adk "Bagaimana prosedur peminjaman ruangan?"
```

## Streamlit UI (`streamlit_app.py`)

A local web UI with cascading **Kanwil** and **Unit Kerja** dropdown filters that calls the deployed Agent Runtime endpoint (`/apps/{app_name}/users/{user_id}/sessions` + `/run_sse`) using Google ADC (or `AGENT_RUNTIME_BEARER_TOKEN`):

```powershell
uv sync --extra ui
uv run streamlit run streamlit_app.py
```

Set `AGENT_RUNTIME_URL` in `.env` to point at your deployed engine (`.../reasoningEngines/<ENGINE_ID>/api`). Leave either dropdown on **Otomatis** to test the clarification guardrail.

## Production Sync, Lifecycle & Alerting

For ongoing production operations when new SOP documents arrive irregularly:

- **Audit Table (`ingestion_runs`):** Defined in [sql/schema.sql](sql/schema.sql) to log `run_id`, counts (`docs_checked`, `docs_new_or_updated`, `docs_deprecated`, `chunks_merged`), circuit breaker status, and errors.
- **Lifecycle Soft-Delete & Circuit Breaker:** Run with `--sync-lifecycle` to mark removed SOPs as `Tidak Berlaku` (parameterized `UPDATE`). If crawled count drops to `0` or below `--min-crawl-ratio` (default `0.5`), the circuit breaker aborts soft-deletion and logs `SKIPPED_CIRCUIT_BREAKER`.
- **Optional Multimodal PDF Fallback:** Set `ENABLE_GEMINI_PDF_OCR=true` to use `gemini-4-hydrogen` extraction when `pypdf` detects scanned/image-only PDFs.
- **Workflow Guardrails & Compare Mode:**
  - `compare_targets` in `extract_scope` enables deterministic multi-SOP comparison across 2+ Kanwil/Unit Kerja scopes.
  - `verify_grounding_node` checks synthesized answers against retrieved source context using `GeminiDecisionsClassifier` (`gemini-decision-2`, 0 output tokens).
- **End-to-End Automation (`scripts/run_e2e.sh`):** Runs `uv sync --extra ui`, ingestion, unit tests, `agents-cli eval`, and `agents-cli deploy` (dry-run by default). When `--deploy` is confirmed, it automatically updates `AGENT_RUNTIME_URL` in `.env` from `deployment_metadata.json` and grants `roles/bigquery.jobUser` + `roles/bigquery.dataViewer` (`--condition=None`) to the new engine's effective Agent Identity.
  ```bash
  ./scripts/run_e2e.sh --dry-run
  ./scripts/run_e2e.sh --deploy --setup-alerts --alert-email you@example.com
  ```
- **Cloud Run Job + Cloud Scheduler + Cloud Monitoring Alerts:**
  `scripts/setup_sync_and_alerts.sh` is idempotent (skips existing service account, updates existing scheduler) and uses `--condition=None` on IAM bindings. `--image` defaults to `${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO:-kemenkum-sop}/kemenkum-sop-sync:latest` (override via `--image` or `SYNC_IMAGE_URI`):
  ```bash
  # Preview commands without modifying GCP (uses default Artifact Registry IMAGE_URI)
  ./scripts/setup_sync_and_alerts.sh --project-id <PROJECT_ID> --alert-email you@example.com --dry-run

  # Provision Cloud Run Job, weekly Cloud Scheduler, email channel, and alert policy (infra/alert_policy.json)
  ./scripts/setup_sync_and_alerts.sh --project-id <PROJECT_ID> --alert-email you@example.com
  ```

## Cleanup (Avoid Ongoing Billing)

To safely delete all 8 GCP & local resource groups created for this project — Agent Runtime, Agent Registry, Cloud Scheduler (`kemenkum-sop-sync-weekly`), Cloud Run Job (`kemenkum-sop-sync`), Cloud Monitoring policy/channel & `kemenkum-sop-sync-sa`, Artifact Registry repo (`kemenkum-sop`), BigQuery dataset (via REST API), and local `deployment_metadata.json` — run with `-DryRun` / `--dry-run` first:

```powershell
# PowerShell
./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID> -DryRun
./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID>
```

```bash
# Git Bash / Linux / macOS
./scripts/cleanup_gcp.sh --project-id <PROJECT_ID> --dry-run
./scripts/cleanup_gcp.sh --project-id <PROJECT_ID>
```
