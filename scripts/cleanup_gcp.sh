#!/usr/bin/env bash
# Safely deletes all GCP resources created for the Kemenkum SOP RAG Agent
# to avoid ongoing billing. Compatible with Git Bash (Windows), Linux, and macOS.
#
# Usage:
#   ./scripts/cleanup_gcp.sh --project-id eikon-dev-ai-team --dry-run
#   ./scripts/cleanup_gcp.sh --project-id eikon-dev-ai-team
#   ./scripts/cleanup_gcp.sh -p eikon-dev-ai-team -y

set -euo pipefail

PROJECT_ID=""
REGION="asia-southeast2"
ENGINE_DISPLAY_NAME="bq-rag-agent"
BQ_DATASET="kemenkum_sop_rag"
DRY_RUN=false
AUTO_YES=false

usage() {
  cat <<'EOF'
Usage: ./scripts/cleanup_gcp.sh [OPTIONS]

Options:
  -p, --project-id <ID>     GCP Project ID (default: active gcloud project)
  -r, --region <REGION>     Region for Agent Runtime (default: asia-southeast2)
  -e, --engine-name <NAME>  Reasoning Engine displayName (default: bq-rag-agent)
  -d, --dataset <DATASET>   BigQuery dataset ID (default: kemenkum_sop_rag)
      --dry-run             Preview resources to delete without deleting
  -y, --yes                 Skip interactive confirmation prompt
  -h, --help                Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project-id)
      PROJECT_ID="${2:-}"
      shift 2
      ;;
    -r|--region)
      REGION="${2:-}"
      shift 2
      ;;
    -e|--engine-name)
      ENGINE_DISPLAY_NAME="${2:-}"
      shift 2
      ;;
    -d|--dataset)
      BQ_DATASET="${2:-}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    -y|--yes)
      AUTO_YES=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: opsi tidak dikenal: $1" >&2
      usage
      exit 1
      ;;
  esac
done

# Pick available Python interpreter for JSON parsing (no jq dependency required)
if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  echo "Error: python3/python tidak ditemukan di PATH." >&2
  exit 1
fi

for cmd in gcloud curl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: '$cmd' tidak ditemukan di PATH." >&2
    exit 1
  fi
done

if [[ -z "$PROJECT_ID" ]]; then
  PROJECT_ID="$(gcloud config get-value project 2>/dev/null | tr -d '\r\n' || true)"
fi
if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: Project ID tidak ditemukan. Berikan --project-id <PROJECT_ID>." >&2
  exit 1
fi

echo "=== Kemenkum SOP RAG Agent — GCP Cleanup (Git Bash) ==="
echo "Project  : ${PROJECT_ID}"
echo "Region   : ${REGION}"
echo "Engine   : ${ENGINE_DISPLAY_NAME}"
echo "Dataset  : ${BQ_DATASET}"
echo "DryRun   : ${DRY_RUN}"
echo ""

if [[ "$DRY_RUN" == "false" && "$AUTO_YES" == "false" ]]; then
  read -r -p "Hapus SEMUA resource di atas pada project '${PROJECT_ID}'? Ketik 'HAPUS' untuk melanjutkan: " CONFIRM
  if [[ "$CONFIRM" != "HAPUS" ]]; then
    echo "Dibatalkan oleh pengguna."
    exit 0
  fi
fi

# 1. Delete Agent Runtime (Reasoning Engine) matching displayName
echo "[1/3] Memeriksa Agent Runtime (reasoning engine) '${ENGINE_DISPLAY_NAME}'..."
TOKEN="$(gcloud auth print-access-token | tr -d '\r\n')"
LIST_URL="https://${REGION}-aiplatform.googleapis.com/v1/projects/${PROJECT_ID}/locations/${REGION}/reasoningEngines"

if ENGINES_JSON="$(curl -sfS -H "Authorization: Bearer ${TOKEN}" "$LIST_URL")"; then
  MATCHING_ENGINES="$(
    printf '%s' "$ENGINES_JSON" | "$PYTHON_BIN" -c '
import json, sys
target = sys.argv[1]
data = json.load(sys.stdin)
for eng in data.get("reasoningEngines", []):
    if eng.get("displayName") == target:
        print(eng.get("name", ""))
