#!/usr/bin/env bash
# Safely deletes all GCP resources created for the Kemenkum SOP RAG Agent
# to avoid ongoing billing. Compatible with Git Bash (Windows), Linux, and macOS.
#
# Usage:
#   ./scripts/cleanup_gcp.sh --project-id <PROJECT_ID> --dry-run
#   ./scripts/cleanup_gcp.sh --project-id <PROJECT_ID>
#   ./scripts/cleanup_gcp.sh -p <PROJECT_ID> -y

set -euo pipefail

PROJECT_ID=""
REGION="asia-southeast2"
ENGINE_DISPLAY_NAME="bq-rag-agent"
BQ_DATASET="kemenkum_sop_rag"
SYNC_JOB_NAME="kemenkum-sop-sync"
SCHEDULER_NAME="kemenkum-sop-sync-weekly"
SYNC_SA_NAME="kemenkum-sop-sync-sa"
ARTIFACT_REPO="kemenkum-sop"
ALERT_POLICY_NAME="Kemenkum SOP Sync Job - Failure or Circuit Breaker Alert"
ALERT_CHANNEL_NAME="Kemenkum SOP Sync Alerts"
DRY_RUN=false
AUTO_YES=false

usage() {
  cat <<'EOF'
Usage: ./scripts/cleanup_gcp.sh [OPTIONS]

Options:
  -p, --project-id <ID>     GCP Project ID (default: active gcloud project)
  -r, --region <REGION>     Region for Agent Runtime / Cloud Run / Scheduler (default: asia-southeast2)
  -e, --engine-name <NAME>  Reasoning Engine displayName (default: bq-rag-agent)
  -d, --dataset <DATASET>   BigQuery dataset ID (default: kemenkum_sop_rag)
      --sync-job <NAME>     Cloud Run Job name (default: kemenkum-sop-sync)
      --scheduler <NAME>    Cloud Scheduler job name (default: kemenkum-sop-sync-weekly)
      --repo <NAME>         Artifact Registry repo name (default: kemenkum-sop)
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
    --sync-job)
      SYNC_JOB_NAME="${2:-}"
      shift 2
      ;;
    --scheduler)
      SCHEDULER_NAME="${2:-}"
      shift 2
      ;;
    --repo)
      ARTIFACT_REPO="${2:-}"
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

SYNC_SA_EMAIL="${SYNC_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

echo "=== Kemenkum SOP RAG Agent — GCP Cleanup (Git Bash) ==="
echo "Project  : ${PROJECT_ID}"
echo "Region   : ${REGION}"
echo "Engine   : ${ENGINE_DISPLAY_NAME}"
echo "Dataset  : ${BQ_DATASET}"
echo "SyncJob  : ${SYNC_JOB_NAME}"
echo "Scheduler: ${SCHEDULER_NAME}"
echo "SyncSA   : ${SYNC_SA_EMAIL}"
echo "AR Repo  : ${ARTIFACT_REPO}"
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
echo "[1/8] Memeriksa Agent Runtime (reasoning engine) '${ENGINE_DISPLAY_NAME}'..."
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
echo "[2/8] Memeriksa Agent Registry..."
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

# 3. Delete Cloud Scheduler job
echo "[3/8] Memeriksa Cloud Scheduler '${SCHEDULER_NAME}'..."
if gcloud scheduler jobs describe "$SCHEDULER_NAME" --location="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus Cloud Scheduler job: ${SCHEDULER_NAME}"
  else
    echo "  Menghapus Cloud Scheduler job: ${SCHEDULER_NAME} ..."
    gcloud scheduler jobs delete "$SCHEDULER_NAME" --location="$REGION" --project="$PROJECT_ID" --quiet
  fi
else
  echo "  Cloud Scheduler job '${SCHEDULER_NAME}' tidak ditemukan."
fi

# 4. Delete Cloud Run Job
echo "[4/8] Memeriksa Cloud Run Job '${SYNC_JOB_NAME}'..."
if gcloud run jobs describe "$SYNC_JOB_NAME" --region="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus Cloud Run Job: ${SYNC_JOB_NAME}"
  else
    echo "  Menghapus Cloud Run Job: ${SYNC_JOB_NAME} ..."
    gcloud run jobs delete "$SYNC_JOB_NAME" --region="$REGION" --project="$PROJECT_ID" --quiet
  fi
else
  echo "  Cloud Run Job '${SYNC_JOB_NAME}' tidak ditemukan."
