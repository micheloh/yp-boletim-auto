<#
.SYNOPSIS
    Provisionamento completo e idempotente no Google Cloud via PowerShell (Windows).
    Configura APIs, IAM de menor privilegio, Secret Manager, Artifact Registry,
    Cloud Build, Cloud Run Job e Cloud Scheduler (sexta-feira 20h America/Sao_Paulo).

.EXAMPLE
    .\deploy\setup_gcp.ps1
    .\deploy\setup_gcp.ps1 -SyncSecrets
#>

[CmdletBinding()]
param(
    [switch]$SyncSecrets,
    [string]$EnvFile = ".env"
)

$ErrorActionPreference = "Stop"

function Import-DotEnv {
    param([string]$Path)
    $map = @{}
    if (Test-Path $Path) {
        foreach ($rawLine in Get-Content -Path $Path -Encoding UTF8) {
            $line = $rawLine.Trim()
            if (-not $line -or $line.StartsWith("#")) { continue }
            $idx = $line.IndexOf("=")
            if ($idx -lt 1) { continue }
            $key = $line.Substring(0, $idx).Trim()
            $val = $line.Substring($idx + 1).Trim()
            if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
                $val = $val.Substring(1, $val.Length - 2)
            }
            $map[$key] = $val
        }
    }
    return $map
}

function Get-ConfigValue {
    param([hashtable]$DotEnv, [string]$Key, [string]$Default = "")
    if ($DotEnv.ContainsKey($Key) -and $DotEnv[$Key]) { return $DotEnv[$Key] }
    $envVal = [Environment]::GetEnvironmentVariable($Key)
    if ($envVal) { return $envVal }
    return $Default
}

$cfg = Import-DotEnv -Path $EnvFile

$ProjectId          = Get-ConfigValue $cfg "GCP_PROJECT_ID"
$Region             = Get-ConfigValue $cfg "GCP_REGION" "us-central1"
$ServiceAccountName = Get-ConfigValue $cfg "SERVICE_ACCOUNT_NAME" "automacao"
$SaEmail            = Get-ConfigValue $cfg "GCP_SERVICE_ACCOUNT_EMAIL" "$ServiceAccountName@$ProjectId.iam.gserviceaccount.com"

$ArtifactRepo       = Get-ConfigValue $cfg "ARTIFACT_REPO" "boletim-repo"
$JobName            = Get-ConfigValue $cfg "JOB_NAME" "ypcom-boletim-auto"
$SchedulerName      = Get-ConfigValue $cfg "SCHEDULER_NAME" "yp-boletim-semanal"
$CronSchedule       = Get-ConfigValue $cfg "CRON_SCHEDULE" "0 20 * * 5"
$Timezone           = Get-ConfigValue $cfg "TZ" "America/Sao_Paulo"

if (-not $ProjectId -or $ProjectId -eq "seu-projeto-gcp") {
    throw "Defina um GCP_PROJECT_ID valido no arquivo $EnvFile."
}

$requiredKeys = @(
    "CANVA_CLIENT_ID",
    "CANVA_CLIENT_SECRET",
    "CANVA_REFRESH_TOKEN",
    "CANVA_DESIGN_ID",
    "DRIVE_HISTORY_FOLDER_ID",
    "DRIVE_SITE_FILE_ID",
    "NOTIFY_EMAIL_TO",
    "SENDER_EMAIL"
)
foreach ($req in $requiredKeys) {
    $v = Get-ConfigValue $cfg $req
    if (-not $v) {
        throw "Variavel obrigatoria '$req' vazia ou ausente em $EnvFile."
    }
}

$CanvaPageKr        = Get-ConfigValue $cfg "CANVA_PAGE_KR" "1"
$CanvaPagePt        = Get-ConfigValue $cfg "CANVA_PAGE_PT" "2"
$CanvaExportQuality = Get-ConfigValue $cfg "CANVA_EXPORT_QUALITY" "pro"
$CanvaExportWidth   = Get-ConfigValue $cfg "CANVA_EXPORT_WIDTH" "5000"
$DriveSiteFolderId  = Get-ConfigValue $cfg "DRIVE_SITE_FOLDER_ID" ""

$ImageUri = "$Region-docker.pkg.dev/$ProjectId/$ArtifactRepo/${JobName}:latest"

Write-Host "==> Projeto: $ProjectId | Regiao: $Region" -ForegroundColor Cyan
Write-Host "==> Service Account: $SaEmail" -ForegroundColor Cyan

