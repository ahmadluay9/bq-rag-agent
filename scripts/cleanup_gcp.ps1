<#
.SYNOPSIS
    Safely deletes all GCP resources created for the Kemenkum SOP RAG Agent
    to avoid ongoing billing.

.DESCRIPTION
    Removes:
      1. Vertex AI / Agent Runtime reasoning engine named 'bq-rag-agent'
      2. Agent Registry entries matching 'bq-rag-agent'
      3. Cloud Scheduler job ('kemenkum-sop-sync-weekly')
      4. Cloud Run Job ('kemenkum-sop-sync')
      5. Cloud Monitoring Alert Policy, Notification Channel & Sync Service Account
      6. Artifact Registry repository ('kemenkum-sop')
      7. BigQuery dataset ('kemenkum_sop_rag') including sop_chunks, ingestion_runs & search index
      8. Local 'deployment_metadata.json' so the next deploy creates a fresh engine

    Always defaults to previewing what will be deleted when -DryRun is specified.

.EXAMPLE
    ./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID> -DryRun
    ./scripts/cleanup_gcp.ps1 -ProjectId <PROJECT_ID>
#>

[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $false)]
    [string]$ProjectId = "",

    [Parameter(Mandatory = $false)]
    [string]$Region = "asia-southeast2",

    [Parameter(Mandatory = $false)]
    [string]$EngineDisplayName = "bq-rag-agent",

    [Parameter(Mandatory = $false)]
    [string]$BigQueryDataset = "kemenkum_sop_rag",

    [Parameter(Mandatory = $false)]
    [string]$SyncJobName = "kemenkum-sop-sync",

    [Parameter(Mandatory = $false)]
    [string]$SchedulerName = "kemenkum-sop-sync-weekly",

    [Parameter(Mandatory = $false)]
    [string]$SyncServiceAccount = "kemenkum-sop-sync-sa",

    [Parameter(Mandatory = $false)]
    [string]$ArtifactRepo = "kemenkum-sop",

    [Parameter(Mandatory = $false)]
    [string]$AlertPolicyName = "Kemenkum SOP Sync Job - Failure or Circuit Breaker Alert",

    [Parameter(Mandatory = $false)]
    [string]$AlertChannelName = "Kemenkum SOP Sync Alerts",

    [Parameter(Mandatory = $false)]
    [switch]$DryRun,

    [Parameter(Mandatory = $false)]
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

if (-not $ProjectId) {
    $ProjectId = (gcloud config get-value project 2>$null).Trim()
}
if (-not $ProjectId) {
    throw "ProjectId tidak ditemukan. Berikan parameter -ProjectId <PROJECT_ID>."
}

$SyncSaEmail = "${SyncServiceAccount}@${ProjectId}.iam.gserviceaccount.com"

Write-Host "=== Kemenkum SOP RAG Agent — GCP Cleanup ===" -ForegroundColor Cyan
Write-Host "Project  : $ProjectId"
Write-Host "Region   : $Region"
Write-Host "Engine   : $EngineDisplayName"
Write-Host "Dataset  : $BigQueryDataset"
Write-Host "SyncJob  : $SyncJobName"
Write-Host "Scheduler: $SchedulerName"
Write-Host "SyncSA   : $SyncSaEmail"
Write-Host "AR Repo  : $ArtifactRepo"
Write-Host "DryRun   : $DryRun"
Write-Host ""

if (-not $DryRun -and -not $Yes) {
    $confirm = Read-Host "Hapus SEMUA resource di atas pada project '$ProjectId'? Ketik 'HAPUS' untuk melanjutkan"
    if ($confirm -ne "HAPUS") {
        Write-Host "Dibatalkan oleh pengguna." -ForegroundColor Yellow
        exit 0
    }
}

# 1. Delete Agent Runtime (Reasoning Engine) matching display name
Write-Host "[1/8] Memeriksa Agent Runtime (reasoning engine) '$EngineDisplayName'..." -ForegroundColor Cyan
$token = (gcloud auth print-access-token).Trim()
$listUrl = "https://$Region-aiplatform.googleapis.com/v1/projects/$ProjectId/locations/$Region/reasoningEngines"

