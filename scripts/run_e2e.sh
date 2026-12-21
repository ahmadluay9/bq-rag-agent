#!/usr/bin/env bash
# End-to-end runner for the Kemenkum SOP Hybrid RAG Agent (Git Bash / Linux / macOS)
# Steps:
#   1. Pre-flight checks & load .env
#   2. Install dependencies (uv sync --extra ui)
#   3. Ingestion & indexing (BigQuery Hybrid RAG + optional OCR with gemini-4-hydrogen)
#   4. Unit tests (pytest)
#   5. Evaluation (agents-cli eval generate + grade on global @ QPS 2)
#   6. Agent Runtime deploy (dry-run by default; pass --deploy to actually deploy)
#   7. Optional Cloud Run sync + Scheduler + Monitoring Alerting setup (--setup-alerts)
#
# Usage:
#   ./scripts/run_e2e.sh --dry-run
#   ./scripts/run_e2e.sh --local-only
#   ./scripts/run_e2e.sh --deploy --setup-alerts --image <IMAGE_URI> --alert-email you@example.com

set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-}"
REGION="${GCP_REGION:-asia-southeast2}"
MAX_DOCS=10
LOCAL_ONLY=false
SYNC_LIFECYCLE=false
ENABLE_OCR=false
DO_DEPLOY=false
DO_SETUP_ALERTS=false
IMAGE_URI=""
ALERT_EMAIL=""
DRY_RUN=false
EVAL_QPS=2

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project-id) PROJECT_ID="$2"; shift 2 ;;
    -r|--region) REGION="$2"; shift 2 ;;
    --max-docs) MAX_DOCS="$2"; shift 2 ;;
    --local-only) LOCAL_ONLY=true; shift ;;
    --sync-lifecycle) SYNC_LIFECYCLE=true; shift ;;
    --enable-ocr) ENABLE_OCR=true; shift ;;
    --deploy) DO_DEPLOY=true; shift ;;
    --setup-alerts) DO_SETUP_ALERTS=true; shift ;;
    --image) IMAGE_URI="$2"; shift 2 ;;
    --alert-email) ALERT_EMAIL="$2"; shift 2 ;;
    --qps) EVAL_QPS="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    -h|--help)
      sed -n '2,17p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

run_cmd() {
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[DRY-RUN] $*"
  else
    echo "[RUN] $*"
    "$@"
  fi
}

# 1. Load .env & pre-flight checks
echo "=== [1/7] Pre-flight Checks ==="
if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
  echo "Loaded .env"
else
  echo "Warning: .env tidak ditemukan. Salin dari .env.example terlebih dahulu." >&2
fi

PROJECT_ID="${PROJECT_ID:-${GOOGLE_CLOUD_PROJECT:-}}"
if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: GOOGLE_CLOUD_PROJECT belum diatur (di .env atau --project-id)." >&2
  exit 1
fi

for cmd in uv gcloud agents-cli; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: command '$cmd' tidak ditemukan di PATH." >&2
    exit 1
  fi
done

if [[ "$ENABLE_OCR" == "true" ]]; then
  export ENABLE_GEMINI_PDF_OCR=true
  echo "OCR fallback ENABLED (model: gemini-4-hydrogen)"
fi

echo "Project: $PROJECT_ID | Region: $REGION | MaxDocs: $MAX_DOCS | DryRun: $DRY_RUN"
echo ""

# 2. Install dependencies
echo "=== [2/7] Install Dependencies ==="
run_cmd uv sync --extra ui
echo ""

# 3. Ingestion & Indexing
echo "=== [3/7] Ingestion & Indexing (BigQuery) ==="
INGEST_ARGS=(-m ingestion.pipeline --max-docs "$MAX_DOCS")
if [[ "$LOCAL_ONLY" == "true" ]]; then
  INGEST_ARGS+=(--local-only --skip-schema)
fi
if [[ "$SYNC_LIFECYCLE" == "true" ]]; then
  INGEST_ARGS+=(--sync-lifecycle)
fi
run_cmd uv run python "${INGEST_ARGS[@]}"
echo ""

# 4. Unit tests
echo "=== [4/7] Unit Tests ==="
run_cmd uv run pytest tests/unit -v
echo ""

# 5. Evaluation Gate
echo "=== [5/7] Evaluation Gate (Vertex AI Evaluation Service) ==="
run_cmd agents-cli eval generate --dataset eval/dataset.json
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[DRY-RUN] agents-cli eval grade --traces <latest_trace.json> --config eval/eval_config.yaml --region global --metrics final_response_quality,kemenkum_sop_claims --qps $EVAL_QPS"
else
  LATEST_TRACE="$(ls -t artifacts/traces/*.json | head -n 1)"
  echo "Grading trace: $LATEST_TRACE"
  run_cmd agents-cli eval grade \
    --traces "$LATEST_TRACE" \
    --config eval/eval_config.yaml \
    --region global \
    --metrics final_response_quality,kemenkum_sop_claims \
    --qps "$EVAL_QPS"
fi
echo ""

