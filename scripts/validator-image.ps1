<#
.SYNOPSIS
  Resolve the local image that generated apps are tested in.

.DESCRIPTION
  App builds are verified inside disposable containers started from one exact
  local image, named by MOZAIKS_APP_RUNTIME_IMAGE_ID. Without it a build ends
  unverified and cannot be exported.

  An ID set in the shell or in .env is the operator's choice. The backend reads
  it as before (inherited from the shell, or parsed from .env by uvicorn), so
  nothing is built and nothing is overridden. .env is read with the same
  load_dotenv call uvicorn's --env-file makes, so the two cannot disagree. Otherwise
  Resolve-ValidatorImage builds infra/docker/Dockerfile.preview from this
  checkout as mozaiks-sandbox:local, the tag Docker previews also use, and
  returns that image's ID for the backend. Docker reuses cached layers: a start
  without code changes takes seconds, while the first build, or the first after
  an update, takes several minutes. Superseded images are not removed, because
  a backend started from another checkout may still be pinned to one.

  Dot-source this file; it defines functions only.
#>

function Get-LocalImageId {
  param([string]$Reference)

  $ErrorActionPreference = "Continue"
  $output = & docker image inspect --format '{{.Id}}' $Reference 2> $null
  if ($LASTEXITCODE -ne 0 -or -not $output) {
    return $null
  }
  return ([string]($output | Select-Object -First 1)).Trim()
}

function Get-RepoPython {
  # The interpreter run-backend.ps1 starts uvicorn with.
  param([string]$RepoRoot)

  $venvPython = Join-Path $RepoRoot ".venv/Scripts/python.exe"
  if (Test-Path -LiteralPath $venvPython) {
    return $venvPython
  }
  return "python"
}

function Get-DotEnvValue {
  <#
  .SYNOPSIS
    The value the backend will read for a key after uvicorn loads a .env file.

  .DESCRIPTION
    Makes the same call uvicorn's --env-file makes, load_dotenv(path) without
    override, in this process's environment, so precedence and interpolation
    match. Returns "" when the file is missing or leaves the key unset, and
    $null when the file cannot be read with python-dotenv through this
    interpreter.
  #>
  param([string]$Python, [string]$Path, [string]$Name)

  if (-not (Test-Path -LiteralPath $Path)) {
    return ""
  }
  $ErrorActionPreference = "Continue"
  if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) {
    return $null
  }
  $program = "import os, sys; from dotenv import load_dotenv; load_dotenv(sys.argv[1], override=False); sys.stdout.write(os.environ.get(sys.argv[2]) or '')"
  $output = & $Python -c $program $Path $Name 2> $null
  if ($LASTEXITCODE -ne 0) {
    return $null
  }
  return ([string]($output -join "")).Trim()
}

function Resolve-ValidatorImage {
  <#
  .SYNOPSIS
    Build the app test image when none is configured, and return its ID.

  .DESCRIPTION
    Returns the ID of the image this call built. Returns $null when a configured
    ID applies (the backend reads it itself), when .env cannot be read the way
    the backend reads it, or when no image could be built. App builds then use
    the configured image, or end unverified, and a run that selects Docker
    validation stops before its build tasks.
  #>
  param(
    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,
    [string]$PythonCommand = "",
    [string]$LogPrefix = "[validator]"
  )

  # Native commands report through exit codes here, never through exceptions.
  $ErrorActionPreference = "Continue"
  $name = "MOZAIKS_APP_RUNTIME_IMAGE_ID"
  $tag = "mozaiks-sandbox:local"
  $dockerInstalled = [bool](Get-Command docker -ErrorAction SilentlyContinue)

  $configured = [Environment]::GetEnvironmentVariable($name)
  if (-not $configured) {
    $python = if ($PythonCommand) { $PythonCommand } else { Get-RepoPython -RepoRoot $RepoRoot }
    $configured = Get-DotEnvValue -Python $python -Path (Join-Path $RepoRoot ".env") -Name $name
    if ($null -eq $configured) {
      # Never build over an ID that .env may set but this script cannot see.
      Write-Host "$LogPrefix Could not read .env with python-dotenv ($python), so no app test image was built. App builds use whatever $name the backend reads, or end unverified." -ForegroundColor Yellow
      return $null
    }
  }
  if ($configured) {
    if ($configured -notmatch '^sha256:[0-9a-f]{64}$') {
      Write-Host "$LogPrefix $name must be an image ID (sha256:...), not a tag. App builds will end unverified. Clear it to have this script build one." -ForegroundColor Yellow
    } elseif (-not $dockerInstalled -or (Get-LocalImageId -Reference $configured) -ne $configured) {
      Write-Host "$LogPrefix $name is set, but Docker cannot find that image. App builds will end unverified until it exists. Clear it to have this script build one." -ForegroundColor Yellow
    } else {
      Write-Host "$LogPrefix App test image (configured): $configured" -ForegroundColor DarkCyan
    }
    return $null
  }

  if (-not $dockerInstalled) {
    Write-Host "$LogPrefix Docker is not installed, so generated apps cannot be tested. App builds will end unverified." -ForegroundColor Yellow
    return $null
  }
  & docker info *> $null
  if ($LASTEXITCODE -ne 0) {
    Write-Host "$LogPrefix Docker Desktop is not running, so generated apps cannot be tested. Start Docker Desktop, then restart Studio." -ForegroundColor Yellow
    return $null
  }

  $dockerfile = Join-Path $RepoRoot "infra/docker/Dockerfile.preview"
  Write-Host "$LogPrefix Building the app test image ($tag) from this checkout. The first build, or the first after an update, takes several minutes." -ForegroundColor Cyan
  # Out-Host keeps build output on screen and out of this function's return value.
  & docker build --file $dockerfile --tag $tag $RepoRoot | Out-Host
  if ($LASTEXITCODE -ne 0) {
    Write-Host "$LogPrefix The app test image did not build; see the Docker output above. App builds will end unverified until it does." -ForegroundColor Yellow
    return $null
  }

  $built = Get-LocalImageId -Reference $tag
  if ($built -notmatch '^sha256:[0-9a-f]{64}$') {
    Write-Host "$LogPrefix Docker built $tag but did not report its image ID. App builds will end unverified." -ForegroundColor Yellow
    return $null
  }
  Write-Host "$LogPrefix App test image ready: $built" -ForegroundColor Green
  return $built
}
