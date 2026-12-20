# Kemenkum SOP RAG Agent — Project Guidelines

This project is an **Enterprise RAG & Document Intelligence Agent** for Standard Operating Procedure (SOP) documents of the Ministry of Law of the Republic of Indonesia (*Kementerian Hukum / Kemenkum*), built with a **Hybrid RAG + Strict Metadata Filtering + Deterministic ADK Graph Workflow + Gemini Decision 2 Guardrails** architecture.

## 1. Required Tech Stack
- **Agent Framework:** `google-adk` (Python graph `Workflow` + `google.adk.labs.classifiers`)
- **Agent LLM Model:** `gemini-3.5-flash-lite`
- **Decision / Guardrail Model:** `gemini-decision-2` via `GeminiDecisionsClassifier` (`google.adk.labs.classifiers`) — zero output tokens
- **Embedding Model:** `gemini-embedding-001` (**must use batch embedding** during indexing, not one-by-one requests; regional endpoint `us-central1`)
- **Data Source:** `https://sop.kemenkum.go.id/`
- **Primary Storage & Retrieval:** Google **BigQuery** (use `SEARCH` / `SEARCH INDEX` for lexical/keyword search and `VECTOR_SEARCH` / `VECTOR INDEX` for semantic vector search directly in BigQuery — do not use SQLite/FAISS locally as the primary backend).
- **Observability:** **MLflow** tracing for `google-adk` (configured via environment variables in `.env`).
- **Deployment Target:** **Google Cloud Agent Runtime** (`agent_runtime`) via `agents-cli deploy`, automatically registered in **Agent Registry**.
- **Agent Output Language:** Concise, accurate, and well-structured **Indonesian** (*Bahasa Indonesia*).

## 2. Core Principles & Architecture
- **Hybrid RAG directly in BigQuery:** Combine *lexical/keyword search* (BigQuery `SEARCH` with `SEARCH INDEX` for SOP codes, application names, form names, regulation numbers, and SLAs) and *semantic vector search* (BigQuery `VECTOR_SEARCH` over `gemini-embedding-001` embeddings with `VECTOR INDEX` for natural-language procedural queries) using **Reciprocal Rank Fusion (RRF)** in SQL/Python.
- **Strict Metadata Filtering & Session State (Mandatory):** Kemenkum's structure is hierarchical (`Kementerian -> Kanwil -> Divisi/Bagian/UPT`). Identical SOP titles can have different procedures, officials, or applications across regions. Filter strictly by `kanwil`, `unit_kerja`, and `status`, and persist active scope in ADK session state (`state_delta`).
- **Deterministic ADK Workflow + Calibrated Guardrails:** Use a graph `Workflow` (`START -> extract_scope -> guardrail_and_route -> [out_of_scope | clarify | retrieve -> (not_found | synthesize -> verify_grounding)]`) with hard Python guardrails backed by `GeminiDecisionsClassifier` (`gemini-decision-2`) and explicit ADK `function_call`/`function_response` trace events (`_tool_trace_events`) so every deterministic BigQuery call is observable in MLflow and Vertex Evaluation Service.

## 3. Suggested Project Structure
```text
kemenkum-sop-rag/
├── GEMINI.md
├── .env.example
├── README.md
├── requirements.txt / pyproject.toml
├── data/
│   └── raw/          # Downloaded documents or local input (fallback)
├── sql/              # BigQuery table DDL, SEARCH INDEX, VECTOR INDEX, & query templates
├── ingestion/        # Polite crawler/loader, text/table extractor, chunker, batch embedder, BigQuery loader
├── retrieval/        # BigQuery hybrid search (SEARCH + VECTOR_SEARCH + RRF) & strict metadata filtering
├── agent/            # google-adk agent definition and tools
├── streamlit_app.py  # Streamlit UI calling deployed Agent Runtime with kanwil & unit_kerja filters
└── eval/             # Evaluation script & test cases
```

## 4. Ingestion & Indexing Rules
1. **Polite & Idempotent Crawling (10-Document Scope):**
   - Inspect page structure, pagination, filters, and PDF/HTML download links at `https://sop.kemenkum.go.id/` before writing the full scraper.
   - **Limit ingestion to only 10 SOP documents**: select **1 document per unique region (`kanwil`) and unit/section (`unit_kerja`)** combination (prioritizing documents that cover the required evaluation scenarios).
   - Apply rate limiting, retry with exponential backoff, a reasonable user-agent, and deduplication by ID/URL/`content_hash`.
   - If authentication, CAPTCHA, or anti-bot protection is encountered, **stop and report it** (never attempt to bypass it). Provide a fallback so the pipeline can run from local files in `data/raw/`.
2. **Extraction & Chunking:**
   - Preserve numbered step structures, procedure tables, legal bases, SLAs, and form lists.
   - Use structure/heading-aware chunking with reasonable overlap so procedural steps are not split mid-step.
