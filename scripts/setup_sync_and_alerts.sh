#!/usr/bin/env bash
# Setup production scheduled delta sync (Cloud Run Job + Cloud Scheduler + Cloud Monitoring Alerting)
# Usage:
#   ./scripts/setup_sync_and_alerts.sh --project-id <PROJECT_ID> --alert-email <EMAIL> --dry-run
#   ./scripts/setup_sync_and_alerts.sh --project-id <PROJECT_ID> --image <IMAGE_URI> --alert-email <EMAIL>

set -euo pipefail

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-}"
REGION="${GCP_REGION:-asia-southeast2}"
JOB_NAME="kemenkum-sop-sync"
REPO_NAME="${ARTIFACT_REPO:-kemenkum-sop}"
SCHEDULER_NAME="kemenkum-sop-sync-weekly"
SCHEDULE="0 2 * * 0"   # Every Sunday at 02:00 WIB (Asia/Jakarta)
TIMEZONE="Asia/Jakarta"
IMAGE_URI="${SYNC_IMAGE_URI:-}"
ALERT_EMAIL=""
DATASET="${BIGQUERY_DATASET:-kemenkum_sop_rag}"
DRY_RUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--project-id) PROJECT_ID="$2"; shift 2 ;;
    -r|--region) REGION="$2"; shift 2 ;;
    --job-name) JOB_NAME="$2"; shift 2 ;;
    --schedule) SCHEDULE="$2"; shift 2 ;;
    --image) IMAGE_URI="$2"; shift 2 ;;
    --alert-email) ALERT_EMAIL="$2"; shift 2 ;;
    --dataset) DATASET="$2"; shift 2 ;;
    --dry-run) DRY_RUN=true; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$PROJECT_ID" ]]; then
  echo "Error: --project-id wajib diisi." >&2
  exit 1
fi

DEFAULT_IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${JOB_NAME}:latest"
IMAGE_URI="${IMAGE_URI:-$DEFAULT_IMAGE_URI}"

run_cmd() {
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[DRY-RUN] $*"
  else
    echo "[RUN] $*"
    "$@"
  fi
}

echo "=== Production Sync & Alerting Setup ==="
echo "Project : $PROJECT_ID"
echo "Region  : $REGION"
echo "Job     : $JOB_NAME"
echo "Image   : $IMAGE_URI"
echo "Schedule: $SCHEDULE ($TIMEZONE)"
echo "Dataset : $DATASET"
echo "Dry-run : $DRY_RUN"
echo ""

SA_NAME="kemenkum-sop-sync-sa"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

# 1. Enable required APIs
run_cmd gcloud services enable \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  run.googleapis.com \
  cloudscheduler.googleapis.com \
  monitoring.googleapis.com \
  --project "$PROJECT_ID"

# 2. Dedicated least-privilege Service Account (idempotent)
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[DRY-RUN] Ensure service account $SA_EMAIL exists"
elif gcloud iam service-accounts describe "$SA_EMAIL" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "[SKIP] Service account sudah ada: $SA_EMAIL"
else
  run_cmd gcloud iam service-accounts create "$SA_NAME" \
    --display-name "Kemenkum SOP Sync Job SA" \
    --project "$PROJECT_ID"
fi

run_cmd gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:${SA_EMAIL}" \
  --role "roles/bigquery.jobUser" \
  --condition=None

run_cmd gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:${SA_EMAIL}" \
  --role "roles/bigquery.dataEditor" \
  --condition=None

run_cmd gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:${SA_EMAIL}" \
  --role "roles/aiplatform.user" \
  --condition=None

# 3. Ensure Artifact Registry repo & container image exist
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[DRY-RUN] Ensure Artifact Registry repo $REPO_NAME exists in $REGION"
  echo "[DRY-RUN] Build & push image $IMAGE_URI via gcloud builds submit if missing"
else
  if gcloud artifacts repositories describe "$REPO_NAME" --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "[SKIP] Artifact Registry repo sudah ada: $REPO_NAME ($REGION)"
  else
    run_cmd gcloud artifacts repositories create "$REPO_NAME" \
      --repository-format=docker \
      --location "$REGION" \
      --description "Kemenkum SOP RAG sync container images" \
      --project "$PROJECT_ID"
  fi

  if gcloud artifacts docker images describe "$IMAGE_URI" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "[SKIP] Container image sudah ada: $IMAGE_URI"
  else
    run_cmd gcloud builds submit \
      --tag "$IMAGE_URI" \
      --project "$PROJECT_ID" \
      .
  fi
fi