fi

# 5. Delete Cloud Monitoring Alert Policy, Notification Channel & Sync Service Account
echo "[5/8] Memeriksa Monitoring Alert Policy, Notification Channel & IAM SA..."
POLICIES="$(gcloud monitoring policies list --project="$PROJECT_ID" --filter="displayName=\"${ALERT_POLICY_NAME}\"" --format="value(name)" 2>/dev/null | tr -d '\r' || true)"
if [[ -z "$POLICIES" ]]; then
  echo "  Alert policy '${ALERT_POLICY_NAME}' tidak ditemukan."
else
  while IFS= read -r POLICY_NAME; do
    [[ -z "$POLICY_NAME" ]] && continue
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "  [DRY-RUN] Akan menghapus alert policy: ${POLICY_NAME}"
    else
      echo "  Menghapus alert policy: ${POLICY_NAME} ..."
      gcloud monitoring policies delete "$POLICY_NAME" --project="$PROJECT_ID" --quiet
    fi
  done <<< "$POLICIES"
fi

CHANNELS="$(gcloud beta monitoring channels list --project="$PROJECT_ID" --filter="displayName=\"${ALERT_CHANNEL_NAME}\"" --format="value(name)" 2>/dev/null | tr -d '\r' || true)"
if [[ -z "$CHANNELS" ]]; then
  echo "  Notification channel '${ALERT_CHANNEL_NAME}' tidak ditemukan."
else
  while IFS= read -r CHANNEL_NAME; do
    [[ -z "$CHANNEL_NAME" ]] && continue
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "  [DRY-RUN] Akan menghapus notification channel: ${CHANNEL_NAME}"
    else
      echo "  Menghapus notification channel: ${CHANNEL_NAME} ..."
      gcloud beta monitoring channels delete "$CHANNEL_NAME" --project="$PROJECT_ID" --quiet
    fi
  done <<< "$CHANNELS"
fi

if gcloud iam service-accounts describe "$SYNC_SA_EMAIL" --project="$PROJECT_ID" >/dev/null 2>&1; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus service account: ${SYNC_SA_EMAIL}"
  else
    echo "  Menghapus service account: ${SYNC_SA_EMAIL} ..."
    gcloud iam service-accounts delete "$SYNC_SA_EMAIL" --project="$PROJECT_ID" --quiet
  fi
else
  echo "  Service account '${SYNC_SA_EMAIL}' tidak ditemukan."
fi

# 6. Delete Artifact Registry repository used for sync job images
echo "[6/8] Memeriksa Artifact Registry repository '${ARTIFACT_REPO}'..."
if gcloud artifacts repositories describe "$ARTIFACT_REPO" --location="$REGION" --project="$PROJECT_ID" >/dev/null 2>&1; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus Artifact Registry repository: ${ARTIFACT_REPO} (${REGION})"
  else
    echo "  Menghapus Artifact Registry repository: ${ARTIFACT_REPO} (${REGION}) ..."
    gcloud artifacts repositories delete "$ARTIFACT_REPO" --location="$REGION" --project="$PROJECT_ID" --quiet
  fi
else
  echo "  Artifact Registry repository '${ARTIFACT_REPO}' tidak ditemukan."
fi

# 7. Delete BigQuery dataset (tables + ingestion_runs + SEARCH INDEX) via BigQuery REST API
# (avoids Git Bash / MSYS path-conversion issues with the Windows `bq` shim)
echo "[7/8] Memeriksa dataset BigQuery '${PROJECT_ID}:${BQ_DATASET}'..."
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

# 8. Delete local deployment_metadata.json so the next deploy creates a fresh engine
echo "[8/8] Memeriksa file lokal 'deployment_metadata.json'..."
if [[ -f "deployment_metadata.json" ]]; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "  [DRY-RUN] Akan menghapus file lokal: deployment_metadata.json"
  else
    rm -f "deployment_metadata.json"
    echo "  File lokal deployment_metadata.json berhasil dihapus."
  fi
else
  echo "  File 'deployment_metadata.json' tidak ditemukan."
fi

echo ""
echo "Catatan tambahan (opsional, cek manual bila ada image/log lama):"
echo "  - Artifact Registry: gcloud artifacts repositories list --project=${PROJECT_ID} --location=${REGION}"
echo "  - Cloud Build/GCS  : gsutil ls -p ${PROJECT_ID}"
echo "Selesai."
