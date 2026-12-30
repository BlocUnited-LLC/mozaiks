from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def test_run_studio_waits_for_backend_before_frontend() -> None:
    script = _read("scripts/run-studio.ps1")

    assert "BackendReadyTimeoutSeconds" in script
    assert "SkipBackendWait" in script
    assert "Wait-ForHttpOk" in script
    assert "http://localhost:$BackendPort/api/shell-config" in script
    assert "Stop-ListeningPorts -Ports @($BackendPort, $FrontendPort)" in script
    assert "clean-runtime-artifacts.ps1" in script
    assert "-IncludeMainLogs" in script

    clean_start = script.rindex("Clear-PreviousRunFiles")
    backend_start = script.index("Start-Process -FilePath $shellExe")
    readiness_wait = script.index('Wait-ForHttpOk -Name "backend shell config"')
    frontend_start = script.index('& "$ScriptDir/run-frontend.ps1" @frontendParams')

    assert clean_start < backend_start < readiness_wait < frontend_start


def test_run_studio_resolves_the_app_test_image_before_the_backend_starts() -> None:
    script = _read("scripts/run-studio.ps1")

    assert '. "$ScriptDir/validator-image.ps1"' in script
    assert "[switch]$SkipValidatorImage" in script
    assert '$backendCmd += " -ValidatorImageId $(Quote-PowerShellArgument $validatorImageId)"' in script
    assert '$backendCmd += " -SkipValidatorImage"' in script

    clean_start = script.rindex("Clear-PreviousRunFiles")
    image_resolution = script.index("Resolve-ValidatorImage -RepoRoot")
    backend_start = script.index("Start-Process -FilePath $shellExe")
    readiness_wait = script.index('Wait-ForHttpOk -Name "backend shell config"')
    assert clean_start < image_resolution < backend_start < readiness_wait


def test_run_backend_sets_the_app_test_image_for_the_backend_process_only() -> None:
    script = _read("scripts/run-backend.ps1")

    assert '. "$PSScriptRoot/validator-image.ps1"' in script
    assert '[string]$ValidatorImageId = ""' in script
    assert "[switch]$SkipValidatorImage" in script
    resolve = script.index("Resolve-ValidatorImage -RepoRoot $RepoRoot")
    set_image = script.index("$env:MOZAIKS_APP_RUNTIME_IMAGE_ID = $ValidatorImageId")
    launch = script.index("& $pythonCmd @uvicornArgs")
    restore = script.index("$env:MOZAIKS_APP_RUNTIME_IMAGE_ID = $previousValidatorImageId")
    assert resolve < set_image < launch < restore
    assert script.index("finally", launch) < restore


_BUILT_IMAGE_ID = "sha256:" + "d" * 64
_FAKE_DOCKER = r'''
import json
import os
import sys
from pathlib import Path

state = Path(os.environ["FAKE_DOCKER_STATE"])
args = sys.argv[1:]
with (state / "calls.jsonl").open("a", encoding="utf-8") as calls:
    calls.write(json.dumps(args) + "\n")
if args[:1] == ["info"]:
    sys.exit(int(os.environ["FAKE_DOCKER_INFO_EXIT"]))
if args[:1] == ["build"]:
    if args[-1] == "-":
        # A context sent on standard input: record the files it holds.
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read())) as tar:
            context = {member.name: tar.extractfile(member).read().decode("utf-8")
                       for member in tar.getmembers() if member.isfile()}
        (state / "context.json").write_text(json.dumps(context), encoding="utf-8")
    # Build output that must never leak into the resolved image ID.
    print("#1 building")
    print("sha256:" + "e" * 64)
    if os.environ["FAKE_DOCKER_BUILD_EXIT"] != "0":
        sys.exit(int(os.environ["FAKE_DOCKER_BUILD_EXIT"]))
    (state / "built").write_text("1", encoding="utf-8")
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    reference = args[-1]
    if reference == "mozaiks-sandbox:local" and (state / "built").exists():
        print(os.environ["FAKE_DOCKER_IMAGE_ID"])
        sys.exit(0)
    if reference and reference == os.environ.get("FAKE_DOCKER_EXISTING"):
        print(reference)
        sys.exit(0)
    print("Error: No such image", file=sys.stderr)
    sys.exit(1)
sys.exit(2)
'''


