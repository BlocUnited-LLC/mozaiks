<#
.SYNOPSIS
  Start Mozaiks backend (uvicorn), optionally ensuring local infra is running first.

.DESCRIPTION
  Local development runs clear previous-run files on startup by default:
    - clears prior files under logs/logs/*
    - clears prior files under logs/agent_outputs/*

  After startup, the current run writes fresh logs and artifacts normally.
  Use -KeepLogsBetweenRuns and/or -KeepRuntimeArtifactsBetweenRuns to preserve
  previous-run files when starting the next run.

  Generated apps are tested in a local Docker image named by
  MOZAIKS_APP_RUNTIME_IMAGE_ID. Unless that is already set, the backend is
  started with one built from this checkout (see validator-image.ps1).
  -ValidatorImageId passes an ID resolved by the caller; -SkipValidatorImage
  builds nothing, and a value already set in the shell or .env still applies.
#>

param(
  [int]$Port = 8000,
  # Loopback by default. -BindHost 0.0.0.0 listens on all interfaces, but with
  # authentication off the backend refuses other machines unless
  # AUTH_ANON_ACCESS=open.
  [string]$BindHost = "127.0.0.1",
  [switch]$SkipInfra,
  [ValidateSet("example", "mongo")]
  [string]$InfraProfile = "example",
  [string]$PlatformPath = "",
  [string]$AppWorkspacePath = "",
  [switch]$ForceStop,
  [string]$ValidatorImageId = "",
  [switch]$SkipValidatorImage,
  [switch]$CleanRuntimeArtifactsOnStart,
  [switch]$CleanRuntimeArtifactsOnExit,
  [switch]$KeepLogsBetweenRuns,
  [switch]$KeepRuntimeArtifactsBetweenRuns
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

. "$PSScriptRoot/dev-path-selection.ps1"
. "$PSScriptRoot/validator-image.ps1"

$appSelection = Set-DevAppSelection -RepoRoot $RepoRoot -SurfaceName "backend" -PlatformPath $PlatformPath -AppWorkspacePath $AppWorkspacePath
Write-Host $appSelection.Message -ForegroundColor DarkCyan

function Get-ListeningProcessInfo {
  param([int]$LocalPort)

  $procIds = @()
  try {
    $procIds = Get-NetTCPConnection -State Listen -LocalPort $LocalPort -ErrorAction Stop |
      Select-Object -ExpandProperty OwningProcess -Unique
  } catch {
    # Fallback for environments where Get-NetTCPConnection may be unavailable
    $lines = netstat -ano | Select-String ":$LocalPort\s+.*LISTENING"
    $procIds = $lines | ForEach-Object { ($_ -split '\s+')[-1] } | Sort-Object -Unique
  }

  $results = @()
  foreach ($procId in $procIds) {
    if (-not $procId -or $procId -eq 0) { continue }
    try {
      $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $procId"
      $results += [PSCustomObject]@{
        ProcessId   = [int]$procId
        Name        = $proc.Name
        CommandLine = $proc.CommandLine
      }
    } catch {
      # Ignore races where process exits between detection and lookup
    }
  }
  return $results
}

function Confirm-PortAvailable {
  param(
    [int]$LocalPort,
    [switch]$KillExisting
  )

  $listeners = Get-ListeningProcessInfo -LocalPort $LocalPort
  if (-not $listeners -or $listeners.Count -eq 0) {
    return
  }

  Write-Host "[backend] Port $LocalPort is already in use by:" -ForegroundColor Yellow
  $listeners | ForEach-Object {
    Write-Host ("  PID {0} [{1}] {2}" -f $_.ProcessId, $_.Name, $_.CommandLine) -ForegroundColor DarkYellow
  }

  if ($KillExisting) {
    Write-Host "[backend] ForceStop enabled - terminating existing listeners on port $LocalPort..." -ForegroundColor Yellow
    $listeners | ForEach-Object {
      try {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host ("  Stopped PID {0}" -f $_.ProcessId) -ForegroundColor Green
      } catch {
        Write-Host ("  Could not stop PID {0} (may have already exited): {1}" -f $_.ProcessId, $_.Exception.Message) -ForegroundColor DarkYellow
      }
    }
    Start-Sleep -Milliseconds 350
    return
  }

  Write-Host "[backend] Aborting startup to avoid mixed services on the same port." -ForegroundColor Red
  Write-Host "[backend] Tip: rerun with -ForceStop to auto-kill listeners, or stop them manually." -ForegroundColor Yellow
  throw "Port $LocalPort is busy."
}

if (-not $SkipInfra) {
  Write-Host ("[backend] Ensuring '{0}' infra is running..." -f $InfraProfile) -ForegroundColor Cyan
  & "$PSScriptRoot/run-infra.ps1" -Profile $InfraProfile
  if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
  }
}

Confirm-PortAvailable -LocalPort $Port -KillExisting:$ForceStop

$cleanLogsOnStart = -not $KeepLogsBetweenRuns
$cleanRuntimeArtifactsNow = $CleanRuntimeArtifactsOnStart -or (-not $KeepRuntimeArtifactsBetweenRuns)

if ($cleanLogsOnStart -or $cleanRuntimeArtifactsNow) {
  $cleanupArgs = @("-Quiet")
  $cleanupTargets = @()

  if ($cleanLogsOnStart) {
    $cleanupArgs += "-IncludeMainLogs"
    $cleanupTargets += "main logs"
  }
  if ($cleanRuntimeArtifactsNow) {
    $cleanupTargets += "runtime artifacts"
  }

  Write-Host ("[backend] Cleaning {0} before startup..." -f ($cleanupTargets -join " + ")) -ForegroundColor Cyan
  & "$PSScriptRoot/clean-runtime-artifacts.ps1" @cleanupArgs
}

$venvPython = Join-Path $RepoRoot ".venv/Scripts/python.exe"
$pythonCmd = if (Test-Path $venvPython) { $venvPython } else { "python" }
if ($pythonCmd -eq "python") {
  $pythonOnPath = Get-Command python -ErrorAction SilentlyContinue
  if (-not $pythonOnPath) {
    Write-Host "[backend] Python was not found on PATH and .venv\\Scripts\\python.exe does not exist." -ForegroundColor Red
    Write-Host '[backend] Run: python -m venv .venv; .\.venv\Scripts\Activate.ps1; python -m pip install -e ".[dev]"' -ForegroundColor Yellow
    throw "Python is required to start the backend."
  }
  Write-Host "[backend] .venv not found; using Python from PATH." -ForegroundColor Yellow
}

$uvicornArgs = @("-m", "uvicorn", "mozaiksai.hosts.studio:app", "--host", $BindHost, "--port", [string]$Port)
# Importing mozaiksai never reads a .env (#778). This launcher is the process
# entry point, so it hands the repo .env to uvicorn, which loads it before the
# app import without overriding anything already set in this shell.
$repoEnvFile = Join-Path $RepoRoot ".env"
if (Test-Path -LiteralPath $repoEnvFile) {
  $uvicornArgs += @("--env-file", $repoEnvFile)
}

if (-not $ValidatorImageId -and -not $SkipValidatorImage) {
  $ValidatorImageId = Resolve-ValidatorImage -RepoRoot $RepoRoot -PythonCommand $pythonCmd -LogPrefix "[backend]"
}

Write-Host "[backend] Starting uvicorn on $BindHost`:$Port..." -ForegroundColor Cyan
Write-Host "[backend] Command: $pythonCmd $($uvicornArgs -join ' ')" -ForegroundColor DarkGray

# Set for the backend process only, and restored afterwards. uvicorn's
# --env-file never overrides a variable that is already set.
$previousValidatorImageId = $env:MOZAIKS_APP_RUNTIME_IMAGE_ID
if ($ValidatorImageId) {
  $env:MOZAIKS_APP_RUNTIME_IMAGE_ID = $ValidatorImageId
}

$backendExitCode = 0
try {
  & $pythonCmd @uvicornArgs
  $backendExitCode = $LASTEXITCODE
}
finally {
  $env:MOZAIKS_APP_RUNTIME_IMAGE_ID = $previousValidatorImageId
  if ($CleanRuntimeArtifactsOnExit) {
    Write-Host "[backend] Cleaning runtime artifacts after shutdown..." -ForegroundColor Cyan
    & "$PSScriptRoot/clean-runtime-artifacts.ps1" -Quiet
  }
}

if ($backendExitCode -ne 0) {
  exit $backendExitCode
}
