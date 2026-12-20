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
                                      └── synthesize ─► synthesize_answer (gemini-3.5-flash-lite)
  ```
- **Calibrated Guardrails (`google.adk.labs.classifiers`):** Uses `GeminiDecisionsClassifier` (`gemini-decision-2`, **0 output tokens**) to evaluate `is_out_of_scope`, `has_kanwil_or_unit`, and `reset_scope` in a single prefill pass.
- **Session State Persistence:** Remembers active `kanwil` and `unit_kerja` across turns via ADK session state (`state_delta`).
- **Observability:** Exports ADK, LLM, and tool spans to **MLflow** via OTLP/HTTP (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`).
- **Citation & Grounding Guarantees:** Every SOP answer cites **Judul SOP**, **Nomor SOP**, **Kanwil**, **Unit Kerja**, and **source URL**. Actors extracted from PDF headers are listed separately (`Daftar Pelaksana`) so the LLM never guesses per-step ownership.
- **Production Deployment:** Deployed to **Google Cloud Agent Runtime** (`agent_runtime`) via `agents-cli` and auto-registered in **Agent Registry**.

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
│   ├── cleanup_gcp.ps1         # Safe cleanup script (PowerShell)
│   └── cleanup_gcp.sh          # Safe cleanup script (Git Bash / Linux / macOS)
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

## Cleanup (Avoid Ongoing Billing)

To safely delete all GCP resources created for this project (supports `-DryRun` first):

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