Write-Host "==> [1/6] Habilitando APIs necessarias..." -ForegroundColor Yellow
gcloud services enable `
    run.googleapis.com `
    cloudbuild.googleapis.com `
    artifactregistry.googleapis.com `
    cloudscheduler.googleapis.com `
    secretmanager.googleapis.com `
    iamcredentials.googleapis.com `
    drive.googleapis.com `
    gmail.googleapis.com `
    --project=$ProjectId
if ($LASTEXITCODE -ne 0) { throw "Falha ao habilitar APIs." }

Write-Host "==> [2/6] Garantindo Service Account e permissao signBlob (DWD)..." -ForegroundColor Yellow
$ErrorActionPreference = "Continue"
gcloud iam service-accounts describe $SaEmail --project=$ProjectId *>$null
$saExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

if (-not $saExists) {
    gcloud iam service-accounts create $ServiceAccountName `
        --display-name="Automacao Boletim Semanal" `
        --project=$ProjectId
    if ($LASTEXITCODE -ne 0) { throw "Falha ao criar Service Account." }
}

gcloud iam service-accounts add-iam-policy-binding $SaEmail `
    --member="serviceAccount:$SaEmail" `
    --role="roles/iam.serviceAccountTokenCreator" `
    --project=$ProjectId | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Falha ao configurar Service Account Token Creator." }