try {
    $enginesResp = Invoke-RestMethod -Method Get -Uri $listUrl -Headers @{ Authorization = "Bearer $token" }
    $engines = @($enginesResp.reasoningEngines | Where-Object { $_.displayName -eq $EngineDisplayName })
    if ($engines.Count -eq 0) {
        Write-Host "  Tidak ada reasoning engine dengan displayName '$EngineDisplayName'." -ForegroundColor Gray
    }
    foreach ($eng in $engines) {
        $name = $eng.name
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus engine: $name" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus engine: $name ..." -ForegroundColor Green
            $delUrl = "https://$Region-aiplatform.googleapis.com/v1/$($name)?force=true"
            Invoke-RestMethod -Method Delete -Uri $delUrl -Headers @{ Authorization = "Bearer $token" } | Out-Null
            Write-Host "  Permintaan hapus engine terkirim." -ForegroundColor Green
        }
    }
} catch {
    Write-Warning "Gagal memeriksa/menghapus reasoning engine: $($_.Exception.Message)"
}

# 2. Check Agent Registry entry (auto-managed with Agent Runtime; attempt delete if present)
Write-Host "[2/8] Memeriksa Agent Registry..." -ForegroundColor Cyan
try {
    $arOutput = gcloud agent-registry agents list --project=$ProjectId --location=$Region --format="value(name)" 2>$null
    $matching = @($arOutput | Where-Object { $_ -like "*$EngineDisplayName*" })
    if ($matching.Count -eq 0) {
        Write-Host "  Tidak ada entri Agent Registry yang cocok (biasanya terhapus otomatis bersama engine)." -ForegroundColor Gray
    }
    foreach ($agentName in $matching) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus entri Agent Registry: $agentName" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus entri Agent Registry: $agentName ..." -ForegroundColor Green
            gcloud agent-registry agents delete $agentName --project=$ProjectId --location=$Region --quiet
        }
    }
} catch {
    Write-Host "  Lewati pengecekan Agent Registry (periksa manual jika perlu): $($_.Exception.Message)" -ForegroundColor Gray
}

# 3. Delete Cloud Scheduler job
Write-Host "[3/8] Memeriksa Cloud Scheduler '$SchedulerName'..." -ForegroundColor Cyan
try {
    gcloud scheduler jobs describe $SchedulerName --location=$Region --project=$ProjectId 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus Cloud Scheduler job: $SchedulerName" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus Cloud Scheduler job: $SchedulerName ..." -ForegroundColor Green
            gcloud scheduler jobs delete $SchedulerName --location=$Region --project=$ProjectId --quiet
        }
    } else {
        Write-Host "  Cloud Scheduler job '$SchedulerName' tidak ditemukan." -ForegroundColor Gray
    }
} catch {
    Write-Host "  Cloud Scheduler job '$SchedulerName' tidak ditemukan atau tidak dapat diperiksa." -ForegroundColor Gray
}

# 4. Delete Cloud Run Job
Write-Host "[4/8] Memeriksa Cloud Run Job '$SyncJobName'..." -ForegroundColor Cyan
try {
    gcloud run jobs describe $SyncJobName --region=$Region --project=$ProjectId 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus Cloud Run Job: $SyncJobName" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus Cloud Run Job: $SyncJobName ..." -ForegroundColor Green
            gcloud run jobs delete $SyncJobName --region=$Region --project=$ProjectId --quiet
        }
    } else {
        Write-Host "  Cloud Run Job '$SyncJobName' tidak ditemukan." -ForegroundColor Gray
    }
} catch {
    Write-Host "  Cloud Run Job '$SyncJobName' tidak ditemukan atau tidak dapat diperiksa." -ForegroundColor Gray
}

# 5. Delete Cloud Monitoring Alert Policy, Notification Channel & Sync Service Account
Write-Host "[5/8] Memeriksa Monitoring Alert Policy, Notification Channel & IAM SA..." -ForegroundColor Cyan
try {
    $policies = @(gcloud monitoring policies list --project=$ProjectId --filter="displayName=`"$AlertPolicyName`"" --format="value(name)" 2>$null | Where-Object { $_ })
    if ($policies.Count -eq 0) {
        Write-Host "  Alert policy '$AlertPolicyName' tidak ditemukan." -ForegroundColor Gray
    }
    foreach ($policyName in $policies) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus alert policy: $policyName" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus alert policy: $policyName ..." -ForegroundColor Green
            gcloud monitoring policies delete $policyName --project=$ProjectId --quiet
        }
    }
} catch {
    Write-Host "  Lewati pengecekan alert policy: $($_.Exception.Message)" -ForegroundColor Gray
}

try {
    $channels = @(gcloud beta monitoring channels list --project=$ProjectId --filter="displayName=`"$AlertChannelName`"" --format="value(name)" 2>$null | Where-Object { $_ })
    if ($channels.Count -eq 0) {
        Write-Host "  Notification channel '$AlertChannelName' tidak ditemukan." -ForegroundColor Gray
    }
    foreach ($channelName in $channels) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus notification channel: $channelName" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus notification channel: $channelName ..." -ForegroundColor Green
            gcloud beta monitoring channels delete $channelName --project=$ProjectId --quiet
        }
    }
} catch {
    Write-Host "  Lewati pengecekan notification channel: $($_.Exception.Message)" -ForegroundColor Gray
}