' "$ENGINE_DISPLAY_NAME" | tr -d '\r'
  )"

  if [[ -z "$MATCHING_ENGINES" ]]; then
    echo "  Tidak ada reasoning engine dengan displayName '${ENGINE_DISPLAY_NAME}'."
  else
    while IFS= read -r ENGINE_NAME; do
      [[ -z "$ENGINE_NAME" ]] && continue
      if [[ "$DRY_RUN" == "true" ]]; then
        echo "  [DRY-RUN] Akan menghapus engine: ${ENGINE_NAME}"
      else
        echo "  Menghapus engine: ${ENGINE_NAME} ..."
        DEL_URL="https://${REGION}-aiplatform.googleapis.com/v1/${ENGINE_NAME}?force=true"
        curl -sfS -X DELETE -H "Authorization: Bearer ${TOKEN}" "$DEL_URL" >/dev/null
        echo "  Permintaan hapus engine terkirim."
      fi
    done <<< "$MATCHING_ENGINES"
  fi
else
  echo "  Peringatan: gagal memeriksa reasoning engine dari API." >&2
fi

# 2. Check Agent Registry entries
echo "[2/3] Memeriksa Agent Registry..."
if AR_OUTPUT="$(gcloud agent-registry agents list --project="$PROJECT_ID" --location="$REGION" --format="value(name)" 2>/dev/null | tr -d '\r')"; then
  MATCHING_AR="$(printf '%s\n' "$AR_OUTPUT" | grep -F "$ENGINE_DISPLAY_NAME" || true)"
  if [[ -z "$MATCHING_AR" ]]; then
    echo "  Tidak ada entri Agent Registry yang cocok (biasanya terhapus otomatis bersama engine)."
  else
    while IFS= read -r AGENT_NAME; do
      [[ -z "$AGENT_NAME" ]] && continue
      if [[ "$DRY_RUN" == "true" ]]; then
        echo "  [DRY-RUN] Akan menghapus entri Agent Registry: ${AGENT_NAME}"
      else
        echo "  Menghapus entri Agent Registry: ${AGENT_NAME} ..."
        gcloud agent-registry agents delete "$AGENT_NAME" --project="$PROJECT_ID" --location="$REGION" --quiet
      fi
    done <<< "$MATCHING_AR"
  fi
else
  echo "  Lewati pengecekan Agent Registry (periksa manual jika perlu)."
fi

# 3. Delete BigQuery dataset (tables + SEARCH INDEX) via BigQuery REST API
# (avoids Git Bash / MSYS path-conversion issues with the Windows `bq` shim)
echo "[3/3] Memeriksa dataset BigQuery '${PROJECT_ID}:${BQ_DATASET}'..."
BQ_TARGET="${PROJECT_ID}:${BQ_DATASET}"
BQ_URL="https://bigquery.googleapis.com/bigquery/v2/projects/${PROJECT_ID}/datasets/${BQ_DATASET}"
BQ_STATUS="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${TOKEN}" "$BQ_URL")"

if [[ "$BQ_STATUS" == "200" ]]; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus dataset BigQuery: ${BQ_TARGET} (deleteContents=true)"
  else
    echo "  Menghapus dataset BigQuery: ${BQ_TARGET} ..."
    DEL_STATUS="$(curl -s -o /dev/null -w '%{http_code}' -X DELETE -H "Authorization: Bearer ${TOKEN}" "${BQ_URL}?deleteContents=true")"
    if [[ "$DEL_STATUS" == "200" || "$DEL_STATUS" == "204" ]]; then
      echo "  Dataset BigQuery berhasil dihapus."
    else
      echo "  Peringatan: gagal menghapus dataset BigQuery (HTTP ${DEL_STATUS})." >&2
    fi
  fi
elif [[ "$BQ_STATUS" == "404" ]]; then
  echo "  Dataset '${BQ_TARGET}' tidak ditemukan."
else
  echo "  Peringatan: gagal memeriksa dataset BigQuery '${BQ_TARGET}' (HTTP ${BQ_STATUS})." >&2
fi

echo ""
echo "Catatan tambahan (opsional, cek manual bila ada image/log lama):"
echo "  - Artifact Registry: gcloud artifacts repositories list --project=${PROJECT_ID} --location=${REGION}"
echo "  - Cloud Build/GCS  : gsutil ls -p ${PROJECT_ID}"
echo "Selesai."
