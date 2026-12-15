"""The exact Mozaiks commit a generated app pins, and the named refusals when it cannot."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.metadata
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest

from mozaiksai import source_revision
from mozaiksai.source_revision import (
    RUNTIME_REFUSAL_MESSAGES,
    RUNTIME_SOURCE_PATHS,
    RuntimeRevision,
    RuntimeRevisionRefused,
    capture_process_runtime_revision,
    current_runtime_revision,
    is_runtime_requirement_line,
    resolve_runtime_revision,
    runtime_requirement,
    verify_runtime_published,
)

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
OTHER = "b" * 40


def _env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"MOZAIKS_FACTORY_APP_PATH", "MOZAIKS_WORKFLOWS_PATH"}}
    env.update(extra)
    return env


def _revision_bytes(commit: str = COMMIT, schema: str = "mozaiks.source_revision.v1") -> bytes:
    return (json.dumps({"schema_version": schema, "commit": commit}, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _installed(
    tmp_path: Path, *, revision: bytes | None = None, direct_url: dict | None = None, name: str = "site-packages",
) -> tuple[Path, importlib.metadata.Distribution]:
    """An installed wheel layout whose RECORD hashes every file it lists."""
    site = tmp_path / name
    files = {"mozaiksai/__init__.py": b"", "factory_app/__init__.py": b"", "mozaiks_cli/__init__.py": b""}
    if revision is not None:
        files["mozaiksai/_build_revision.json"] = revision
    record = []
    for relative, raw in files.items():
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        (site / relative).write_bytes(raw)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
        record.append(f"{relative},sha256={digest},{len(raw)}")
    info = site / "mozaiks-0.2.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: mozaiks\nVersion: 0.2.0\n", encoding="utf-8")
    if direct_url is not None:
        (info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
        record.append("mozaiks-0.2.0.dist-info/direct_url.json,,")
    (info / "RECORD").write_text("\n".join(record) + "\n", encoding="utf-8")
    return site, importlib.metadata.PathDistribution(info)


def _resolve(root: Path, *, distribution=None, env: dict[str, str] | None = None) -> RuntimeRevision:
    return resolve_runtime_revision(
        package_dir=root / "mozaiksai",
        sibling_dirs={"factory_app": root / "factory_app", "mozaiks_cli": root / "mozaiks_cli"},
        distribution=distribution,
        env=_env() if env is None else env,
    )


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A clean Git checkout of the packaged roots plus files outside the package."""
    root = tmp_path / "checkout"
    for relative, text in {
        "mozaiksai/__init__.py": "",
        "mozaiksai/version.py": '__version__ = "0.0.0"\n',
        "factory_app/__init__.py": "",
        "factory_app/workflows/README.md": "workflows\n",
        "mozaiks_cli/__init__.py": "",
        "setup.py": "",
        "AGENTS.md": "agents\n",
        ".gitignore": "__pycache__/\n",
    }.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding="utf-8")
    _git(root.parent, "init", "--quiet", str(root))
    for key, value in (("core.autocrlf", "false"), ("commit.gpgsign", "false"),
                       ("user.name", "Revision Test"), ("user.email", "revision-test@example.invalid")):
        _git(root, "config", key, value)
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "fixture")
    return root


# --- installed distributions -------------------------------------------------


def test_installed_wheel_pins_its_verified_revision_file(tmp_path):
    site, distribution = _installed(tmp_path, revision=_revision_bytes())
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_revision_file")


def test_archive_install_pins_the_commit_in_its_canonical_url(tmp_path):
    url = f"https://github.com/BlocUnited-LLC/mozaiks/archive/{COMMIT}.zip"
    site, distribution = _installed(tmp_path, direct_url={"url": url, "archive_info": {}})
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_archive_url")


@pytest.mark.parametrize("url", [
    f"https://github.com/someone-else/mozaiks/archive/{COMMIT}.zip",
    f"https://codeload.github.com/BlocUnited-LLC/mozaiks/zip/{COMMIT}",
    "https://github.com/BlocUnited-LLC/mozaiks/archive/main.zip",
    f"https://github.com/BlocUnited-LLC/mozaiks/archive/{COMMIT.upper()}.zip",
])
def test_noncanonical_archive_url_is_unknown(tmp_path, url):
    site, distribution = _installed(tmp_path, direct_url={"url": url, "archive_info": {}})
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"