# 6. Deploy (dry-run by default; actual deploy only with --deploy)
echo "=== [6/7] Agent Runtime Deployment ==="
run_cmd agents-cli deploy --dry-run --project "$PROJECT_ID"
if [[ "$DO_DEPLOY" == "true" ]]; then
  read -r -p "Lanjutkan deploy ke Google Cloud Agent Runtime ($PROJECT_ID)? [y/N]: " confirm
  if [[ "$confirm" =~ ^[Yy]$ ]]; then
    run_cmd agents-cli deploy --project "$PROJECT_ID"

    # Auto-update AGENT_RUNTIME_URL in .env & grant BigQuery IAM to new Agent Identity
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "[DRY-RUN] Update AGENT_RUNTIME_URL in .env from deployment_metadata.json"
      echo "[DRY-RUN] Grant roles/bigquery.jobUser and roles/bigquery.dataViewer (--condition=None) to new Agent Identity"
    elif [[ -f "deployment_metadata.json" ]]; then
      ENGINE_ID="$(uv run python -c '
import json
data = json.load(open("deployment_metadata.json", encoding="utf-8"))
print(data.get("remote_agent_runtime_id", ""))
' | tr -d '\r\n')"

      if [[ -n "$ENGINE_ID" ]]; then
        NEW_RUNTIME_URL="https://${REGION}-aiplatform.googleapis.com/reasoningEngines/v1/${ENGINE_ID}/api"
        uv run python - "$NEW_RUNTIME_URL" <<'PY'
import sys
from pathlib import Path

new_url = sys.argv[1]
env_path = Path(".env")
if env_path.exists():
    lines = env_path.read_text(encoding="utf-8").splitlines()
else:
    lines = []

updated = False
for i, line in enumerate(lines):
    if line.startswith("AGENT_RUNTIME_URL="):
        lines[i] = f"AGENT_RUNTIME_URL={new_url}"
        updated = True
        break
if not updated:
    lines.append(f"AGENT_RUNTIME_URL={new_url}")

env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
        echo "Updated .env AGENT_RUNTIME_URL -> $NEW_RUNTIME_URL"

        # Resolve Agent Identity via API (fallback to project organization ancestor)
        TOKEN="$(gcloud auth print-access-token | tr -d '\r\n')"
        AGENT_IDENTITY="$(curl -sfS -H "Authorization: Bearer ${TOKEN}" \
          "https://${REGION}-aiplatform.googleapis.com/v1/${ENGINE_ID}" 2>/dev/null \
          | uv run python -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
print(d.get("spec", {}).get("effectiveIdentity", "") or d.get("effectiveIdentity", ""))
' | tr -d '\r\n' || true)"

        if [[ -z "$AGENT_IDENTITY" ]]; then
          ORG_ID="$(gcloud projects get-ancestors "$PROJECT_ID" --format="value(id,type)" 2>/dev/null \
            | awk '$2=="organization"{print $1; exit}' | tr -d '\r\n' || true)"
          if [[ -n "$ORG_ID" ]]; then
            AGENT_IDENTITY="principal://agents.global.org-${ORG_ID}.system.id.goog/resources/aiplatform/${ENGINE_ID}"
          fi
        fi

        if [[ -n "$AGENT_IDENTITY" && "$AGENT_IDENTITY" != principal://* ]]; then
          AGENT_IDENTITY="principal://${AGENT_IDENTITY}"
        fi

        if [[ -n "$AGENT_IDENTITY" ]]; then
          echo "Granting BigQuery IAM roles to: $AGENT_IDENTITY"
          run_cmd gcloud projects add-iam-policy-binding "$PROJECT_ID" \
            --member="$AGENT_IDENTITY" \
            --role="roles/bigquery.jobUser" \
            --condition=None
          run_cmd gcloud projects add-iam-policy-binding "$PROJECT_ID" \
            --member="$AGENT_IDENTITY" \
            --role="roles/bigquery.dataViewer" \
            --condition=None
        else
          echo "Peringatan: gagal mendeteksi Agent Identity otomatis. Berikan roles/bigquery.jobUser dan roles/bigquery.dataViewer secara manual." >&2
        fi
      fi
    fi
  else
    echo "Deploy dibatalkan oleh pengguna."
  fi
else
  echo "[SKIP] Deploy dilewati. Tambahkan flag --deploy untuk melakukan deploy sungguhan."
fi
echo ""

# 7. Optional Production Sync Scheduler & Alerting
echo "=== [7/7] Production Sync & Cloud Monitoring Alerting ==="
if [[ "$DO_SETUP_ALERTS" == "true" ]]; then
  ALERT_ARGS=(--project-id "$PROJECT_ID" --region "$REGION")
  if [[ -n "$IMAGE_URI" ]]; then
    ALERT_ARGS+=(--image "$IMAGE_URI")
  fi
  if [[ -n "$ALERT_EMAIL" ]]; then
    ALERT_ARGS+=(--alert-email "$ALERT_EMAIL")
  fi
  if [[ "$DRY_RUN" == "true" ]]; then
    ALERT_ARGS+=(--dry-run)
  fi
  run_cmd bash ./scripts/setup_sync_and_alerts.sh "${ALERT_ARGS[@]}"
else
  echo "[SKIP] Setup scheduler & alerting dilewati. Tambahkan --setup-alerts untuk mengaktifkannya."
fi

echo ""
echo "=== Selesai ==="
echo "Untuk membuka UI Streamlit opsional:"
echo "  uv run streamlit run streamlit_app.py"
