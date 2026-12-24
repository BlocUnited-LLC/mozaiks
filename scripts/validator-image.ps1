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
  Resolve-ValidatorImage builds infra/docker/Dockerfile.preview as
  mozaiks-sandbox:local, the tag Docker previews also use, and returns that
  image's ID for the backend. When no packaged Mozaiks file is changed, hidden
  or ignored, the image is built from the files of the checkout's commit
  (git archive) and labelled with that commit; otherwise it is built from the
  working files and records no commit. Studio pins an app to its own commit
  only when the image the app was checked in records that same commit. Docker reuses cached layers: a start
  without code changes takes seconds, while the first build, or the first after
  an update, takes several minutes. Superseded images are not removed, because
  a backend started from another checkout may still be pinned to one.

  Dot-source this file; it defines functions only.
#>

function Assert-DockerTestPreflight {
  # Only explicit, process-scoped Docker test opt-ins. Interactive startup can
  # still proceed without a validator. A governed test cannot use that fallback.
  if ($env:MOZAIKS_RUN_STUDIO_DOCKER_TEST -eq "1" -or
      $env:MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE -eq "1" -or
      $env:MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE -eq "1" -or
      $env:MOZAIKS_RUN_REPOSITORY_DOCKER_PROOF -eq "1" -or
      $env:MOZAIKS_RUN_SEALED_DOCKER_SMOKE -eq "1" -or
      $env:MOZAIKS_RUN_SUBSCRIPTION_TOKEN_DOCKER_SMOKE -eq "1" -or
      $env:MOZAIKS_RUN_ACP_CONTAINER_PROOF -eq "1" -or
      $env:MOZAIKS_RUN_ACP_WORKER_IMAGE_PROOF -eq "1" -or
      $env:MOZAIKS_TEST_CONTAINED_SMOKE_IMAGE -or $env:MOZAIKS_QUALIFICATION_TEST_IMAGE) {
    throw ("Automated Docker test blocked before startup. This launcher cannot verify Docker Desktop storage. " +
           "Arrange an attended read-only check binding the active local daemon and builder to the exact " +
           "VHDX and its physical backing volume, including free space for test growth and reserve. " +
           "Use the guarded native Linux runner until that binding can be verified.")
  }
}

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

function Get-CleanSourceRevision {
  <#
  .SYNOPSIS
    The HEAD commit of the checkout at RepoRoot when its packaged Mozaiks
    files have no uncommitted, hidden or ignored change; otherwise "".

  .DESCRIPTION
    Runs the same check Studio applies before it pins an app, from the
    checkout's own mozaiksai.source_revision.
  #>
  param([string]$Python, [string]$RepoRoot)

  $ErrorActionPreference = "Continue"
  if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) {
    return ""
  }
  $program = "import sys; sys.path.insert(0, sys.argv[1]); from mozaiksai.source_revision import main; sys.exit(main(['--clean-head', '--root', sys.argv[1]]))"
  $output = & $Python -I -c $program $RepoRoot 2> $null
  if ($LASTEXITCODE -ne 0) {
    return ""
  }
  $value = ([string]($output -join "")).Trim()
  if ($value -notmatch '^[0-9a-f]{40}$') {
    return ""
  }
  return $value
}

function Build-ImageFromCommit {
  <#
  .SYNOPSIS
    Build infra/docker/Dockerfile.preview from exactly the files of one commit,
    labelled with that commit.

  .DESCRIPTION
    The build context is `git archive <Revision>` (the commit's bytes, without
    line-ending conversion), sent to `docker build -` on its standard input,
    and the recipe is the commit's own Dockerfile.preview.
    The label is then true by construction: working-tree edits, ignored files,
    .dockerignore and a checkout that moves during the build cannot change
    what the image holds. Python carries the archive from git to docker,
    because a PowerShell pipe does not pass binary data unchanged. The program
    uses no double quotes, which Windows PowerShell 5.1 would drop from a
    native argument. Sets $LASTEXITCODE to the build's exit code.
  #>
  param([string]$Python, [string]$RepoRoot, [string]$Revision, [string]$Tag)

  $ErrorActionPreference = "Continue"
  $program = @'
import os, shutil, subprocess, sys, tempfile
repo, revision, tag = sys.argv[1:4]
docker = shutil.which('docker')
if docker is None:
    sys.exit(127)
env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
with tempfile.TemporaryFile() as archive:
    made = subprocess.run(['git', '--no-replace-objects', '-c', 'core.autocrlf=false', '-c', 'core.eol=lf', '-C', repo,
                           'archive', '--format=tar', revision], stdout=archive, env=env)
    if made.returncode:
        sys.exit(made.returncode)
    archive.seek(0)
    sys.stdout.flush()
    built = subprocess.run([docker, 'build', '--file', 'infra/docker/Dockerfile.preview', '--tag', tag,
                            '--build-arg', 'MOZAIKS_SOURCE_REVISION=' + revision, '-'], stdin=archive)
sys.exit(built.returncode)
'@
  & $Python -I -c $program $RepoRoot $Revision $Tag
}

function Get-ImageSourceRevision {
  # The Mozaiks commit an image records in its org.mozaiks.source-revision label, or "".
  param([string]$Reference)

  $ErrorActionPreference = "Continue"
  $output = & docker image inspect --format '{{index .Config.Labels "org.mozaiks.source-revision"}}' $Reference 2> $null
  if ($LASTEXITCODE -ne 0 -or -not $output) {
    return ""
  }
  $value = ([string]($output | Select-Object -First 1)).Trim()
  if ($value -notmatch '^[0-9a-f]{40}$') {
    return ""
  }
  return $value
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

  Assert-DockerTestPreflight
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
      $python = if ($PythonCommand) { $PythonCommand } else { Get-RepoPython -RepoRoot $RepoRoot }
      $revision = Get-CleanSourceRevision -Python $python -RepoRoot $RepoRoot
      if (-not $revision -or (Get-ImageSourceRevision -Reference $configured) -ne $revision) {
        Write-Host "$LogPrefix That image does not record this checkout's Mozaiks commit, so apps checked in it can be built but not downloaded (RUNTIME_REVISION_MISMATCH). Clear $name to have this script build a current image." -ForegroundColor Yellow
      }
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

  $python = if ($PythonCommand) { $PythonCommand } else { Get-RepoPython -RepoRoot $RepoRoot }
  $revision = Get-CleanSourceRevision -Python $python -RepoRoot $RepoRoot
  # Out-Host keeps build output on screen and out of this function's return value.
  if ($revision) {
    Write-Host "$LogPrefix Building the app test image ($tag) from commit $revision of this checkout. The first build, or the first after an update, takes several minutes." -ForegroundColor Cyan
    Build-ImageFromCommit -Python $python -RepoRoot $RepoRoot -Revision $revision -Tag $tag | Out-Host
  } else {
    Write-Host "$LogPrefix This checkout has uncommitted, hidden or ignored changes to Mozaiks files (or its commit could not be read), so the app test image records no commit. Apps built now can be tested but not downloaded; commit the changes and restart Studio." -ForegroundColor Yellow
    Write-Host "$LogPrefix Building the app test image ($tag) from this checkout's files. The first build, or the first after an update, takes several minutes." -ForegroundColor Cyan
    & docker build --file (Join-Path $RepoRoot "infra/docker/Dockerfile.preview") --tag $tag $RepoRoot | Out-Host
  }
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