@pytest.mark.parametrize("problem", ["tampered", "oversize", "schema", "not_hex", "vcs_mismatch"])
def test_unverifiable_revision_file_is_unknown(tmp_path, problem):
    revision = {
        "oversize": _revision_bytes()[:-2] + b" " * 600 + b"}\n",
        "schema": _revision_bytes(schema="mozaiks.source_revision.v0"),
        "not_hex": _revision_bytes(commit="g" * 40),
    }.get(problem, _revision_bytes())
    direct = {"url": "git+https://example.invalid/mozaiks", "vcs_info": {"vcs": "git", "commit_id": OTHER}}
    site, distribution = _installed(tmp_path, revision=revision, direct_url=direct if problem == "vcs_mismatch" else None)
    if problem == "tampered":
        (site / "mozaiksai/_build_revision.json").write_bytes(_revision_bytes(OTHER))
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"


def test_docker_context_without_metadata_is_unknown(tmp_path):
    # `pip install .` from a build context without .git and without the build argument.
    site, distribution = _installed(tmp_path, direct_url={"url": "file:///build", "dir_info": {}})
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    assert "no Git checkout" in refused.value.detail


def _editable(tmp_path: Path) -> importlib.metadata.Distribution:
    """The owner's local Studio: an editable install whose RECORD lists only the finder."""
    info = tmp_path / "editable" / "mozaiks-0.2.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: mozaiks\nVersion: 0.2.0\n", encoding="utf-8")
    (info / "direct_url.json").write_text(json.dumps({"url": "file:///checkout", "dir_info": {"editable": True}}))
    (info / "RECORD").write_text("__editable__.mozaiks-0.2.0.pth,,\n", encoding="utf-8")
    return importlib.metadata.PathDistribution(info)


@pytest.mark.parametrize("binding", ["shadowed", "editable"])
def test_metadata_not_describing_the_imported_package_is_ignored(tmp_path, checkout, binding):
    # A PYTHONPATH checkout shadows an installed wheel, or the install is editable:
    # the installed record says nothing about the imported code.
    if binding == "shadowed":
        _, distribution = _installed(tmp_path, revision=_revision_bytes(OTHER))
    else:
        distribution = _editable(tmp_path)
    assert _resolve(checkout, distribution=distribution) == RuntimeRevision(_git(checkout, "rev-parse", "HEAD"), "git_checkout")


# --- Git checkouts -----------------------------------------------------------


@pytest.mark.asyncio
async def test_clean_pushed_checkout_pins_and_the_archive_check_is_cached(checkout):
    revision = _resolve(checkout)
    assert revision.evidence == "git_checkout" and revision.commit == _git(checkout, "rev-parse", "HEAD")
    requests: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "github.com":
            return httpx.Response(302, headers={"location": f"https://codeload.github.com/BlocUnited-LLC/mozaiks/zip/{revision.commit}"})
        return httpx.Response(200)

    transport = httpx.MockTransport(github)
    await verify_runtime_published(revision.commit, transport=transport)
    assert [(request.method, request.url.host) for request in requests] == [("HEAD", "github.com"), ("HEAD", "codeload.github.com")]
    assert str(requests[0].url) == f"https://github.com/BlocUnited-LLC/mozaiks/archive/{revision.commit}.zip"
    await verify_runtime_published(revision.commit, transport=transport)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_unpushed_commit_is_unpublished_and_not_cached(checkout):
    commit = _resolve(checkout).commit
    requests: list[httpx.Request] = []

    def missing(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404)

    for _ in range(2):
        with pytest.raises(RuntimeRevisionRefused) as refused:
            await verify_runtime_published(commit, transport=httpx.MockTransport(missing))
        assert refused.value.code == "RUNTIME_REVISION_UNPUBLISHED"
        assert refused.value.retryable is True
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["offline", "503"])
async def test_unreachable_archive_is_unverified(outcome):
    def respond(request: httpx.Request) -> httpx.Response:
        if outcome == "offline":
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(503)

    with pytest.raises(RuntimeRevisionRefused) as refused:
        await verify_runtime_published(COMMIT, transport=httpx.MockTransport(respond))
    assert refused.value.code == "RUNTIME_REVISION_UNVERIFIED"