Write-Host "==> [3/6] Configurando segredos no Secret Manager..." -ForegroundColor Yellow
function Set-GcpSecret {
    param([string]$SecretName, [string]$SecretValue)

    $ErrorActionPreference = "Continue"
    gcloud secrets describe $SecretName --project=$ProjectId *>$null
    $exists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"

    $writeVersion = $false
    if (-not $exists) {
        Write-Host " - Criando segredo $SecretName..."
        gcloud secrets create $SecretName --replication-policy="automatic" --project=$ProjectId
        if ($LASTEXITCODE -ne 0) { throw "Falha ao criar segredo $SecretName." }
        $writeVersion = $true
    } elseif ($SyncSecrets) {
        Write-Host " - Atualizando versao do segredo $SecretName (-SyncSecrets)..."
        $writeVersion = $true
    } else {
        Write-Host " - Segredo $SecretName ja existe (mantendo versao da nuvem; use -SyncSecrets para sobrescrever)."
    }

    if ($writeVersion) {
        $tmpSecretFile = [System.IO.Path]::GetTempFileName()
        try {
            $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
            [System.IO.File]::WriteAllText($tmpSecretFile, $SecretValue, $utf8NoBom)
            gcloud secrets versions add $SecretName --data-file=$tmpSecretFile --project=$ProjectId
            if ($LASTEXITCODE -ne 0) { throw "Falha ao adicionar versao ao segredo $SecretName." }
        } finally {
            Remove-Item -Path $tmpSecretFile -Force -ErrorAction SilentlyContinue
        }
    }

    gcloud secrets add-iam-policy-binding $SecretName `
        --member="serviceAccount:$SaEmail" `
        --role="roles/secretmanager.secretAccessor" `
        --project=$ProjectId | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Falha ao atribuir secretAccessor em $SecretName." }
}

Set-GcpSecret -SecretName "CANVA_CLIENT_ID"     -SecretValue (Get-ConfigValue $cfg "CANVA_CLIENT_ID")
Set-GcpSecret -SecretName "CANVA_CLIENT_SECRET" -SecretValue (Get-ConfigValue $cfg "CANVA_CLIENT_SECRET")
Set-GcpSecret -SecretName "CANVA_REFRESH_TOKEN" -SecretValue (Get-ConfigValue $cfg "CANVA_REFRESH_TOKEN")

# Permite gravar o novo CANVA_REFRESH_TOKEN rotacionado a cada execucao
gcloud secrets add-iam-policy-binding "CANVA_REFRESH_TOKEN" `
    --member="serviceAccount:$SaEmail" `
    --role="roles/secretmanager.secretVersionAdder" `
    --project=$ProjectId | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Falha ao atribuir secretVersionAdder em CANVA_REFRESH_TOKEN." }

Write-Host "==> [4/6] Garantindo Artifact Registry e construindo container via Cloud Build..." -ForegroundColor Yellow
$ErrorActionPreference = "Continue"
gcloud artifacts repositories describe $ArtifactRepo --location=$Region --project=$ProjectId *>$null
$repoExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

if (-not $repoExists) {
    gcloud artifacts repositories create $ArtifactRepo `
        --repository-format=docker `
        --location=$Region `
        --description="Imagens da automacao do boletim semanal" `
        --project=$ProjectId
    if ($LASTEXITCODE -ne 0) { throw "Falha ao criar repositorio Artifact Registry." }
}

gcloud builds submit --tag $ImageUri --project=$ProjectId
if ($LASTEXITCODE -ne 0) { throw "Falha no Cloud Build da imagem Docker." }

Write-Host "==> [5/6] Publicando Cloud Run Job ($JobName)..." -ForegroundColor Yellow
$envPairs = @(
    "GCP_PROJECT_ID=$ProjectId",
    "GCP_REGION=$Region",
    "CANVA_DESIGN_ID=$(Get-ConfigValue $cfg 'CANVA_DESIGN_ID')",
    "CANVA_PAGE_KR=$CanvaPageKr",
    "CANVA_PAGE_PT=$CanvaPagePt",
    "CANVA_EXPORT_QUALITY=$CanvaExportQuality",
    "CANVA_EXPORT_WIDTH=$CanvaExportWidth",
    "DRIVE_HISTORY_FOLDER_ID=$(Get-ConfigValue $cfg 'DRIVE_HISTORY_FOLDER_ID')",
    "DRIVE_SITE_FILE_ID=$(Get-ConfigValue $cfg 'DRIVE_SITE_FILE_ID')",
    "DRIVE_SITE_FOLDER_ID=$DriveSiteFolderId",
    "NOTIFY_EMAIL_TO=$(Get-ConfigValue $cfg 'NOTIFY_EMAIL_TO')",
    "SENDER_EMAIL=$(Get-ConfigValue $cfg 'SENDER_EMAIL')",
    "TZ=$Timezone"
) -join ","

$secretPairs = "CANVA_CLIENT_ID=CANVA_CLIENT_ID:latest,CANVA_CLIENT_SECRET=CANVA_CLIENT_SECRET:latest,CANVA_REFRESH_TOKEN=CANVA_REFRESH_TOKEN:latest"

gcloud run jobs deploy $JobName `
    --image=$ImageUri `
    --region=$Region `
    --service-account=$SaEmail `
    --memory="1Gi" `
    --cpu="1" `
    --max-retries=1 `
    --task-timeout="300s" `
    --set-env-vars=$envPairs `
    --set-secrets=$secretPairs `
    --project=$ProjectId
if ($LASTEXITCODE -ne 0) { throw "Falha ao publicar Cloud Run Job." }

gcloud run jobs add-iam-policy-binding $JobName `
    --region=$Region `
    --member="serviceAccount:$SaEmail" `
    --role="roles/run.invoker" `
    --project=$ProjectId | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Falha ao atribuir roles/run.invoker no Job." }

Write-Host "==> [6/6] Configurando Cloud Scheduler ($SchedulerName -> '$CronSchedule' $Timezone)..." -ForegroundColor Yellow
$JobRunUri = "https://$Region-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$ProjectId/jobs/${JobName}:run"

$ErrorActionPreference = "Continue"
gcloud scheduler jobs describe $SchedulerName --location=$Region --project=$ProjectId *>$null
$schedExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

if ($schedExists) {
    gcloud scheduler jobs update http $SchedulerName `
        --location=$Region `
        --schedule=$CronSchedule `
        --time-zone=$Timezone `
        --uri=$JobRunUri `
        --http-method=POST `
        --oauth-service-account-email=$SaEmail `
        --project=$ProjectId
} else {
    gcloud scheduler jobs create http $SchedulerName `
        --location=$Region `
        --schedule=$CronSchedule `
        --time-zone=$Timezone `
        --uri=$JobRunUri `
        --http-method=POST `
        --oauth-service-account-email=$SaEmail `
        --project=$ProjectId
}
if ($LASTEXITCODE -ne 0) { throw "Falha ao configurar Cloud Scheduler." }

Write-Host ""
Write-Host "Deploy concluido com sucesso!" -ForegroundColor Green
Write-Host " - Cloud Run Job : $JobName ($Region)"
Write-Host " - Agendamento   : $SchedulerName -> '$CronSchedule' ($Timezone)"
Write-Host " - Disparo manual: .\deploy\trigger_manual.ps1 -Wait"
