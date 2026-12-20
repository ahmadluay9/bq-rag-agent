---
title: "Building a Deterministic Enterprise SOP RAG Agent with Antigravity, Google ADK, BigQuery, and Gemini Decision 2"
published: false
description: "An end-to-end engineering walkthrough of building, evaluating, observing, and deploying a Hybrid RAG agent for Indonesian Ministry of Law SOPs on Google Cloud Agent Runtime."
tags: googlecloud, ai, rag, python
---

# Building a Deterministic Enterprise SOP RAG Agent with Antigravity, Google ADK, BigQuery, and Gemini Decision 2

Enterprise document search gets tricky when **the same document title means different procedures depending on which regional office you work in**.

That is exactly the challenge behind the **Kemenkum SOP RAG Agent** — an AI assistant for Standard Operating Procedure (SOP) documents from the Ministry of Law of the Republic of Indonesia (*Kementerian Hukum / Kemenkum*, `sop.kemenkum.go.id`).

In this article, I walk through how I built, evaluated, observed, and deployed the entire system **end to end using Antigravity** — from project rules and BigQuery Hybrid RAG to migrating from a single ReAct agent to a **deterministic ADK graph `Workflow`** guarded by **`gemini-decision-2`**.

---

## The Problem: Why Plain RAG Fails for Government SOPs

Kemenkum operates across a strict hierarchy:

`Kementerian → Kanwil (Regional Office) → Divisi / Bagian / UPT (Technical Unit)`

Three real failure modes break naive vector-only RAG:

1. **Cross-region contamination:** Two offices can have identically titled SOPs with different approvers, SLAs, and forms.
2. **Incomplete procedural answers:** Top-k vector retrieval might return metadata and equipment chunks while missing the actual step-by-step table.
3. **Ambiguous queries:** A user asking *"Bagaimana prosedur peminjaman ruangan?"* without naming a `kanwil` should **never** get a blended answer from multiple offices — the agent must ask for clarification.

---

## Target Architecture

Instead of standing up a separate vector database, **everything runs directly on Google Cloud**:

- **Storage & Hybrid Retrieval:** **Google BigQuery** (`SEARCH` + `SEARCH INDEX` for lexical matching, `VECTOR_SEARCH` with `gemini-embedding-001` for semantic matching, fused via **Reciprocal Rank Fusion / RRF**).
- **Agent Orchestration:** **Google ADK (`google-adk`)** graph `Workflow`.
- **Calibrated Guardrails:** **`gemini-decision-2`** via `google.adk.labs.classifiers.GeminiDecisionsClassifier` (**0 output tokens**).
- **LLM:** **`gemini-3.5-flash-lite`** with `HttpRetryOptions` exponential backoff.
- **Observability:** **MLflow** via OTLP/HTTP trace export (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`).
- **Evaluation Gate:** **`agents-cli eval`** using Vertex AI Evaluation Service with `publishers/google/models/gemini-4-hydrogen` as judge.
- **Deployment:** **Google Cloud Agent Runtime** (`agent_runtime`) with automatic registration in **Agent Registry**.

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

---

## Step 1: Spec-Driven Rules in `GEMINI.md` & Safe Environment Setup

Working with Antigravity starts with a clean contract in `GEMINI.md`:
- Required tech stack (`google-adk`, `gemini-3.5-flash-lite`, `gemini-embedding-001`, BigQuery, MLflow, Agent Runtime).
- **10-document ingestion scope** (1 unique `(kanwil, unit_kerja)` pair each, prioritizing evaluation scenarios).
- Mandatory `HttpRetryOptions` on all Gemini API calls.
- Never hardcode secrets or MLflow URLs — keep real values in `.env` (gitignored) and commit only `.env.example`.
- Pre-deploy gate: unit tests + `agents-cli eval` must pass on every metric before asking for approval to deploy.

---

## Step 2: Scaffolding the Project with `agents-cli`

```powershell
agents-cli scaffold enhance `
  --base-template adk_python `
  --deployment-target agent_runtime `
  --region asia-southeast2 `
  --prototype `
  --agent-guidance-filename GEMINI.md `
  --skip-checks --yes
```

This generates `agents-cli-manifest.yaml` (keeping `framework: google-adk` so Agent Runtime exposes ADK endpoints and auto-registers in Agent Registry), `app/fast_api_app.py` (with A2A + OTLP/HTTP trace export built in), and `Dockerfile`.

> **Real-world gotcha caught by `agents-cli deploy --dry-run`:**
> 1. `pyproject.toml` originally required Python `>=3.14`, while the Agent Runtime base image was `FROM python:3.12-slim` → updated to `requires-python = ">=3.12"` and ran `uv lock`.
> 2. `Dockerfile` only copied `./app` → added `COPY ./retrieval ./retrieval` so the container doesn't crash on imports.

---

## Step 3: BigQuery Hybrid RAG Schema & Retrieval

We created `sql/schema.sql` with clustering on `kanwil`, `unit_kerja`, and `status`, plus a `SEARCH INDEX`:

```sql
CREATE TABLE IF NOT EXISTS `{PROJECT_ID}.{DATASET}.{TABLE}` (
  dokumen_id STRING NOT NULL,
  nomor_sop STRING,
  judul_sop STRING NOT NULL,
  kanwil STRING NOT NULL,
  unit_kerja STRING NOT NULL,
  jenis_layanan STRING,
  status STRING,
  versi STRING,
  tanggal_efektif STRING,
  nama_pengesah STRING,
  jabatan_pengesah STRING,
  source_url STRING NOT NULL,
  pdf_url STRING,
  chunk_index INT64 NOT NULL,
  section_heading STRING,
  content STRING NOT NULL,
  content_hash STRING NOT NULL,
  embedding ARRAY<FLOAT64>,
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP() NOT NULL
)
CLUSTER BY kanwil, unit_kerja, status;

CREATE SEARCH INDEX IF NOT EXISTS `idx_{TABLE}_search`
ON `{PROJECT_ID}.{DATASET}.{TABLE}` (
  judul_sop, nomor_sop, content, section_heading, kanwil, unit_kerja
);
```

Because BigQuery requires ≥5,000 rows for a `VECTOR INDEX`, our parameterized query in `retrieval/hybrid.py` uses exact `VECTOR_SEARCH(..., options => '{"use_brute_force": true}')` for small datasets and fuses lexical + semantic results with **Reciprocal Rank Fusion (RRF)**:

$$\text{RRF}(d) = \frac{1}{k + \text{rank}_{\text{lex}}(d)} + \frac{1}{k + \text{rank}_{\text{vec}}(d)}, \quad k = 60$$

---

## Step 4: Polite 10-Document Ingestion & Batch Embedding

Before writing the scraper, we inspected `https://sop.kemenkum.go.id/` to confirm:
- Server-side rendered HTML, no CAPTCHA, no login required for `/search` and `/new/detail/{id}`.
- PDFs are text-based (not scanned images), containing legal bases, actor headers, and numbered procedural steps.

Our pipeline (`ingestion/pipeline.py`):
1. Selects **10 active SOPs** with unique `(kanwil, unit_kerja)` combinations (including all 3 evaluation scenarios).
2. Chunks PDFs with heading/line awareness and overlap so steps aren't split mid-sentence.
3. Computes SHA-256 `content_hash` for **incremental indexing** (skips unchanged chunks in BigQuery).
4. **Batch-embeds** via `gemini-embedding-001` (`us-central1`, `dim=3072`) with `HttpRetryOptions` and local checkpointing.
5. Loads via a staging table + **`MERGE`** for idempotent reruns.

> **Region gotcha:** `gemini-3.5-flash-lite` runs on `GOOGLE_CLOUD_LOCATION=global`, whereas `gemini-embedding-001` returned `404` on `global` and required `EMBEDDING_LOCATION=us-central1`.

Result: **10 documents → 85 chunks** merged into `kemenkum_sop_rag.sop_chunks` in 24 seconds.

---

## Step 5: From Single Agent to Deterministic ADK Workflow

We initially built a lightweight single `Agent` (`search_sop`, `get_sop_by_id`, `list_filter_options`, `set_scope`). It scored **1.00 / 1.00** on evaluation — but during review we asked a great architectural question:

> *"Why not use an ADK Workflow so routing and guardrails are deterministic?"*

We refactored `app/agent.py` into a `google.adk.workflow.Workflow` with:
- **Hard Python guardrails** that *always* block ambiguous requests missing `kanwil`/`unit_kerja`.
- **Automatic two-stage retrieval** (`search_sop` followed deterministically by `get_sop_by_id`).
- **Session state persistence** (`state_delta` for `kanwil` and `unit_kerja`).
- **Separate `Daftar Pelaksana` formatting** to prevent the LLM from hallucinating per-step roles from PDF flowchart headers.
- **`_tool_trace_events(...)`** helper so deterministic function nodes still emit standard ADK `function_call`/`function_response` events — keeping MLflow traces and Vertex AI Evaluation rubrics 100% visible!

---

## Step 6: Adding Calibrated Guardrails with `gemini-decision-2`

To make routing even faster and more reliable, we added `app/decision_guardrail.py` using ADK's built-in **`google.adk.labs.classifiers.GeminiDecisionsClassifier`**:

```python
from google.adk.labs.classifiers import Binary, GeminiDecisionsClassifier

GUARDRAIL_QUESTIONS = {
    "is_out_of_scope": Binary(
        instructions="Apakah pertanyaan ini jelas berada di luar cakupan SOP internal Kemenkum RI?"
    ),
    "has_kanwil_or_unit": Binary(
        instructions="Apakah pertanyaan ini menyebutkan eksplisit nama Kanwil, Divisi, Bagian, atau UPT?"
    ),
    "reset_scope": Binary(
        instructions="Apakah pengguna meminta mereset atau menghapus konteks wilayah/unit kerja sebelumnya?"
    ),
}
```

A single prefill call returns calibrated probabilities with **0 output tokens** (e.g., `is_out_of_scope_prob=0.9879` on a Japan tourist visa question).

---

## Step 7: Evaluation with `agents-cli eval` (and Fixing `503` Judge Timeouts)

Our 6-case dataset (`eval/dataset.json`) tests:
1. Specific Kanwil + Unit (`Penggunaan Aplikasi Peminjaman Ruangan — Kalbar — Bagian TU & Umum`)
2. Substantive procedural query (`PENYULUHAN HUKUM TIDAK LANGSUNG — Kalbar — Divisi P3H`)
3. Cross-region UPT (`PENYUSUNAN RENCANA STRATEGIS — Sulut — Bapelkum Bitung`)
4. Ambiguous query missing `kanwil` (must clarify, not mix procedures)
5. Exact-term application/form query
6. Out-of-scope query (Japan tourist visa — must refuse without hallucination)

**Lessons learned while grading on Vertex AI Evaluation Service:**
- Org policy restricted `us-central1` and `asia-southeast2` wasn't supported for Evaluation Service → use `--region global`.
- Default judge at `--qps 15` hit `503 UNAVAILABLE: Call to judge model deadline exceeded`.
- Setting **`judge_model: publishers/google/models/gemini-4-hydrogen`** (full publisher resource name, not the bare ID!) with `--qps 2` dropped grading time from timing out to **28 seconds**.

Final scores on the refactored ADK Workflow + `GeminiDecisionsClassifier`:

| Eval Case | `final_response_quality_v3` | `kemenkum_sop_claims` |
| --- | :---: | :---: |
| `specific_unit_kanwil_peminjaman_ruangan` | **1.00** | **1.00** |
| `substantive_procedural_penyuluhan_hukum` | **1.00** | **1.00** |
| `cross_region_upt_renstra` | **1.00** | **1.00** |
| `ambiguous_missing_kanwil` | **1.00** | **1.00** |
| `exact_term_query` | **1.00** | **1.00** |
| `out_of_scope_query` | **1.00** | **1.00** |
| **Mean / Pass Rate** | **1.0000 (6/6)** | **1.0000 (6/6)** |

Unit tests: **19/19 passed**.

---

## Step 8: Deploying to Google Cloud Agent Runtime & Cleaning Up

With every gate green:

```powershell
# 1. Dry-run pre-flight checks
agents-cli deploy --dry-run --project <PROJECT_ID>

# 2. Deploy (auto-registers in Agent Registry)
agents-cli deploy --project <PROJECT_ID>

# 3. Grant the deployed Agent Identity read/query access to BigQuery
#    (required so list_filter_options and search_sop don't hit 403)
gcloud projects add-iam-policy-binding <PROJECT_ID> `
  --member="principal://<EFFECTIVE_AGENT_IDENTITY>" `
  --role="roles/bigquery.jobUser"
gcloud projects add-iam-policy-binding <PROJECT_ID> `
  --member="principal://<EFFECTIVE_AGENT_IDENTITY>" `
  --role="roles/bigquery.dataViewer"

# 4. Verify the live endpoint
agents-cli run --url <BASE_URL> --mode adk "Bagaimana prosedur peminjaman ruangan?"

# 5. Tear down all 8 GCP & local resource groups when done to stop billing
# (Agent Runtime, Agent Registry, Cloud Scheduler, Cloud Run Job, Monitoring & SA,
#  Artifact Registry repo, BigQuery dataset via REST API, and deployment_metadata.json)
# PowerShell:
./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID> -DryRun
./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID>

# Git Bash / Linux / macOS:
./scripts/cleanup_gcp.sh --project-id <PROJECT_ID> --dry-run
./scripts/cleanup_gcp.sh --project-id <PROJECT_ID>
```

---

## Optional: Interactive Streamlit UI (`streamlit_app.py`)

For teams that want a friendly web UI on top of the deployed **Agent Runtime** endpoint without touching the CLI, the repo includes an optional **`streamlit_app.py`**:

- **Cascading `Kanwil` and `Unit Kerja` filters** loaded live from BigQuery (`list_filter_options()`), with a local fallback list for the 10-document corpus.
- **`Otomatis` (unfiltered) mode** to test the clarification guardrail directly from the sidebar.
- **Session state sync & auto-reset:** creates ADK sessions via `POST /apps/{app_name}/users/{user_id}/sessions` with initial `kanwil`/`unit_kerja` state, sends queries via `POST /run_sse`, and starts a fresh session whenever filters change.
- **Workflow trace expander:** inspect `extract_scope` output, routed nodes, and `search_sop`/`get_sop_by_id` tool calls for every answer.
- **ADC authentication:** uses Google Application Default Credentials out of the box (or an optional `AGENT_RUNTIME_BEARER_TOKEN` override).

Because Streamlit is declared under `[project.optional-dependencies] ui`, the production Agent Runtime Docker image stays lean while local users can opt in:

```powershell
# Add AGENT_RUNTIME_URL to .env first (see .env.example)
uv sync --extra ui
uv run streamlit run streamlit_app.py
```

---

## Step 9: Production Lifecycle Sync, Grounding Verifier & Alerting

Because government SOPs do not change every single day, production operations focus on **low-cost delta sync, safety guardrails, and observability**:

- **Audit trail (`ingestion_runs`):** Every run writes counts (`docs_checked`, `docs_new_or_updated`, `docs_deprecated`, `chunks_merged`), circuit breaker status, and errors to BigQuery.
- **Lifecycle soft-delete + circuit breaker:** Running `python -m ingestion.pipeline --sync-lifecycle` marks removed SOPs as `Tidak Berlaku` via parameterized `UPDATE`. If crawl output drops to `0` or below `--min-crawl-ratio` (default `0.5`), the circuit breaker aborts deletion and logs `SKIPPED_CIRCUIT_BREAKER`.
- **Optional scanned-PDF OCR fallback:** Set `ENABLE_GEMINI_PDF_OCR=true` to fall back to `gemini-4-hydrogen` multimodal extraction when `pypdf` extracts too little text.
- **ADK Workflow upgrades:** Added deterministic **multi-SOP comparison** (`compare_targets` in `extract_scope`) and a post-synthesis **`verify_grounding_node`** powered by `GeminiDecisionsClassifier` (`gemini-decision-2`, 0 output tokens).
- **Scheduled sync & alerting:** `infra/alert_policy.json` monitors both Cloud Run Job failures and `"Circuit breaker"` log events; `scripts/setup_sync_and_alerts.sh` is idempotent, passes `--condition=None` for IAM bindings, defaults `--image` to `${REGION}-docker.pkg.dev/${PROJECT_ID}/${ARTIFACT_REPO:-kemenkum-sop}/kemenkum-sop-sync:latest`, and wires up the least-privilege Service Account, weekly Cloud Scheduler trigger (`0 2 * * 0` WIB), email channel, and alert policy (with `--dry-run`).
- **One-command E2E runner:** `scripts/run_e2e.sh` executes install → ingest → unit tests → eval → deploy (dry-run by default). When `--deploy` is confirmed, it automatically updates `AGENT_RUNTIME_URL` in `.env` from `deployment_metadata.json` and grants `roles/bigquery.jobUser` + `roles/bigquery.dataViewer` (`--condition=None`) to the new engine's effective Agent Identity.

---

## Key Takeaways

1. **Hybrid RAG in BigQuery is enough for production.** You don't need a separate vector DB to combine `SEARCH`, `VECTOR_SEARCH`, strict metadata clustering, and RRF.
2. **Deterministic Workflows beat pure prompts for compliance.** Pairing `google.adk.workflow.Workflow` with `GeminiDecisionsClassifier` gives you hard guardrails *and* calibrated routing probabilities at zero output-token cost.
3. **Emit tool trace events from deterministic nodes.** If a workflow node queries a database directly without emitting `function_call`/`function_response` events, LLM judges and observability tools lose visibility into grounding evidence.
4. **Always check regional model availability and full resource names.** In our project: `global` for `gemini-3.5-flash-lite` and `gemini-decision-2`, `us-central1` for `gemini-embedding-001`, and `publishers/google/models/gemini-4-hydrogen` for Vertex AI Evaluation Service.