@pytest.mark.parametrize("change", ["modified_runtime_file", "untracked_workflow_file"])
def test_uncommitted_packaged_change_is_dirty(checkout, change):
    if change == "modified_runtime_file":
        (checkout / "mozaiksai/version.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    else:
        (checkout / "factory_app/workflows/new_step.yaml").write_text("step: new\n", encoding="utf-8")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"
    assert refused.value.retryable is False


def test_editable_install_with_unrelated_dirty_files_still_pins(tmp_path, checkout):
    # The owner's local Studio: an editable install, an edited AGENTS.md and local
    # tooling. None of that is runtime code.
    (checkout / "AGENTS.md").write_text("local edits\n", encoding="utf-8")
    (checkout / "scripts").mkdir()
    (checkout / "scripts/x.ps1").write_text("Write-Output local\n", encoding="utf-8")
    (checkout / ".claude").mkdir()
    (checkout / ".claude/settings.json").write_text("{}\n", encoding="utf-8")
    (checkout / "mozaiksai/__pycache__").mkdir()
    (checkout / "mozaiksai/__pycache__/version.cpython-313.pyc").write_bytes(b"\0")
    expected = RuntimeRevision(_git(checkout, "rev-parse", "HEAD"), "git_checkout")
    assert _resolve(checkout, distribution=_editable(tmp_path)) == expected
    assert _resolve(checkout) == expected


def test_missing_git_binary_is_unknown(checkout, monkeypatch):
    def no_git(*_args, **_kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(source_revision.subprocess, "run", no_git)
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"


def test_package_below_another_repository_root_is_unknown(checkout):
    nested = checkout / "vendor" / "copy"
    for relative in ("mozaiksai/__init__.py", "factory_app/__init__.py", "mozaiks_cli/__init__.py"):
        (nested / relative).parent.mkdir(parents=True, exist_ok=True)
        (nested / relative).write_text("", encoding="utf-8")
    (nested / ".git").mkdir()  # not a repository of its own
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(nested)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"


@pytest.mark.parametrize("variable", ["MOZAIKS_FACTORY_APP_PATH", "MOZAIKS_WORKFLOWS_PATH"])
def test_factory_paths_outside_the_running_checkout_are_unknown(checkout, tmp_path, variable):
    elsewhere = tmp_path / "elsewhere" / "factory_app"
    elsewhere.mkdir(parents=True)
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout, env=_env(**{variable: str(elsewhere)}))
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    inside = checkout / "factory_app" / ("workflows" if variable == "MOZAIKS_WORKFLOWS_PATH" else "")
    assert _resolve(checkout, env=_env(**{variable: str(inside)})).evidence == "git_checkout"


def test_factory_app_imported_from_another_root_is_unknown(checkout, tmp_path):
    with pytest.raises(RuntimeRevisionRefused) as refused:
        resolve_runtime_revision(
            package_dir=checkout / "mozaiksai",
            sibling_dirs={"factory_app": tmp_path / "other" / "factory_app", "mozaiks_cli": checkout / "mozaiks_cli"},
            distribution=None, env=_env(),
        )
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"


# --- process snapshot --------------------------------------------------------


def _scripted_process(monkeypatch, states: list[RuntimeRevision | RuntimeRevisionRefused]) -> None:
    def resolve() -> RuntimeRevision:
        state = states[0] if len(states) == 1 else states.pop(0)
        if isinstance(state, RuntimeRevisionRefused):
            raise state
        return state

    monkeypatch.setattr(source_revision, "_resolve_process_revision", resolve)


def test_checkout_moved_after_start_is_dirty(monkeypatch):
    _scripted_process(monkeypatch, [RuntimeRevision(COMMIT, "git_checkout"), RuntimeRevision(OTHER, "git_checkout")])
    assert capture_process_runtime_revision() == RuntimeRevision(COMMIT, "git_checkout")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        current_runtime_revision()
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"
    assert "restart Studio" in refused.value.detail


def test_dirty_at_start_stays_refused_after_cleanup(monkeypatch):
    _scripted_process(monkeypatch, [
        RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", "uncommitted"), RuntimeRevision(COMMIT, "git_checkout"),
    ])
    assert isinstance(capture_process_runtime_revision(), RuntimeRevisionRefused)
    with pytest.raises(RuntimeRevisionRefused) as refused:
        current_runtime_revision()
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"


def test_unchanged_process_pins(monkeypatch):
    _scripted_process(monkeypatch, [RuntimeRevision(COMMIT, "git_checkout")])
    capture_process_runtime_revision()
    assert current_runtime_revision() == RuntimeRevision(COMMIT, "git_checkout")
    assert current_runtime_revision().commit == COMMIT


def test_real_process_inputs_resolve_or_refuse_by_name():
    try:
        revision = source_revision._resolve_process_revision()
    except RuntimeRevisionRefused as refusal:
        assert refusal.code in RUNTIME_REFUSAL_MESSAGES
    else:
        assert len(revision.commit) == 40


# --- helpers -----------------------------------------------------------------


def test_runtime_requirement_is_the_exact_archive_line():
    assert runtime_requirement(COMMIT) == f"mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/{COMMIT}.zip"
    for invalid in ("A" * 40, "a" * 39, "main", COMMIT + "\n"):
        with pytest.raises(ValueError):
            runtime_requirement(invalid)


@pytest.mark.parametrize("line,expected", [
    ("mozaiks==0.2.0", True),
    ("Mozaiks[azure]>=0.2", True),
    ("mozaiks", True),
    (runtime_requirement(COMMIT), True),
    ("mozaiks @ file:///C:/src/mozaiks", True),
    ("-e git+https://example.invalid/mozaiks.git#egg=mozaiks", True),
    ("./vendor/mozaiks-0.2.0-py3-none-any.whl", True),
    ("http://host.docker.internal:8080/mozaiks-0.2.0-py3-none-any.whl", True),
    ("mozaiksai", False),
    ("mozaiks-ops @ git+https://example.invalid/ops.git", False),
    ("git+https://example.invalid/ops.git#egg=mozaiks-ops", False),
    ("# mozaiks==0.2.0", False),
    ("httpx", False),
    ("", False),
])
def test_runtime_requirement_lines_are_recognized(line, expected):
    assert is_runtime_requirement_line(line) is expected


def test_refusal_messages_are_plain_and_path_free():
    assert set(RUNTIME_REFUSAL_MESSAGES) == {
        "RUNTIME_REVISION_UNKNOWN", "RUNTIME_REVISION_DIRTY",
        "RUNTIME_REVISION_UNPUBLISHED", "RUNTIME_REVISION_UNVERIFIED",
    }
    for code, message in RUNTIME_REFUSAL_MESSAGES.items():
        refusal = RuntimeRevisionRefused(code, r"C:\private\path")
        assert refusal.message == message and len(message) > 40
        assert "\\" not in message and "/" not in message and "RUNTIME_" not in message
    with pytest.raises(ValueError):
        RuntimeRevisionRefused("RUNTIME_SOMETHING_ELSE")


def test_runtime_source_paths_cover_every_packaged_root():
    tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"))
    includes = next(
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "PACKAGE_INCLUDES" for t in node.targets)
    )
    roots = {ast.literal_eval(item).split(".", 1)[0] for item in includes.elts}
    package_dirs = {
        ast.literal_eval(keyword.value)["mozaiks_chat_ui"]
        for node in ast.walk(tree) if isinstance(node, ast.Call)
        for keyword in node.keywords if keyword.arg == "package_dir"
    }
    assert roots | package_dirs | {"pyproject.toml", "setup.py", "MANIFEST.in"} <= set(RUNTIME_SOURCE_PATHS)
    assert source_revision.REVISION_FILE == "mozaiksai/_build_revision.json"
    assert '"mozaiks.source_revision.v1"' in (ROOT / "setup.py").read_text(encoding="utf-8")


def test_studio_image_records_the_revision_only_from_its_build_argument():
    dockerfile = (ROOT / "infra/docker/Dockerfile").read_text(encoding="utf-8")
    argument = dockerfile.index("ARG MOZAIKS_SOURCE_REVISION=")
    assert argument < dockerfile.index("rm -f mozaiksai/_build_revision.json") < dockerfile.index("pip install .")
    assert "grep -Eqx '[0-9a-f]{40}'" in dockerfile
    assert '\'{"commit":"%s","schema_version":"mozaiks.source_revision.v1"}\\n\'' in dockerfile
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "mozaiksai/_build_revision.json" in ignored
    prod = (ROOT / "infra/compose/docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "MOZAIKS_SOURCE_REVISION: ${MOZAIKS_SOURCE_REVISION:-}" in prod
    assert "factory_app/workflows:/app/factory_app/workflows" not in prod
    assert "MOZAIKS_WORKFLOWS_PATH:" not in prod