try {
    gcloud iam service-accounts describe $SyncSaEmail --project=$ProjectId 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus service account: $SyncSaEmail" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus service account: $SyncSaEmail ..." -ForegroundColor Green
            gcloud iam service-accounts delete $SyncSaEmail --project=$ProjectId --quiet
        }
    } else {
        Write-Host "  Service account '$SyncSaEmail' tidak ditemukan." -ForegroundColor Gray
    }
} catch {
    Write-Host "  Service account '$SyncSaEmail' tidak ditemukan atau tidak dapat diperiksa." -ForegroundColor Gray
}

# 6. Delete Artifact Registry repository used for sync job images
Write-Host "[6/8] Memeriksa Artifact Registry repository '$ArtifactRepo'..." -ForegroundColor Cyan
try {
    gcloud artifacts repositories describe $ArtifactRepo --location=$Region --project=$ProjectId 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        if ($DryRun) {
            Write-Host "  [DRY-RUN] Akan menghapus Artifact Registry repository: $ArtifactRepo ($Region)" -ForegroundColor Yellow
        } else {
            Write-Host "  Menghapus Artifact Registry repository: $ArtifactRepo ($Region) ..." -ForegroundColor Green
            gcloud artifacts repositories delete $ArtifactRepo --location=$Region --project=$ProjectId --quiet
        }
    } else {
        Write-Host "  Artifact Registry repository '$ArtifactRepo' tidak ditemukan." -ForegroundColor Gray
    }
} catch {
    Write-Host "  Artifact Registry repository '$ArtifactRepo' tidak ditemukan atau tidak dapat diperiksa." -ForegroundColor Gray
}

# 7. Delete BigQuery dataset (tables + ingestion_runs + SEARCH INDEX) via REST API
Write-Host "[7/8] Memeriksa dataset BigQuery '${ProjectId}:${BigQueryDataset}'..." -ForegroundColor Cyan
$bqUrl = "https://bigquery.googleapis.com/bigquery/v2/projects/$ProjectId/datasets/$BigQueryDataset"
$bqExists = $false
try {
    Invoke-RestMethod -Method Get -Uri $bqUrl -Headers @{ Authorization = "Bearer $token" } | Out-Null
    $bqExists = $true
} catch {
    $statusCode = $_.Exception.Response.StatusCode.value__
    if ($statusCode -eq 404) {
        $bqExists = $false
    } else {
        Write-Warning "Gagal memeriksa dataset BigQuery '${ProjectId}:${BigQueryDataset}': $($_.Exception.Message)"
        $bqExists = $false
    }
}

if (-not $bqExists) {
    Write-Host "  Dataset '${ProjectId}:${BigQueryDataset}' tidak ditemukan." -ForegroundColor Gray
} elseif ($DryRun) {
    Write-Host "  [DRY-RUN] Akan menghapus dataset BigQuery: ${ProjectId}:${BigQueryDataset} (deleteContents=true)" -ForegroundColor Yellow
} else {
    Write-Host "  Menghapus dataset BigQuery: ${ProjectId}:${BigQueryDataset} ..." -ForegroundColor Green
    Invoke-RestMethod -Method Delete -Uri "${bqUrl}?deleteContents=true" -Headers @{ Authorization = "Bearer $token" } | Out-Null
    Write-Host "  Dataset BigQuery berhasil dihapus." -ForegroundColor Green
}

# 8. Delete local deployment_metadata.json so the next deploy creates a fresh engine
Write-Host "[8/8] Memeriksa file lokal 'deployment_metadata.json'..." -ForegroundColor Cyan
if (Test-Path "deployment_metadata.json") {
    if ($DryRun) {
        Write-Host "  [DRY-RUN] Akan menghapus file lokal: deployment_metadata.json" -ForegroundColor Yellow
    } else {
        Remove-Item -Path "deployment_metadata.json" -Force
        Write-Host "  File lokal deployment_metadata.json berhasil dihapus." -ForegroundColor Green
    }
} else {
    Write-Host "  File 'deployment_metadata.json' tidak ditemukan." -ForegroundColor Gray
}

Write-Host ""
Write-Host "Catatan tambahan (opsional, cek manual bila ada image/log lama):" -ForegroundColor Cyan
Write-Host "  - Artifact Registry: gcloud artifacts repositories list --project=$ProjectId --location=$Region"
Write-Host "  - Cloud Build/GCS  : gsutil ls -p $ProjectId"
Write-Host "Selesai." -ForegroundColor Green