3. **Mandatory Metadata Schema per Chunk:**
   - `dokumen_id`
   - `judul_sop`
   - `kanwil`
   - `unit_kerja` (Divisi / Bagian / UPT)
   - `jenis_layanan` (if available)
   - `status` & `versi` / `tanggal_efektif` (if available)
   - `source_url`
   - `chunk_index`
   - `content_hash`
4. **Batch Embedding (`gemini-embedding-001`) & Loading to BigQuery:**
   - Group chunks into batches within API limits, supporting checkpoint/resume and *incremental indexing* (skip chunks whose `content_hash` is unchanged in BigQuery).
   - Always configure `retry_options` (`google.genai.types.HttpRetryOptions` inside `HttpOptions`) when calling the Gemini API for embeddings to handle transient rate limits/errors (e.g., HTTP 429, 500, 503, 504) with exponential backoff.
   - Store text, metadata, and embeddings (`ARRAY<FLOAT64>`) in BigQuery using a staging/temp table + `MERGE` so runs are idempotent and safe to rerun.
   - Provide SQL DDL to create the table (`PARTITION`/`CLUSTER` by `kanwil`, `unit_kerja` where appropriate), a `SEARCH INDEX` on text/title/metadata columns, and a `VECTOR INDEX` on the embedding column (account for BigQuery's minimum row requirement for `VECTOR INDEX` so small datasets — including the 10-document set — still work via exact vector search fallback).

## 5. `google-adk` Workflow & Guardrail Contract
Use `google.adk.workflow.Workflow` with `gemini-3.5-flash-lite` (configured with `retry_options`: `google.genai.types.HttpRetryOptions` on HTTP 429/5xx) and `GeminiDecisionsClassifier` (`google.adk.labs.classifiers`, model `gemini-decision-2`) for fast zero-output-token routing guardrails:
- `extract_scope` (`LlmAgent`, `output_schema=ScopeExtraction`) — extracts `query`, `kanwil`, `unit_kerja`, `compare_targets`, `is_out_of_scope`, and `reset_scope`.
- `guardrail_and_route` (async hard guardrail) — combines `GeminiDecisionsClassifier` (`Binary` questions: `is_out_of_scope`, `has_kanwil_or_unit`, `reset_scope`) with active session state (`kanwil`, `unit_kerja`) to route strictly to `out_of_scope`, `clarify`, or `retrieve` (supports explicit multi-SOP comparison via `compare_targets`).
- `retrieve_sop_node` — runs parameterized Hybrid Search (`search_sop`) + full document fetch (`get_sop_by_id`) for single or comparison scopes and emits ADK `function_call`/`function_response` trace events for observability & evaluation.
- `synthesize_answer` (`LlmAgent`) — answers strictly from retrieved JSON in Bahasa Indonesia with a separate `Daftar Pelaksana` section (never infer per-step actor labels from PDF headers) and complete citations.
- `verify_grounding_node` (async post-synthesis verifier) — checks answer grounding against retrieved source context using `GeminiDecisionsClassifier` (`gemini-decision-2`, 0 output tokens) and appends a verification note if confidence is low.
- Focused helper tools remain available in `app/tools.py`: `search_sop`, `get_sop_by_id`, `list_filter_options`, and `set_scope`.
- Production lifecycle sync & alerting: `ingestion/pipeline.py --sync-lifecycle` (soft-delete + circuit breaker + `ingestion_runs` audit table), optional `ENABLE_GEMINI_PDF_OCR=true` scanned-PDF fallback (`gemini-4-hydrogen`), `infra/alert_policy.json`, idempotent `scripts/setup_sync_and_alerts.sh` (default Artifact Registry `IMAGE_URI`, `--condition=None`), `scripts/run_e2e.sh` (auto-updates `.env` `AGENT_RUNTIME_URL` and grants BigQuery IAM to new Agent Identity after deploy), and 8-step `scripts/cleanup_gcp.{sh,ps1}` (removes `deployment_metadata.json` and uses BigQuery REST API).

**Agent Response Rules:**
- Answer strictly based on retrieved context. Never fabricate steps, officials, SLAs, or legal bases.
- If a query is ambiguous (missing `kanwil` and `unit_kerja` in both the prompt and session state), deterministically route to `clarify_response` and offer options from `list_filter_options`.
- Include citations in every SOP answer: **Judul SOP**, **Kanwil**, **Unit Kerja**, and **source URL**.

## 6. Observability (`google-adk` + MLflow)
- Export `google-adk` agent traces (agent runs, LLM model calls, token counts, and tool calls) to **MLflow** using the tracking/endpoint URL configured in `.env`.
- Configure via environment variables in `.env` (and `.env.example`), using either:
  - MLflow tracking (`MLFLOW_TRACKING_URI`, `MLFLOW_EXPERIMENT_NAME`), or
  - OTLP export (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` pointing to `<MLFLOW_TRACKING_URI>/v1/traces` with `opentelemetry-exporter-otlp-proto-http`).
- Keep any auth headers/tokens (`OTEL_EXPORTER_OTLP_TRACES_HEADERS`, MLflow tokens) in `.env` or Secret Manager — never hardcode them.
- Verify observability by sending a test request to the agent and confirming the trace appears in the MLflow UI with nested agent, model, and tool spans.

## 7. Agent Evaluation & Required Scenarios
Run agent evaluation using `agents-cli eval` before every deploy (including redeploys):

**Evaluation Scenarios (minimum dataset):**
1. Specific unit & Kanwil: *Penggunaan Aplikasi Peminjaman Ruangan — Kanwil Kalimantan Barat — Bagian Tata Usaha dan Umum*.
2. Substantive procedural query: *PENYULUHAN HUKUM TIDAK LANGSUNG — Kanwil Kalimantan Barat — Divisi Peraturan Perundang-undangan dan Pembinaan Hukum*.
3. Cross-region / UPT query: *PENYUSUNAN RENCANA STRATEGIS — Kanwil Sulawesi Utara — Balai Pelatihan Hukum Bitung*.
4. Ambiguous query without mentioning Kanwil (must ask for clarification instead of mixing procedures across Kanwil).
5. Exact-term query (application/form/regulation name) and an out-of-scope query (must not hallucinate).

**Evaluation Workflow (`agents-cli eval`):**
1. **Prepare dataset & config:** Maintain eval cases in a JSON dataset (e.g., `eval/dataset.json`) and configure LLM-judge metrics and pass `thresholds` in `eval/eval_config.yaml` (e.g., `multi_turn_task_success`, `multi_turn_tool_use_quality`, `final_response_quality`, and custom claim checks such as `kemenkum_sop_claims`). For Vertex AI Evaluation Service, specify `judge_model` using the **full publisher resource name** (e.g., `publishers/google/models/gemini-4-hydrogen`) rather than a bare model name.
2. **Run evaluation:** Execute `agents-cli eval run --dataset eval/dataset.json --config eval/eval_config.yaml --region global --qps 2` (use `--region global` when org policy restricts other regions, and a conservative `--qps` to avoid judge `503 UNAVAILABLE` deadline errors). Outputs summary means, `Failures:`, `RESULT: PASS|FAIL`, and writes `results_<timestamp>.json`/`.html` under `artifacts/grade_results/`.
3. **Review per-case scores:** Always inspect and report **every case's score per metric** along with the final `RESULT:` line (a passing mean can hide a failing case). Verify all dataset cases were graded and none were dropped due to inference errors.
4. **Fix & rerun loop:** Read judge rationales in the results JSON for failing/errored cases, fix the agent instructions/tools/retrieval (do **not** lower thresholds or weaken expected outputs), then rerun `agents-cli eval run` and verify no regressions.
5. **Pre-deploy gate:** Only proceed to `agents-cli deploy` (after explicit user approval) once all unit tests and eval cases meet their configured thresholds on the latest code. Optionally verify the deployed endpoint using `agents-cli eval generate --url <base-url>` + `agents-cli eval grade`.

## 8. Deployment & Agent Registry
- **Target:** Deploy the `google-adk` agent to **Google Cloud Agent Runtime** (`deployment_target: agent_runtime`) using `agents-cli`.
  - Keep `framework: google-adk` in `agents-cli-manifest.yaml` so Agent Runtime declares the ADK `class_methods` contract (`:streamQuery` / `:query`, console playground, and ADK registration).
  - Run `agents-cli deploy --dry-run` before the first deploy, pass evaluation gates first, and ask for explicit user approval before every `agents-cli deploy` or `terraform apply`.
  - Store secrets (such as MLflow auth headers/tokens or API keys) in **Secret Manager** and mount them via `--secrets`, never in plain env vars or code.
- **Agent Registry:** Agent Runtime deployments register automatically in **Agent Registry** (Preview) upon deploy. For A2A-enabled builds, `agents-cli deploy` also stores the served agent card on the engine. Manage entries via `gcloud agent-registry` (requires `roles/agentregistry.editor`).
- **Verification:** After deploy, test with `agents-cli run --url <base-url> --mode adk "<test prompt>"` (or `--mode a2a`) and verify the entry appears in Agent Registry and traces appear in MLflow.

## 9. Security & Engineering Standards
- All BigQuery queries must use **parameterized queries** (prevent SQL injection) and apply cost controls (e.g., scan limits / selecting only required columns).
- Store API keys and GCP/BigQuery/MLflow configuration in `.env` (`GOOGLE_GENAI_USE_VERTEXAI=TRUE`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION=global`, `EMBEDDING_LOCATION=us-central1`, `BIGQUERY_DATASET`, `BIGQUERY_LOCATION`, `BIGQUERY_TABLE_CHUNKS`, `MLFLOW_TRACKING_URI`, `MLFLOW_EXPERIMENT_NAME`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, etc.); commit only `.env.example`. Prefer Application Default Credentials (ADC) where possible and never hardcode credentials.
- Start with a brief implementation plan before writing full code.
- Keep changes verified (unit tests for retrieval/filtering, ingestion smoke test, MLflow trace verification, and working agent via `adk run` / `adk web`).