# 4. Cloud Run Job running delta sync with lifecycle soft-delete + circuit breaker
run_cmd gcloud run jobs deploy "$JOB_NAME" \
  --image "$IMAGE_URI" \
  --region "$REGION" \
  --project "$PROJECT_ID" \
  --service-account "$SA_EMAIL" \
  --max-retries 2 \
  --task-timeout 900s \
  --set-env-vars "GOOGLE_GENAI_USE_VERTEXAI=TRUE,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=global,EMBEDDING_LOCATION=us-central1,BIGQUERY_DATASET=${DATASET},BIGQUERY_LOCATION=${REGION}" \
  --command "python" \
  --args="-m,ingestion.pipeline,--max-docs,50,--sync-lifecycle,--skip-schema"

# 5. Cloud Scheduler trigger (create or update)
JOB_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${JOB_NAME}:run"
if [[ "$DRY_RUN" == "true" ]]; then
  echo "[DRY-RUN] gcloud scheduler jobs create|update http $SCHEDULER_NAME --location $REGION --schedule '$SCHEDULE' --time-zone $TIMEZONE --uri $JOB_URI"
elif gcloud scheduler jobs describe "$SCHEDULER_NAME" --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  run_cmd gcloud scheduler jobs update http "$SCHEDULER_NAME" \
    --location "$REGION" \
    --project "$PROJECT_ID" \
    --schedule "$SCHEDULE" \
    --time-zone "$TIMEZONE" \
    --uri "$JOB_URI" \
    --http-method POST \
    --oauth-service-account-email "$SA_EMAIL"
else
  run_cmd gcloud scheduler jobs create http "$SCHEDULER_NAME" \
    --location "$REGION" \
    --project "$PROJECT_ID" \
    --schedule "$SCHEDULE" \
    --time-zone "$TIMEZONE" \
    --uri "$JOB_URI" \
    --http-method POST \
    --oauth-service-account-email "$SA_EMAIL"
fi

# 6. Cloud Monitoring email notification channel & alert policy
if [[ -n "$ALERT_EMAIL" ]]; then
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[DRY-RUN] Create email notification channel for $ALERT_EMAIL"
    echo "[DRY-RUN] gcloud monitoring policies create --policy-from-file=infra/alert_policy.json --project=$PROJECT_ID"
    echo "[DRY-RUN] gcloud monitoring policies create --policy-from-file=infra/alert_policy_circuit_breaker.json --project=$PROJECT_ID"
  else
    ACCESS_TOKEN="$(gcloud auth print-access-token)"
    CHANNEL_NAME="$(ACCESS_TOKEN="$ACCESS_TOKEN" PROJECT_ID="$PROJECT_ID" ALERT_EMAIL="$ALERT_EMAIL" python - <<'PY'
import json
import os
import urllib.request

project_id = os.environ["PROJECT_ID"]
email = os.environ["ALERT_EMAIL"]
token = os.environ["ACCESS_TOKEN"]
display_name = "Kemenkum SOP Sync Alerts"
base_url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/notificationChannels"
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

# Reuse existing channel if already created (idempotent)
list_req = urllib.request.Request(base_url, headers=headers)
with urllib.request.urlopen(list_req) as resp:
    existing = json.loads(resp.read().decode("utf-8")).get("notificationChannels", [])
for ch in existing:
    if (
        ch.get("type") == "email"
        and ch.get("displayName") == display_name
        and ch.get("labels", {}).get("email_address") == email
    ):
        print(ch["name"])
        raise SystemExit(0)

payload = json.dumps({
    "type": "email",
    "displayName": display_name,
    "labels": {"email_address": email},
}).encode("utf-8")
create_req = urllib.request.Request(base_url, data=payload, headers=headers, method="POST")
with urllib.request.urlopen(create_req) as resp:
    created = json.loads(resp.read().decode("utf-8"))
print(created["name"])
PY
)"
    echo "Notification channel: $CHANNEL_NAME"
    for SRC_POLICY in infra/alert_policy.json infra/alert_policy_circuit_breaker.json; do
      TMP_POLICY="./.tmp_alert_policy_$$.json"
      SRC_POLICY="$SRC_POLICY" POLICY_FILE="$TMP_POLICY" CHANNEL_NAME="$CHANNEL_NAME" python - <<'PY'
import json
import os
from pathlib import Path

policy = json.loads(Path(os.environ["SRC_POLICY"]).read_text(encoding="utf-8"))
policy["notificationChannels"] = [os.environ["CHANNEL_NAME"]]
Path(os.environ["POLICY_FILE"]).write_text(json.dumps(policy, indent=2), encoding="utf-8")
PY
      gcloud monitoring policies create --policy-from-file="$TMP_POLICY" --project="$PROJECT_ID"
      rm -f "$TMP_POLICY"
    done
  fi
else
  echo "[SKIP] --alert-email belum diisi; lewati pembuatan channel & alert policy."
fi

echo ""
echo "Selesai. Verifikasi alert policy di Google Cloud Console > Monitoring > Alerting."
