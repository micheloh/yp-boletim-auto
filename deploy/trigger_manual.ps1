<#
.SYNOPSIS
    Dispara manualmente o Cloud Run Job sob demanda (ex.: ajustes de ultima hora no sabado).

.EXAMPLE
    .\deploy\trigger_manual.ps1 -Wait
    .\deploy\trigger_manual.ps1 -SkipEmail -Wait
    .\deploy\trigger_manual.ps1 -Date "2026-12-06" -SkipEmail -Wait
#>

[CmdletBinding()]
param(
    [string]$Date = "",
    [switch]$SkipEmail,
    [switch]$DryRun,
    [switch]$Wait,
    [string]$EnvFile = ".env"
)

$ErrorActionPreference = "Stop"

$cfg = @{}
if (Test-Path $EnvFile) {
    foreach ($rawLine in Get-Content -Path $EnvFile -Encoding UTF8) {
        $line = $rawLine.Trim()
        if (-not $line -or $line.StartsWith("#")) { continue }
        $idx = $line.IndexOf("=")
        if ($idx -lt 1) { continue }
        $cfg[$line.Substring(0, $idx).Trim()] = $line.Substring($idx + 1).Trim()
    }
}

$ProjectId = if ($cfg["GCP_PROJECT_ID"]) { $cfg["GCP_PROJECT_ID"] } else { $env:GCP_PROJECT_ID }
$Region    = if ($cfg["GCP_REGION"])     { $cfg["GCP_REGION"] }     else { "us-central1" }
$JobName   = if ($cfg["JOB_NAME"])       { $cfg["JOB_NAME"] }       else { "ypcom-boletim-auto" }

if (-not $ProjectId -or $ProjectId -eq "seu-projeto-gcp") {
    throw "Defina um GCP_PROJECT_ID valido em $EnvFile."
}

$jobArgs = @()
if ($Date)      { $jobArgs += @("--date", $Date) }
if ($SkipEmail) { $jobArgs += "--skip-email" }
if ($DryRun)    { $jobArgs += "--dry-run" }

$gcloudArgs = @("run", "jobs", "execute", $JobName, "--region=$Region", "--project=$ProjectId")
if ($Wait) { $gcloudArgs += "--wait" }
if ($jobArgs.Count -gt 0) {
    $gcloudArgs += "--args=$($jobArgs -join ',')"
}

Write-Host "==> Disparando Cloud Run Job '$JobName' em $Region ($ProjectId)..." -ForegroundColor Cyan
& gcloud @gcloudArgs
if ($LASTEXITCODE -ne 0) { throw "Falha ao executar o Cloud Run Job." }