def _clean_checkout(repo: Path) -> str:
    """Make ``repo`` a committed checkout carrying this repository's revision resolver."""
    for relative in ("mozaiksai/__init__.py", "mozaiksai/version.py", "mozaiksai/source_revision.py"):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_bytes((REPO_ROOT / relative).read_bytes())
    (repo / "infra/docker").mkdir(parents=True)
    (repo / "infra/docker/Dockerfile.preview").write_text("FROM committed\n", encoding="utf-8", newline="")
    (repo / ".gitignore").write_text("__pycache__/\n.env\n", encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init", "--quiet")
    for key, value in (("core.autocrlf", "false"), ("commit.gpgsign", "false"),
                       ("user.name", "Launcher Test"), ("user.email", "launcher-test@example.invalid")):
        git("config", key, value)
    git("add", ".")
    git("commit", "--quiet", "-m", "checkout")
    return git("rev-parse", "HEAD")


def _resolve_validator_image(
    tmp_path, *, dotenv=None, shell_image=None, info_exit=0, build_exit=0, existing="", python_command=None,
    extra_env=None, checkout=False, working_files=None,
):
    """Run Resolve-ValidatorImage against a fake docker; return (result, calls, output).

    .env is read with python-dotenv through this test's interpreter, which has
    the same dotenv the backend's uvicorn uses.
    """
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    state, bin_dir, repo = tmp_path / "state", tmp_path / "bin", tmp_path / "repo"
    for directory in (state, bin_dir, repo):
        directory.mkdir()
    fake = tmp_path / "fake_docker.py"
    fake.write_text(_FAKE_DOCKER, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "docker.cmd").write_text(f'@"{sys.executable}" "{fake}" %*\r\n', encoding="utf-8")
    else:
        shim = bin_dir / "docker"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    if checkout:
        _clean_checkout(repo)
    for relative, text in (working_files or {}).items():
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text, encoding="utf-8")
    if dotenv is not None:
        (repo / ".env").write_text(dotenv, encoding="utf-8", newline="")
    env = {key: value for key, value in os.environ.items() if key != "MOZAIKS_APP_RUNTIME_IMAGE_ID"}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}", FAKE_DOCKER_STATE=str(state),
        FAKE_DOCKER_INFO_EXIT=str(info_exit), FAKE_DOCKER_BUILD_EXIT=str(build_exit),
        FAKE_DOCKER_IMAGE_ID=_BUILT_IMAGE_ID, FAKE_DOCKER_EXISTING=existing,
    )
    if shell_image is not None:
        env["MOZAIKS_APP_RUNTIME_IMAGE_ID"] = shell_image
    env.update(extra_env or {})
    script = REPO_ROOT / "scripts" / "validator-image.ps1"
    command = (
        f". '{script}'; $id = Resolve-ValidatorImage -RepoRoot '{repo}' -PythonCommand '{python_command or sys.executable}'; "
        "if ($null -eq $id) { 'RESULT=<null>' } else { 'RESULT=' + ($id -join '|') + ';COUNT=' + @($id).Count }"
    )
    completed = subprocess.run(
        [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    results = [line for line in completed.stdout.splitlines() if line.startswith("RESULT=")]
    assert len(results) == 1, completed.stdout
    calls_file = state / "calls.jsonl"
    calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()] if calls_file.exists() else []
    return results[0], calls, completed.stdout


def test_validator_image_builds_from_the_checkout_and_returns_only_its_id(tmp_path) -> None:
    result, calls, output = _resolve_validator_image(tmp_path)

    assert result == f"RESULT={_BUILT_IMAGE_ID};COUNT=1"
    builds = [call for call in calls if call[:1] == ["build"]]
    assert len(builds) == 1
    build = builds[0]
    assert build[build.index("--tag") + 1] == "mozaiks-sandbox:local"
    assert Path(build[build.index("--file") + 1]) == tmp_path / "repo" / "infra" / "docker" / "Dockerfile.preview"
    assert Path(build[-1]) == tmp_path / "repo"
    assert "sha256:" + "e" * 64 in output  # the build output stayed on screen


def test_validator_image_records_a_clean_checkout_commit_and_nothing_else(tmp_path) -> None:
    # Studio pins an app only when the image it was checked in records Studio's commit.
    result, calls, _ = _resolve_validator_image(tmp_path, checkout=True)
    assert result == f"RESULT={_BUILT_IMAGE_ID};COUNT=1"
    build = next(call for call in calls if call[:1] == ["build"])
    head = subprocess.run(["git", "-C", str(tmp_path / "repo"), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    assert build[build.index("--build-arg") + 1] == f"MOZAIKS_SOURCE_REVISION={head}"
    # Built from the commit's files, sent on standard input, with the commit's own recipe.
    assert build[-1] == "-"
    assert build[build.index("--file") + 1] == "infra/docker/Dockerfile.preview"


def test_validator_image_holds_exactly_the_files_of_the_commit_it_records(tmp_path) -> None:
    # Edits outside the packaged paths keep the checkout clean for pinning, but
    # neither a changed recipe nor an untracked file may reach the labelled image.
    result, calls, _ = _resolve_validator_image(tmp_path, checkout=True, working_files={
        "infra/docker/Dockerfile.preview": "FROM working-tree\nRUN patch mozaiksai\n",
        "notes.local": "not committed\n",
    })
    assert result == f"RESULT={_BUILT_IMAGE_ID};COUNT=1"
    build = next(call for call in calls if call[:1] == ["build"])
    assert build[-1] == "-" and "--build-arg" in build
    context = json.loads((tmp_path / "state" / "context.json").read_text(encoding="utf-8"))
    assert context["infra/docker/Dockerfile.preview"] == "FROM committed\n"
    assert "notes.local" not in context
    # git archive writes working-tree line endings (CRLF under core.autocrlf on Windows); compare content.
    assert context["mozaiksai/source_revision.py"].replace("\r\n", "\n") == (
        REPO_ROOT / "mozaiksai/source_revision.py").read_text(encoding="utf-8").replace("\r\n", "\n")


def test_validator_image_from_a_changed_or_unversioned_checkout_records_no_commit(tmp_path) -> None:
    # tmp_path/"repo" is not a Git checkout: the image is built, unlabelled, and the owner is told.
    result, calls, output = _resolve_validator_image(tmp_path)
    assert result == f"RESULT={_BUILT_IMAGE_ID};COUNT=1"
    build = next(call for call in calls if call[:1] == ["build"])
    assert "--build-arg" not in build
    assert "records no commit" in output


_CONFIGURED_IMAGE_ID = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("dotenv", "shell_image"),
    [
        (f"MOZAIKS_APP_RUNTIME_IMAGE_ID={_CONFIGURED_IMAGE_ID}\n", None),
        # python-dotenv drops this comment; overriding it with the raw text
        # would hand the backend an invalid ID.
        (f"MOZAIKS_APP_RUNTIME_IMAGE_ID={_CONFIGURED_IMAGE_ID} # pinned\r\n", None),
        (f'export MOZAIKS_APP_RUNTIME_IMAGE_ID="{_CONFIGURED_IMAGE_ID}"\n', None),
        (f"MOZAIKS_APP_RUNTIME_IMAGE_ID=\nMOZAIKS_APP_RUNTIME_IMAGE_ID={_CONFIGURED_IMAGE_ID}\n", None),
        # A single-quoted key is a valid python-dotenv assignment too.
        (f"'MOZAIKS_APP_RUNTIME_IMAGE_ID'={_CONFIGURED_IMAGE_ID}\n", None),
        (f'MOZAIKS_APP_RUNTIME_IMAGE_ID="{_CONFIGURED_IMAGE_ID}" # pinned\n', None),
        (None, _CONFIGURED_IMAGE_ID),
    ],
)
def test_validator_image_leaves_a_configured_id_to_the_backend(tmp_path, dotenv, shell_image) -> None:
    result, calls, output = _resolve_validator_image(
        tmp_path, dotenv=dotenv, shell_image=shell_image, existing=_CONFIGURED_IMAGE_ID,
    )

    # Nothing is returned, so nothing overrides what the backend reads itself.
    assert result == "RESULT=<null>"
    assert not [call for call in calls if call[:1] == ["build"]]
    assert f"App test image (configured): {_CONFIGURED_IMAGE_ID}" in output


def test_validator_image_resolves_dotenv_interpolation_like_uvicorn(tmp_path) -> None:
    # uvicorn's load_dotenv(override=False) lets the shell win inside ${...},
    # so the backend reads the shell's pin here, not the empty file value.
    result, calls, output = _resolve_validator_image(
        tmp_path, dotenv="VALIDATOR_PIN=\nMOZAIKS_APP_RUNTIME_IMAGE_ID=${VALIDATOR_PIN}\n",
        extra_env={"VALIDATOR_PIN": _CONFIGURED_IMAGE_ID}, existing=_CONFIGURED_IMAGE_ID,
    )

    assert result == "RESULT=<null>"
    assert not [call for call in calls if call[:1] == ["build"]]
    assert f"App test image (configured): {_CONFIGURED_IMAGE_ID}" in output


def test_validator_image_builds_nothing_when_dotenv_cannot_be_read_like_the_backend(tmp_path) -> None:
    result, calls, output = _resolve_validator_image(
        tmp_path, dotenv=f"MOZAIKS_APP_RUNTIME_IMAGE_ID={_CONFIGURED_IMAGE_ID}\n",
        python_command=str(tmp_path / "missing" / "python.exe"),
    )

    assert result == "RESULT=<null>"
    assert not [call for call in calls if call[:1] == ["build"]]
    assert "Could not read .env with python-dotenv" in output


@pytest.mark.parametrize("dotenv", [
    f"MOZAIKS_APP_RUNTIME_IMAGE_ID=\n# MOZAIKS_APP_RUNTIME_IMAGE_ID={_CONFIGURED_IMAGE_ID}\n",
    # python-dotenv reads a double-quoted key as a different name, so the
    # backend would not see this value either.
    f'"MOZAIKS_APP_RUNTIME_IMAGE_ID"="{_CONFIGURED_IMAGE_ID}"\n',
])
def test_validator_image_builds_when_dotenv_leaves_the_id_empty(tmp_path, dotenv) -> None:
    result, calls, _ = _resolve_validator_image(tmp_path, dotenv=dotenv)

    assert result == f"RESULT={_BUILT_IMAGE_ID};COUNT=1"
    assert len([call for call in calls if call[:1] == ["build"]]) == 1


@pytest.mark.parametrize(
    ("shell_image", "message"),
    [
        (_CONFIGURED_IMAGE_ID, "Docker cannot find that image"),
        ("mozaiks-sandbox:local", "must be an image ID"),
    ],
)
def test_validator_image_warns_about_a_configured_id_it_cannot_use(tmp_path, shell_image, message) -> None:
    result, calls, output = _resolve_validator_image(tmp_path, shell_image=shell_image)

    assert result == "RESULT=<null>"
    assert not [call for call in calls if call[:1] == ["build"]]
    assert message in output


@pytest.mark.parametrize(("info_exit", "build_exit"), [(1, 0), (0, 1)])
def test_validator_image_is_absent_when_docker_cannot_provide_one(tmp_path, info_exit, build_exit) -> None:
    result, calls, _ = _resolve_validator_image(tmp_path, info_exit=info_exit, build_exit=build_exit)

    assert result == "RESULT=<null>"
    assert bool([call for call in calls if call[:1] == ["build"]]) is (info_exit == 0)


def test_launchers_share_one_port_check_that_needs_no_netstat_on_path() -> None:
    helper = _read("scripts/listening-ports.ps1")
    assert "-ErrorVariable queryErrors" in helper
    assert "CmdletizationQuery_NotFound" in helper
    assert 'Join-Path $env:SystemRoot "System32\\netstat.exe"' in helper
    for path, source in (
        ("scripts/run-backend.ps1", '. "$PSScriptRoot/listening-ports.ps1"'),
        ("scripts/run-frontend.ps1", '. "$PSScriptRoot/listening-ports.ps1"'),
        ("scripts/run-studio.ps1", '. "$ScriptDir/listening-ports.ps1"'),
    ):
        script = _read(path)
        assert source in script, path
        assert "netstat" not in script, path
        assert "function Get-ListeningProcessIds" not in script, path


@pytest.mark.skipif(os.name != "nt" or shutil.which("pwsh") is None, reason="Windows PowerShell 7 port check")
@pytest.mark.parametrize("query", ["real", "refused"])
def test_port_check_reports_free_and_busy_ports_without_system32_on_path(tmp_path, query) -> None:
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    # A refused connection query (for example, CIM access denied) must fall
    # back to netstat, never report a busy port as free.
    refused = (
        "function Get-NetTCPConnection { [CmdletBinding()] param($State, $LocalPort)\n"
        "  Write-Error -Message 'Access denied' -ErrorId 'HRESULT 0x80041003' }\n"
        if query == "refused" else ""
    )
    try:
        script = tmp_path / "probe.ps1"
        script.write_text(
            "param([string]$Helper, [int]$FreePort, [int]$BusyPort)\n"
            '$ErrorActionPreference = "Stop"\n'
            "$system32 = Join-Path $env:SystemRoot 'System32'\n"
            "$env:PATH = ($env:PATH -split ';' | Where-Object { $_.TrimEnd('\\') -ne $system32 }) -join ';'\n"
            "if (Get-Command netstat -ErrorAction SilentlyContinue) { throw 'netstat is still on PATH' }\n"
            + refused
            + ". $Helper\n"
            "'FREE=' + ((Get-ListeningProcessIds -LocalPort $FreePort) -join ',')\n"
            "'BUSY=' + ((Get-ListeningProcessIds -LocalPort $BusyPort) -join ',')\n",
            encoding="utf-8",
        )
        completed = subprocess.run(
            [shutil.which("pwsh"), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script),
             "-Helper", str(REPO_ROOT / "scripts" / "listening-ports.ps1"),
             "-FreePort", str(free_port), "-BusyPort", str(busy.getsockname()[1])],
            capture_output=True, text=True, timeout=120, check=False,
        )
    finally:
        busy.close()

    assert completed.returncode == 0, completed.stderr
    assert "FREE=\n" in completed.stdout + "\n"
    assert f"BUSY={os.getpid()}" in completed.stdout


def test_run_infra_fails_early_when_docker_is_unavailable() -> None:
    script = _read("scripts/run-infra.ps1")

    assert "Assert-DockerAvailable" in script
    assert "Get-Command docker" in script
    assert "docker info" in script
    assert "Docker Desktop is not reachable" in script
    assert "docker compose version" in script
    assert "-SkipInfra" in script


def test_run_backend_surfaces_infra_and_python_setup_failures() -> None:
    script = _read("scripts/run-backend.ps1")

    assert '& "$PSScriptRoot/run-infra.ps1" -Profile $InfraProfile' in script
    assert "if ($LASTEXITCODE -ne 0)" in script
    assert '.venv/Scripts/python.exe' in script
    assert "Get-Command python" in script
    assert 'python -m pip install -e ".[dev]"' in script
    # Importing mozaiksai never reads a .env (#778); the launcher passes it.
    assert '$uvicornArgs += @("--env-file", $repoEnvFile)' in script
    assert script.index('"--env-file"') < script.index("& $pythonCmd @uvicornArgs")


def test_run_frontend_requires_node_dependencies_before_vite() -> None:
    script = _read("scripts/run-frontend.ps1")

    assert "Get-Command npm" in script
    assert "web_shell" in script
    assert "package.json" in script
    assert "node_modules" in script
    assert "npm --prefix web_shell ci" in script

    dependency_check = script.index("Get-Command npm")
    vite_start = script.index("npm --prefix web_shell run dev")
    assert dependency_check < vite_start


def test_local_studio_smoke_checks_create_transition_contract() -> None:
    script = _read("scripts/smoke-studio-local.ps1")

    assert "$BackendUrl/health" in script
    assert "$BackendUrl/api/shell-config" in script
    assert "$BackendUrl/api/transitions/app_type_selector" in script
    assert "$FrontendUrl/apps" in script
    assert "$FrontendUrl/create" in script
    assert "create-app header action must route to /create" in script
    assert "app_type_selector must be dismissible" in script
    assert "app_type_selector dismiss_to must be /apps" in script
    assert "create app transition overlay can return to Apps" in script


def test_local_setup_docs_match_current_repo_dev_scripts() -> None:
    docs = _read("docs/local-setup.md")
    setup_skill = _read(".agents/skills/setup/SKILL.md")

    assert "http://localhost:8000/health" in docs
    assert "http://localhost:8000/api/shell-config" in docs
    assert ".\\scripts\\smoke-studio-local.ps1" in docs
    assert "run-studio.sh" not in docs
    assert "run-backend.sh" not in docs
    assert "run-frontend.sh" not in docs

    assert "http://localhost:8000/health" in setup_skill
    assert "http://localhost:8000/api/health" not in setup_skill


# No real daemon or host is required. Copy only the launchers so a developer's
# checkout, .env, ports and log files cannot participate in the test.
_LAUNCH_PROBE = r"""
$ErrorActionPreference = 'Stop'
function Record-Call([string]$kind) { [IO.File]::AppendAllText($env:TRACE_PATH, $kind + [Environment]::NewLine) }
function global:docker {
    if ($args[0] -eq 'info') { Record-Call 'info'; $global:LASTEXITCODE = 0; return }
    if ($args[0] -eq 'build') { Record-Call 'build'; $global:LASTEXITCODE = 36; return }
    if ($args[0] -eq 'compose' -and $args[1] -eq 'version') {
        Record-Call 'compose-version'; $global:LASTEXITCODE = 0; return
    }
    if ($args[0] -eq 'compose' -and 'up' -in $args) {
        Record-Call 'compose-up'; $global:LASTEXITCODE = 36; return
    }
    Record-Call 'unexpected'; throw 'unexpected Docker action'
}
function global:Start-Process { Record-Call 'backend'; throw 'probe-stop' }
function global:Stop-Process { Record-Call 'stop'; throw 'unexpected stop' }
function global:Invoke-WebRequest { throw 'unexpected network' }
if ((Get-Command docker).CommandType -ne 'Function') { throw 'missing fake CLI' }
try {
    if ($env:PROBE -eq 'resolve') {
        . ./scripts/validator-image.ps1
        Resolve-ValidatorImage -RepoRoot $PWD.Path
    } elseif ($env:PROBE -eq 'skip') {
        & ./scripts/run-studio.ps1 -SkipInfra -SkipValidatorImage -SkipBackendWait
    } else {
        & $env:ENTRY
    }
} catch {
    if ($_.Exception.Message -ne 'probe-stop') { [Console]::Error.WriteLine($_.Exception.Message); exit 41 }
}
exit $global:LASTEXITCODE
"""


@pytest.mark.parametrize(("entry", "marker", "expected"), [
    ("run-studio", "supervised", []),
    ("run-backend", "supervised", []),
    ("run-infra", "supervised", []),
    ("skip", "supervised", []),
    ("resolve", "supervised", []),
    ("run-studio", "MOZAIKS_RUN_STUDIO_DOCKER_TEST", []),
    ("run-backend", "MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE", []),
    ("run-infra", "MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE", []),
    ("skip", "MOZAIKS_RUN_STUDIO_DOCKER_TEST", []),
    ("resolve", "MOZAIKS_RUN_REPOSITORY_DOCKER_PROOF", []),
    ("run-studio", "MOZAIKS_RUN_ACP_CONTAINER_PROOF", []),
    ("run-studio", "MOZAIKS_RUN_ACP_WORKER_IMAGE_PROOF", []),
    ("run-backend", "MOZAIKS_RUN_SEALED_DOCKER_SMOKE", []),
    ("run-backend", "MOZAIKS_RUN_SUBSCRIPTION_TOKEN_DOCKER_SMOKE", []),
    ("run-infra", "MOZAIKS_TEST_CONTAINED_SMOKE_IMAGE", []),
    ("run-infra", "MOZAIKS_QUALIFICATION_TEST_IMAGE", []),
    ("run-studio", None, ["info", "build", "backend"]),
    ("run-backend", None, ["info", "compose-version", "compose-up"]),
    ("run-infra", None, ["info", "compose-version", "compose-up"]),
])
def test_automated_docker_launch_refuses_before_work(tmp_path, entry, marker, expected):
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell 7 (pwsh) is not installed")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("run-studio", "run-backend", "run-infra", "validator-image", "listening-ports", "dev-path-selection"):
        shutil.copyfile(REPO_ROOT / "scripts" / f"{name}.ps1", scripts / f"{name}.ps1")
    compose = tmp_path / "infra/compose/docker-compose.yml"
    compose.parent.mkdir(parents=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    trace = tmp_path / "events"
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATHEXT", "TEMP", "TMP") if k in os.environ}
    env.update(PATH=str(Path(pwsh).resolve().parent), HOME=str(tmp_path), CI="true", ENV="test",
               MOZAIKS_RUN_STUDIO_DOCKER_TEST="0", POWERSHELL_TELEMETRY_OPTOUT="1",
               POWERSHELL_UPDATECHECK="Off", ENTRY=str(scripts / f"{entry}.ps1"), PROBE=entry,
               TRACE_PATH=str(trace))
    command = [pwsh, "-NoProfile", "-NonInteractive", "-Command", _LAUNCH_PROBE]
    if marker == "supervised":
        if sys.platform not in ("linux", "win32"):
            pytest.skip("The acceptance supervisor requires Linux or Windows")
        from scripts.isolated_journey_supervisor import (
            IsolatedJourneySupervisor,
            JourneyProcessError,
        )

        log = tmp_path / "launcher.log"
        original = env.copy()
        with pytest.raises(JourneyProcessError, match="exit code 41"):
            with IsolatedJourneySupervisor(timeout_seconds=30) as owner:
                owner.wait(owner.start(entry, command, cwd=tmp_path, env=env, output_path=log))
        assert owner.cleanup_verified
        assert env == original
        assert not trace.exists()
        reason = log.read_text(encoding="utf-8")
        assert "Docker Desktop" in reason and "VHDX" in reason and "backing volume" in reason
        return
    if marker:
        env[marker] = _BUILT_IMAGE_ID if marker.endswith("_IMAGE") else "1"
    result = subprocess.run(command, env=env, cwd=tmp_path, text=True, capture_output=True, timeout=30)
    assert (trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []) == expected
    if marker:
        assert result.returncode == 41
        assert "Docker Desktop" in result.stderr and "VHDX" in result.stderr
        assert "backing volume" in result.stderr and "native Linux" in result.stderr
    else:
        assert result.returncode == 36, result.stderr  # the simulated allocation failure


async def test_windows_heavy_tests_refuse_before_configuration_or_allocation(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from scripts import _docker_test_run as guard
    from scripts import isolated_journey_supervisor as supervisor
    from tests import test_generated_app_container_smoke as smoke

    def unexpected(*args, **kwargs):
        pytest.fail("unverified Desktop reached configuration, allocation or materialization")

    monkeypatch.setattr(guard.sys, "platform", "win32")
    monkeypatch.setattr(supervisor, "os", SimpleNamespace(name="nt"))
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "unverified"))
    monkeypatch.setenv("MOZAIKS_RUN_REPO_HOST_DOCKER_SMOKE", "1")
    monkeypatch.setenv("MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE", "1")
    monkeypatch.setattr(guard, "_exclusive", unexpected)
    monkeypatch.setattr(guard._Docker, "command", unexpected)
    monkeypatch.setattr(smoke, "_assemble_from_payload", unexpected)
    message = "Docker Desktop.*VHDX.*backing volume.*native Linux"
    with pytest.raises(guard.GuardError, match=message):
        guard.ci_preflight()
    with pytest.raises(guard.GuardError, match=message):
        smoke.test_repo_host_image_serves_health()
    with pytest.raises(guard.GuardError, match=message):
        await smoke.test_materialized_generated_app_image_boots_and_serves_runtime(tmp_path)
    with pytest.raises(guard.GuardError, match=message):
        with supervisor.IsolatedJourneySupervisor.docker_journey(timeout_seconds=10, workspace=tmp_path):
            pytest.fail("unverified Desktop reached a supervised service")
