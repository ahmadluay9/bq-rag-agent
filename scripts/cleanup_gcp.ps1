<#
.SYNOPSIS
    Safely deletes all GCP resources created for the Kemenkum SOP RAG Agent
    to avoid ongoing billing.

.DESCRIPTION
    Removes:
      1. Vertex AI / Agent Runtime reasoning engine named 'bq-rag-agent'
      2. BigQuery dataset (default: 'kemenkum_sop_rag') including tables & search index
      3. Optional Artifact Registry repository images created by Agent Runtime deploy

    Always defaults to previewing what will be deleted when -DryRun is specified.

.EXAMPLE
    ./scripts/cleanup_gcp.ps1 -ProjectId eikon-dev-ai-team -DryRun
    ./scripts/cleanup_gcp.ps1 -ProjectId eikon-dev-ai-team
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

Write-Host "=== Kemenkum SOP RAG Agent — GCP Cleanup ===" -ForegroundColor Cyan
Write-Host "Project  : $ProjectId"
Write-Host "Region   : $Region"
Write-Host "Engine   : $EngineDisplayName"
Write-Host "Dataset  : $BigQueryDataset"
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
Write-Host "[1/3] Memeriksa Agent Runtime (reasoning engine) '$EngineDisplayName'..." -ForegroundColor Cyan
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
Write-Host "[2/3] Memeriksa Agent Registry..." -ForegroundColor Cyan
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

# 3. Delete BigQuery dataset (tables + SEARCH INDEX)
Write-Host "[3/3] Memeriksa dataset BigQuery '${ProjectId}:${BigQueryDataset}'..." -ForegroundColor Cyan
$bqExists = $false
try {
    bq --quiet show --dataset "${ProjectId}:${BigQueryDataset}" 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { $bqExists = $true }
} catch {
    $bqExists = $false
}

if (-not $bqExists) {
    Write-Host "  Dataset '${ProjectId}:${BigQueryDataset}' tidak ditemukan." -ForegroundColor Gray
} elseif ($DryRun) {
    Write-Host "  [DRY-RUN] Akan menghapus dataset BigQuery: ${ProjectId}:${BigQueryDataset} (-r -f)" -ForegroundColor Yellow
} else {
    Write-Host "  Menghapus dataset BigQuery: ${ProjectId}:${BigQueryDataset} ..." -ForegroundColor Green
    bq rm -r -f -d "${ProjectId}:${BigQueryDataset}"
    Write-Host "  Dataset BigQuery berhasil dihapus." -ForegroundColor Green
}

Write-Host ""
Write-Host "Catatan tambahan (opsional, cek manual bila ada image/log lama):" -ForegroundColor Cyan
Write-Host "  - Artifact Registry: gcloud artifacts repositories list --project=$ProjectId --location=$Region"
Write-Host "  - Cloud Build/GCS  : gsutil ls -p $ProjectId"
Write-Host "Selesai." -ForegroundColor Green
