<#
.SYNOPSIS
  Resolve the local image that generated apps are tested in.

.DESCRIPTION
  App builds are verified inside disposable containers started from one exact
  local image, named by MOZAIKS_APP_RUNTIME_IMAGE_ID. Without it a build ends
  unverified and cannot be exported.

  An ID set in the shell or in .env is the operator's choice and is used as is.
  Otherwise Resolve-ValidatorImage builds infra/docker/Dockerfile.preview from
  this checkout as mozaiks-sandbox:local, the tag Docker previews also use, so
  the image carries the code this backend runs. Docker reuses cached layers: a
  start without code changes takes seconds, while the first build, or the first
  after an update, takes several minutes. Superseded images are not removed,
  because a backend started from another checkout may still be pinned to one.

  Dot-source this file; it defines functions only.
#>

. "$PSScriptRoot/dev-path-selection.ps1"

function Get-LocalImageId {
  param([string]$Reference)

  $ErrorActionPreference = "Continue"
  $output = & docker image inspect --format '{{.Id}}' $Reference 2> $null
  if ($LASTEXITCODE -ne 0 -or -not $output) {
    return $null
  }
  return ([string]($output | Select-Object -First 1)).Trim()
}

function Resolve-ValidatorImage {
  <#
  .SYNOPSIS
    Return the app test image ID for the backend, building one when none is configured.

  .DESCRIPTION
    Returns $null when no image is available. App builds then end unverified,
    and a run that selects Docker validation stops before its build tasks.
  #>
  param(
    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,
    [string]$LogPrefix = "[validator]"
  )

  # Native commands report through exit codes here, never through exceptions.
  $ErrorActionPreference = "Continue"
  $name = "MOZAIKS_APP_RUNTIME_IMAGE_ID"
  $tag = "mozaiks-sandbox:local"
  $dockerInstalled = [bool](Get-Command docker -ErrorAction SilentlyContinue)

  $configured = Get-ConfigValue -RepoRoot $RepoRoot -Name $name
  if ($configured) {
    if ($configured -notmatch '^sha256:[0-9a-f]{64}$') {
      Write-Host "$LogPrefix $name must be an image ID (sha256:...), not a tag. App builds will end unverified. Clear it to have this script build one." -ForegroundColor Yellow
    } elseif (-not $dockerInstalled -or (Get-LocalImageId -Reference $configured) -ne $configured) {
      Write-Host "$LogPrefix $name is set, but Docker cannot find that image. App builds will end unverified until it exists. Clear it to have this script build one." -ForegroundColor Yellow
    } else {
      Write-Host "$LogPrefix App test image (configured): $configured" -ForegroundColor DarkCyan
    }
    return $configured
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
