"""The exact Mozaiks commit a generated app pins, and the named refusals when it cannot."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from mozaiksai import source_revision
from mozaiksai.source_revision import (
    RUNTIME_REFUSAL_MESSAGES,
    RUNTIME_REFUSAL_REASONS,
    RUNTIME_SOURCE_PATHS,
    RuntimeRevision,
    RuntimeRevisionRefused,
    capture_process_runtime_revision,
    current_runtime_revision,
    image_runtime_revision,
    is_runtime_requirement_line,
    pinned_runtime_extras,
    require_validator_runtime,
    resolve_runtime_revision,
    runtime_archive_url,
    runtime_requirement,
    verify_runtime_published,
)

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40
OTHER = "b" * 40
MAIN_HEAD = "c" * 40
BRANCH_PATH = "/repos/BlocUnited-LLC/mozaiks/branches/main"


def _github(compare: httpx.Response, requests: list[httpx.Request] | None = None):
    """GitHub answering the main branch's head, then ``compare`` for the comparison."""

    def respond(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.url.path == BRANCH_PATH:
            return httpx.Response(200, json={"name": "main", "commit": {"sha": MAIN_HEAD}})
        return compare

    return respond


def _env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"MOZAIKS_FACTORY_APP_PATH", "MOZAIKS_WORKFLOWS_PATH"}}
    env.update(extra)
    return env


def _revision_bytes(commit: str = COMMIT, schema: str = "mozaiks.source_revision.v1") -> bytes:
    return (json.dumps({"schema_version": schema, "commit": commit}, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _installed(
    tmp_path: Path, *, revision: bytes | None = None, direct_url: dict | None = None, name: str = "site-packages",
    assets: dict[str, bytes] | None = None,
) -> tuple[Path, importlib.metadata.Distribution]:
    """An installed wheel layout whose RECORD hashes every file it lists."""
    site = tmp_path / name
    files = {"mozaiksai/__init__.py": b"", "factory_app/__init__.py": b"", "mozaiks_cli/__init__.py": b""}
    files.update(assets or {})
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


@pytest.mark.parametrize("change", ["edited", "added", "removed", "unhashed"])
def test_installed_sources_must_be_the_files_the_distribution_recorded(tmp_path, change):
    # A hot patch in site-packages (for example through docker exec) runs code
    # the recorded commit does not contain.
    url = f"https://github.com/BlocUnited-LLC/mozaiks/archive/{COMMIT}.zip"
    for evidence, kwargs in (("installed_revision_file", {"revision": _revision_bytes()}),
                             ("installed_archive_url", {"direct_url": {"url": url, "archive_info": {}}})):
        site, distribution = _installed(tmp_path, name=f"{evidence}-{change}", **kwargs)
        assert _resolve(site, distribution=distribution).evidence == evidence
        if change == "edited":
            (site / "factory_app/__init__.py").write_text("PATCHED = True\n", encoding="utf-8")
        elif change == "added":
            (site / "mozaiksai/core").mkdir()
            (site / "mozaiksai/core/injected.py").write_text("X = 1\n", encoding="utf-8")
        elif change == "removed":
            (site / "mozaiks_cli/__init__.py").unlink()
        else:
            record = site / "mozaiks-0.2.0.dist-info" / "RECORD"
            record.write_text(record.read_text(encoding="utf-8").replace(
                "mozaiks_cli/__init__.py,sha256=", "mozaiks_cli/__init__.py,md5=",
            ), encoding="utf-8")
        with pytest.raises(RuntimeRevisionRefused) as refused:
            _resolve(site, distribution=distribution)
        expected = "RUNTIME_REVISION_UNKNOWN" if change == "unhashed" else "RUNTIME_REVISION_DIRTY"
        assert refused.value.code == expected, refused.value.detail


# What a wheel ships beside its Python sources, each of which decides what a
# build produces or runs (MANIFEST.in and setup.py package-data).
_PACKAGED_ASSETS = {
    "factory_app/workflows/AppGenerator/agents.yaml": b"agents: []\n",
    "factory_app/build_context/mozaikspay/templates/services/integrations/mozaikspay_client.py.j2": b"# client\n",
    "factory_app/build_context/AppGenerator/templates/ui/page.jsx": b"export default () => null\n",
    "web_shell/src/main.jsx": b"export const shell = 1\n",
    "mozaiks_chat_ui/src/app/MozaiksApp.jsx": b"export const app = 1\n",
    "web_shell/package-lock.json": b"{}\n",
}


@pytest.mark.parametrize("asset", sorted(set(_PACKAGED_ASSETS) - source_revision.INSTALLED_MUTABLE_FILES))
@pytest.mark.parametrize("change", ["edited", "removed"])
def test_installed_packaged_assets_must_be_the_files_the_distribution_recorded(tmp_path, asset, change):
    # Builder YAML, pack templates and shipped frontend sources change what a
    # build produces as much as Python does: a mismatched RECORD hash means the
    # running Studio is not the recorded commit.
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), assets=_PACKAGED_ASSETS)
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_revision_file")
    if change == "edited":
        (site / asset).write_bytes((site / asset).read_bytes() + b"// patched\n")
    else:
        (site / asset).unlink()
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"
    assert asset in refused.value.detail


@pytest.mark.parametrize("added", [
    "factory_app/workflows/Injected/agents.yaml",
    "factory_app/build_context/mozaikspay/templates/services/extra.py.j2",
    "web_shell/src/injected.jsx",
    "mozaiks_chat_ui/src/injected.js",
    "mozaiksai/notes.txt",
])
def test_unlisted_file_in_an_installed_package_is_dirty(tmp_path, added):
    # An added workflow folder, template or component is loaded like a shipped one.
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), assets=_PACKAGED_ASSETS)
    (site / added).parent.mkdir(parents=True, exist_ok=True)
    (site / added).write_bytes(b"x\n")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"
    assert added in refused.value.detail


@pytest.mark.parametrize("folder", ["build", "dist"])
def test_added_workflow_under_an_output_named_folder_is_dirty(tmp_path, folder):
    # Workflow discovery loads factory_app/workflows/build/ like any workflow,
    # so a checkout's output-directory names must not hide it when installed.
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), assets=_PACKAGED_ASSETS)
    added = f"factory_app/workflows/{folder}/orchestrator.yaml"
    (site / added).parent.mkdir(parents=True)
    (site / added).write_text("workflow_name: Injected\n", encoding="utf-8")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"
    assert added in refused.value.detail


@pytest.mark.parametrize("directory", [
    "factory_app/workflows", "factory_app/build_context/mozaikspay/templates", "mozaiksai/core",
    "web_shell/src", "mozaiks_chat_ui/src",
])
def test_no_output_name_hides_an_added_file_in_an_installed_package(tmp_path, directory):
    # Every name the checkout check treats as an output (cache, build and
    # dependency trees, logs, env files, egg-info, bytecode without a source)
    # is ordinary content inside an installed package, wherever it appears.
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), assets=_PACKAGED_ASSETS)
    hidden_by_name = [
        *(f"{directory}/{part}/orchestrator.yaml" for part in sorted(source_revision._OUTPUT_PARTS)),
        f"{directory}/x.egg-info/PKG-INFO", f"{directory}/logs/logs/x.yaml", f"{directory}/run.log",
        f"{directory}/.env", f"{directory}/.env.local", f"{directory}/injected.pyc",
    ]
    for added in hidden_by_name:
        (site / added).parent.mkdir(parents=True, exist_ok=True)
        (site / added).write_bytes(b"x\n")
        with pytest.raises(RuntimeRevisionRefused) as refused:
            _resolve(site, distribution=distribution)
        assert refused.value.code == "RUNTIME_REVISION_DIRTY", added
        assert added in refused.value.detail
        (site / added).unlink()
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_revision_file")


def test_installed_mutable_outputs_do_not_block(tmp_path):
    # What a running installed Studio writes inside its own packages without
    # changing what any app runs: bytecode caches, the dependency tree and the
    # lockfile its `npm install` writes in the web shell (Vite caches inside
    # it), run logs and agent outputs beside the logs package.
    site, distribution = _installed(
        tmp_path, revision=_revision_bytes(), assets={**_PACKAGED_ASSETS, "logs/__init__.py": b""},
    )
    record = site / "mozaiks-0.2.0.dist-info" / "RECORD"
    with record.open("a", encoding="utf-8") as handle:
        handle.write("mozaiksai/__pycache__/__init__.cpython-311.pyc,,\n")
    (site / "web_shell/package-lock.json").write_bytes(b'{"lockfileVersion": 3}\n')
    for relative in ("mozaiksai/__pycache__/__init__.cpython-311.pyc", "factory_app/__pycache__/x.cpython-313.pyc",
                     "web_shell/node_modules/gyp/pylib/gyp/x.py", "web_shell/node_modules/.vite/deps/react.js",
                     "logs/logs/mozaiks.log", "logs/logs/mozaiks.log.1", "logs/agent_outputs/agent_outputs_c1.jsonl"):
        (site / relative).parent.mkdir(parents=True, exist_ok=True)
        (site / relative).write_bytes(b"\0")
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_revision_file")


def test_installed_mutable_exclusions_name_only_shipped_mutable_paths():
    # The exemptions stay narrow: each is one exact location the running
    # Studio writes, and none covers a Factory, pack template or frontend
    # source tree.
    tracked = _git(ROOT, "ls-files", "web_shell/package-lock.json", "logs").splitlines()
    assert "web_shell/package-lock.json" in tracked
    assert source_revision.INSTALLED_MUTABLE_DIRS == {"web_shell/node_modules", "logs/logs", "logs/agent_outputs"}
    assert source_revision.INSTALLED_MUTABLE_FILES == {"web_shell/package-lock.json"}
    for path in (*source_revision.INSTALLED_MUTABLE_DIRS, *source_revision.INSTALLED_MUTABLE_FILES):
        assert not path.startswith(("factory_app/", "mozaiksai/", "mozaiks_cli/", "web_shell/src/", "chat-ui/"))


def test_no_shipped_file_sits_under_an_installed_mutable_path():
    # Mutable locations are skipped when looking for added files; nothing the
    # wheel ships may live in one, or an added file beside it would go unseen.
    shipped = _git(ROOT, "ls-files", "mozaiksai", "mozaiks", "mozaiks_cli", "factory_app", "logs", "web_shell", "chat-ui/src")
    for path in shipped.splitlines():
        if path.startswith(source_revision.RUNTIME_SOURCE_EXCLUDES):
            continue
        parts = path.split("/")
        inside = ["/".join(parts[:index]) for index in range(2, len(parts))]
        assert "__pycache__" not in parts, path
        assert not any(folder in source_revision.INSTALLED_MUTABLE_DIRS for folder in inside), path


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


def test_revision_file_must_match_the_archive_it_was_installed_from(tmp_path):
    # A revision file copied into a source archive of another commit must not win.
    url = f"https://github.com/BlocUnited-LLC/mozaiks/archive/{OTHER}.zip"
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), direct_url={"url": url, "archive_info": {}})
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    assert "archive" in refused.value.detail
    agreeing = {"url": f"https://github.com/BlocUnited-LLC/mozaiks/archive/{COMMIT}.zip", "archive_info": {}}
    site, distribution = _installed(tmp_path, revision=_revision_bytes(), direct_url=agreeing, name="agreeing")
    assert _resolve(site, distribution=distribution) == RuntimeRevision(COMMIT, "installed_revision_file")


def test_revision_file_is_never_tracked_in_this_repository():
    # setup.py trusts a source-tree revision file when there is no .git.
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", "mozaiksai/_build_revision.json"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert tracked == ""
    ignored = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", "mozaiksai/_build_revision.json"], check=False,
    )
    assert ignored.returncode == 0


def test_docker_context_without_metadata_is_unknown(tmp_path):
    # `pip install .` from a build context without .git and without the build argument.
    site, distribution = _installed(tmp_path, direct_url={"url": "file:///build", "dir_info": {}})
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(site, distribution=distribution)
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    assert "no Git checkout" in refused.value.detail
    # The cause is named, not advice for a Studio that already runs from Git.
    assert refused.value.reason == "no_revision_record"
    assert "MOZAIKS_SOURCE_REVISION" in refused.value.message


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
@pytest.mark.parametrize("comparison", ["behind", "identical"])
async def test_commit_on_main_pins_and_the_check_is_cached(checkout, comparison):
    revision = _resolve(checkout)
    assert revision.evidence == "git_checkout" and revision.commit == _git(checkout, "rev-parse", "HEAD")
    requests: list[httpx.Request] = []
    compared = httpx.Response(200, json={"status": comparison, "behind_by": 3, "commits": []})
    transport = httpx.MockTransport(_github(compared, requests))
    await verify_runtime_published(revision.commit, transport=transport)
    # The branch is named by the branches endpoint and compared by its exact
    # head commit, so a tag called main can never stand in for it.
    assert [(request.method, request.url.host, request.url.path) for request in requests] == [
        ("GET", "api.github.com", BRANCH_PATH),
        ("GET", "api.github.com", f"/repos/BlocUnited-LLC/mozaiks/compare/{MAIN_HEAD}...{revision.commit}"),
    ]
    assert all(request.headers["accept"] == "application/vnd.github+json" for request in requests)
    await verify_runtime_published(revision.commit, transport=transport)
    assert len(requests) == 2


def test_mainline_urls_name_the_branch_and_compare_exact_commits():
    assert source_revision.MAINLINE_BRANCH_URL.endswith("/repos/BlocUnited-LLC/mozaiks/branches/main")
    assert source_revision.MAINLINE_COMPARE_URL.endswith("/compare/{main}...{commit}")
    assert "compare/main" not in source_revision.MAINLINE_COMPARE_URL


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", [
    httpx.Response(404, json={"message": "Branch not found"}),
    httpx.Response(403, json={"message": "API rate limit exceeded"}),
    httpx.Response(200, json={"name": "main", "commit": {"sha": "not-a-commit"}}),
    httpx.Response(200, json={"name": "release", "commit": {"sha": MAIN_HEAD}}),
    httpx.Response(200, content=b"not json"),
])
async def test_unreadable_main_branch_is_unverified_and_never_compared(branch):
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return branch

    with pytest.raises(RuntimeRevisionRefused) as refused:
        await verify_runtime_published(COMMIT, transport=httpx.MockTransport(respond))
    assert refused.value.code == "RUNTIME_REVISION_UNVERIFIED" and refused.value.reason == "github_error"
    assert [request.url.path for request in requests] == [BRANCH_PATH]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(404, json={"message": "Not Found"}),  # never pushed
    # GitHub serves a fork's commit, or one on a branch that never merged,
    # through the upstream archive URL; it is still not Mozaiks main.
    httpx.Response(200, json={"status": "ahead", "ahead_by": 6}),
    httpx.Response(200, json={"status": "diverged", "ahead_by": 1, "behind_by": 4}),
])
async def test_commit_not_on_main_is_unpublished_and_rechecked_after_a_minute(response, monkeypatch):
    requests: list[httpx.Request] = []
    now = [1000.0]
    monkeypatch.setattr(source_revision, "_clock", lambda: now[0])

    for elapsed in (0.0, 59.0, 61.0):
        now[0] = 1000.0 + elapsed
        with pytest.raises(RuntimeRevisionRefused) as refused:
            await verify_runtime_published(COMMIT, transport=httpx.MockTransport(_github(response, requests)))
        assert refused.value.code == "RUNTIME_REVISION_UNPUBLISHED"
        assert refused.value.retryable is True
        assert "main" in refused.value.message and "--vendor-runtime" in refused.value.message
    # The repeat within a minute is answered from memory; the check after it asks again.
    assert len([request for request in requests if request.url.path != BRANCH_PATH]) == 2


@pytest.mark.asyncio
async def test_rate_limited_check_is_not_repeated_by_every_poll(monkeypatch):
    requests: list[httpx.Request] = []
    now = [0.0]
    monkeypatch.setattr(source_revision, "_clock", lambda: now[0])
    answers = [httpx.Response(403, json={"message": "API rate limit exceeded"}),
               httpx.Response(200, json={"status": "behind"})]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == BRANCH_PATH:
            return httpx.Response(200, json={"name": "main", "commit": {"sha": MAIN_HEAD}})
        requests.append(request)
        return answers[len(requests) - 1]

    for _ in range(5):  # a Launch page polling for a minute
        with pytest.raises(RuntimeRevisionRefused) as refused:
            await verify_runtime_published(COMMIT, transport=httpx.MockTransport(respond))
        assert refused.value.reason == "github_error"
        now[0] += 10.0
    now[0] = 61.0
    await verify_runtime_published(COMMIT, transport=httpx.MockTransport(respond))
    await verify_runtime_published(COMMIT, transport=httpx.MockTransport(respond))
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_unreachable_github_is_unverified_and_says_to_check_the_connection():
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    with pytest.raises(RuntimeRevisionRefused) as refused:
        await verify_runtime_published(COMMIT, transport=httpx.MockTransport(offline))
    assert refused.value.code == "RUNTIME_REVISION_UNVERIFIED"
    assert refused.value.reason is None
    assert "Check the connection" in refused.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(403, json={"message": "API rate limit exceeded"}),
    httpx.Response(429),
    httpx.Response(503),
    httpx.Response(200, json={"status": "unexpected"}),
    httpx.Response(200, content=b"not json"),
])
async def test_github_error_is_unverified_without_blaming_the_connection(response):
    with pytest.raises(RuntimeRevisionRefused) as refused:
        await verify_runtime_published(COMMIT, transport=httpx.MockTransport(_github(response)))
    assert refused.value.code == "RUNTIME_REVISION_UNVERIFIED" and refused.value.retryable is True
    assert refused.value.reason == "github_error"
    assert "connection" not in refused.value.message and "GitHub answered" in refused.value.message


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


@pytest.mark.parametrize("hiding", ["assume_unchanged", "skip_worktree", "info_exclude", "gitignore_pattern", "pricing_catalog"])
def test_packaged_change_hidden_from_git_status_is_dirty(checkout, hiding):
    if hiding in ("assume_unchanged", "skip_worktree"):
        flag = "--assume-unchanged" if hiding == "assume_unchanged" else "--skip-worktree"
        _git(checkout, "update-index", flag, "mozaiksai/version.py")
        (checkout / "mozaiksai/version.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    elif hiding == "info_exclude":
        (checkout / ".git/info/exclude").write_text("factory_app/workflows/Injected/\n", encoding="utf-8")
        (checkout / "factory_app/workflows/Injected").mkdir()
        (checkout / "factory_app/workflows/Injected/orchestrator.yaml").write_text("injected: 1\n", encoding="utf-8")
    elif hiding == "gitignore_pattern":
        (checkout / ".gitignore").write_text("__pycache__/\nlib/\n", encoding="utf-8")
        _git(checkout, "commit", "--quiet", "-am", "ignore lib")
        (checkout / "mozaiksai/lib").mkdir()
        (checkout / "mozaiksai/lib/__init__.py").write_text("X = 1\n", encoding="utf-8")
    else:
        # pricing reads this tracked catalog from the checkout root first.
        catalog = checkout / "ai-pricing/catalogs/usage-pricing.generated.json"
        catalog.parent.mkdir(parents=True)
        catalog.write_text("{}\n", encoding="utf-8")
        _git(checkout, "add", ".")
        _git(checkout, "commit", "--quiet", "-m", "pricing")
        catalog.write_text('{"changed": true}\n', encoding="utf-8")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"


def test_replacement_object_cannot_make_a_changed_checkout_look_clean(checkout):
    # `git replace` makes git status compare against another commit's tree,
    # while HEAD still names the original commit that would be pinned.
    original = _git(checkout, "rev-parse", "HEAD")
    (checkout / "mozaiksai/version.py").write_text("REPLACED = True\n", encoding="utf-8")
    _git(checkout, "commit", "--quiet", "-am", "replacement")
    replacement = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "replace", original, replacement)
    _git(checkout, "reset", "--soft", original)
    assert _git(checkout, "status", "--porcelain") == ""  # what plain git reports
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"


@pytest.mark.parametrize("variable", ["config_env", "git_dir", "index_file"])
def test_git_variables_of_the_caller_do_not_decide(checkout, tmp_path, variable):
    (checkout / "mozaiksai/injected.py").write_text("X = 1\n", encoding="utf-8")
    if variable == "config_env":
        # GIT_CONFIG_* injecting an excludes file that hides the new file.
        excludes = tmp_path / "excludes"
        excludes.write_text("mozaiksai/injected.py\n", encoding="utf-8")
        env = _env(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.excludesFile", GIT_CONFIG_VALUE_0=str(excludes))
    elif variable == "git_dir":
        # Another repository whose HEAD and index describe other files.
        other = tmp_path / "other"
        _git(tmp_path, "init", "--quiet", str(other))
        env = _env(GIT_DIR=str(checkout / ".git"), GIT_OBJECT_DIRECTORY=str(other / ".git" / "objects"))
    else:
        env = _env(GIT_INDEX_FILE=str(tmp_path / "missing-index"))
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout, env=env)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"


def test_runtime_source_excludes_are_exactly_what_manifest_prunes_under_packaged_paths():
    pruned = {
        line.split()[1] for line in (ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
        if line.startswith("prune ")
    }
    packaged = {path for path in pruned if any(path.startswith(root + "/") for root in RUNTIME_SOURCE_PATHS)}
    assert set(source_revision.RUNTIME_SOURCE_EXCLUDES) == packaged


def test_edit_to_a_pruned_test_file_does_not_block_pinning(checkout):
    # Playwright specs and snapshots never ship in a package.
    spec = checkout / "web_shell/playwright/apps.spec.js"
    spec.parent.mkdir(parents=True)
    spec.write_text("test('x', () => {})\n", encoding="utf-8")
    (checkout / "web_shell/main.jsx").write_text("export {}\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "--quiet", "-m", "web shell")
    spec.write_text("test('changed', () => {})\n", encoding="utf-8")
    (checkout / "web_shell/playwright/new-snapshot.png").write_bytes(b"\x89PNG")
    assert _resolve(checkout).commit == _git(checkout, "rev-parse", "HEAD")
    (checkout / "web_shell/main.jsx").write_text("export const changed = 1\n", encoding="utf-8")
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout)
    assert refused.value.code == "RUNTIME_REVISION_DIRTY"


def test_dockerignore_keeps_every_allowed_output_out_of_images():
    # An output the clean check allows beside committed files must never reach
    # an image that records the commit.
    ignored = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    for part in source_revision._OUTPUT_PARTS:
        assert f"**/{part}/" in ignored, part
    for pattern in ("**/.env", "**/.env.*", "!**/.env.example", "**/*.egg-info/", "**/*.log", "**/*.py[cod]"):
        assert pattern in ignored, pattern


def test_ignored_build_cache_and_local_outputs_still_pin(checkout):
    # What a working Studio checkout carries under packaged paths without
    # running different code: dependency trees, builds, caches, run logs, local env.
    (checkout / ".gitignore").write_text(
        "__pycache__/\nnode_modules/\ndist/\n*.egg-info/\nlogs/logs/\n.env.local\nmozaiksai/core/cache/\n",
        encoding="utf-8",
    )
    _git(checkout, "commit", "--quiet", "-am", "ignore outputs")
    for relative, text in {
        "chat-ui/node_modules/react/index.js": "module.exports = 1\n",
        "web_shell/dist/index.html": "<html></html>\n",
        "web_shell/.env.local": "VITE_X=1\n",
        "logs/logs/mozaiks.log": "started\n",
        "mozaiks.egg-info/PKG-INFO": "Name: mozaiks\n",
        "mozaiksai/core/cache/__pycache__/x.cpython-313.pyc": "\0",
    }.items():
        (checkout / relative).parent.mkdir(parents=True, exist_ok=True)
        (checkout / relative).write_text(text, encoding="utf-8")
    assert _resolve(checkout).evidence == "git_checkout"


def test_clean_head_command_prints_only_a_clean_commit(checkout):
    # The program the validator image launcher runs, from the checkout itself.
    program = (
        "import sys; sys.path.insert(0, sys.argv[1]); from mozaiksai.source_revision import main; "
        "sys.exit(main(['--clean-head', '--root', sys.argv[2]]))"
    )
    clean = subprocess.run([sys.executable, "-I", "-c", program, str(ROOT), str(checkout)],
                           capture_output=True, text=True, check=False)
    assert (clean.returncode, clean.stdout.strip()) == (0, _git(checkout, "rev-parse", "HEAD"))
    (checkout / "mozaiksai/version.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    dirty = subprocess.run([sys.executable, "-I", "-c", program, str(ROOT), str(checkout)],
                           capture_output=True, text=True, check=False)
    assert dirty.returncode == 1 and dirty.stdout == ""
    assert "RUNTIME_REVISION_DIRTY" in dirty.stderr


@pytest.mark.parametrize("hiding", ["--assume-unchanged", "--skip-worktree"])
def test_setup_py_records_no_revision_for_a_checkout_studio_would_refuse(checkout, hiding):
    # setup.py writes the revision record an installed Studio trusts first, so it
    # applies the same check: a packaged change hidden from git status refuses.
    (checkout / "setup.py").write_bytes((ROOT / "setup.py").read_bytes())
    (checkout / "mozaiksai/source_revision.py").write_bytes((ROOT / "mozaiksai/source_revision.py").read_bytes())
    _git(checkout, "add", ".")
    _git(checkout, "commit", "--quiet", "-m", "setup")
    # setup.py's own functions, without running setup().
    program = (
        "import runpy, setuptools; from pathlib import Path; setuptools.setup = lambda **kwargs: None; "
        "module = runpy.run_path('setup.py', run_name='mozaiks_setup'); "
        "print(module['_source_commit'](Path('.').resolve()))"
    )
    clean = subprocess.run([sys.executable, "-I", "-c", program], cwd=checkout, capture_output=True, text=True, check=False)
    assert (clean.returncode, clean.stdout.strip().splitlines()[-1]) == (0, _git(checkout, "rev-parse", "HEAD")), clean.stderr
    assert not (checkout / "mozaiksai/__pycache__").exists()
    _git(checkout, "update-index", hiding, "mozaiksai/version.py")
    (checkout / "mozaiksai/version.py").write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    assert _git(checkout, "status", "--porcelain", "--untracked-files=no") == ""
    hidden = subprocess.run([sys.executable, "-I", "-c", program], cwd=checkout, capture_output=True, text=True, check=False)
    assert hidden.returncode != 0
    assert "RUNTIME_REVISION_DIRTY" in hidden.stderr and "mozaiksai/version.py" in hidden.stderr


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


def test_factory_app_path_outside_the_running_checkout_is_unknown(checkout, tmp_path):
    elsewhere = tmp_path / "elsewhere" / "factory_app"
    elsewhere.mkdir(parents=True)
    with pytest.raises(RuntimeRevisionRefused) as refused:
        _resolve(checkout, env=_env(MOZAIKS_FACTORY_APP_PATH=str(elsewhere)))
    assert refused.value.code == "RUNTIME_REVISION_UNKNOWN"
    assert refused.value.reason == "factory_elsewhere"
    assert _resolve(checkout, env=_env(MOZAIKS_FACTORY_APP_PATH=str(checkout / "factory_app"))).evidence == "git_checkout"


def test_product_workflows_root_still_pins(checkout, tmp_path):
    # Hosted App Zero, product workspaces and `mozaiks gen app` bind their own
    # workflows root; the generator code that pins is the imported factory_app.
    product = tmp_path / "product" / "workflows"
    (product / "SubscriptionPlanDesigner").mkdir(parents=True)
    (product / "SubscriptionPlanDesigner/orchestrator.yaml").write_text("name: plans\n", encoding="utf-8")
    pinned = _resolve(checkout, env=_env(MOZAIKS_WORKFLOWS_PATH=str(product)))
    assert pinned == RuntimeRevision(_git(checkout, "rev-parse", "HEAD"), "git_checkout")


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


# --- app test image ----------------------------------------------------------


def test_image_revision_is_read_from_the_label_of_that_exact_image(monkeypatch):
    image = "sha256:" + "c" * 64
    calls: list[list[str]] = []

    def docker(command, **kwargs):
        calls.append(command)
        assert set(kwargs["env"]) <= {"PATH", "PATHEXT", "SystemRoot", "WINDIR"}
        return subprocess.CompletedProcess(command, 0, stdout=f"{image} {COMMIT}\n", stderr="")

    monkeypatch.setattr(source_revision.subprocess, "run", docker)
    assert image_runtime_revision(image) == COMMIT
    assert calls[0][-1] == image and "image" in calls[0] and "inspect" in calls[0]
    assert '"org.mozaiks.source-revision"' in calls[0][calls[0].index("--format") + 1]
    assert image_runtime_revision(None) is None and len(calls) == 1


@pytest.mark.parametrize("stdout,returncode", [
    ("sha256:" + "c" * 64 + " <no value>\n", 0),          # built without the build argument
    ("sha256:" + "c" * 64 + " \n", 0),
    ("sha256:" + "d" * 64 + " " + COMMIT + "\n", 0),      # another image answered
    ("", 1),                                              # no such image
])
def test_image_without_a_matching_revision_label_records_none(monkeypatch, stdout, returncode):
    monkeypatch.setattr(source_revision.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(
        command, returncode, stdout=stdout, stderr=""))
    assert image_runtime_revision("sha256:" + "c" * 64) is None


@pytest.mark.parametrize("recorded", [OTHER, None])
def test_pin_requires_the_app_test_image_to_record_the_same_commit(monkeypatch, recorded):
    monkeypatch.setattr(source_revision, "image_runtime_revision", lambda image_id: recorded)
    with pytest.raises(RuntimeRevisionRefused) as refused:
        require_validator_runtime(COMMIT, "sha256:" + "c" * 64)
    assert refused.value.code == "RUNTIME_REVISION_MISMATCH" and refused.value.retryable is False
    assert refused.value.reason is None
    # The advice names what a manual image build must pass.
    assert "MOZAIKS_SOURCE_REVISION build argument" in refused.value.message
    monkeypatch.setattr(source_revision, "image_runtime_revision", lambda image_id: COMMIT)
    require_validator_runtime(COMMIT, "sha256:" + "c" * 64)


@pytest.mark.parametrize("image_id", [None, ""])
def test_without_an_app_test_image_the_refusal_says_so(monkeypatch, image_id):
    # Docker stopped, -SkipValidatorImage or a failed image build: the app was
    # not checked in any image, so the message must not say it was.
    def no_docker(*args, **kwargs):
        raise AssertionError("no image to inspect")

    monkeypatch.setattr(source_revision.subprocess, "run", no_docker)
    assert image_runtime_revision(image_id) is None
    with pytest.raises(RuntimeRevisionRefused) as refused:
        require_validator_runtime(COMMIT, image_id)
    assert refused.value.code == "RUNTIME_REVISION_MISMATCH" and refused.value.reason == "no_test_image"
    assert refused.value.message.startswith("Studio had no app test image set up")
    assert "checked in an app test image" not in refused.value.message
    stored = RuntimeRevisionRefused.from_record(refused.value.record())
    assert stored.reason == "no_test_image" and stored.message == refused.value.message


def test_app_test_image_records_the_revision_from_its_build_argument():
    dockerfile = (ROOT / "infra/docker/Dockerfile.preview").read_text(encoding="utf-8")
    argument = dockerfile.index("ARG MOZAIKS_SOURCE_REVISION=")
    # After the dependency layers, so a new commit with the same sources reuses them.
    assert dockerfile.index("pip install --no-cache-dir .") < argument < dockerfile.index("USER sandbox")
    assert "grep -Eqx '[0-9a-f]{40}'" in dockerfile
    assert f'LABEL {source_revision.VALIDATOR_IMAGE_REVISION_LABEL}="${{MOZAIKS_SOURCE_REVISION}}"' in dockerfile
    launcher = (ROOT / "scripts/validator-image.ps1").read_text(encoding="utf-8")
    # The launcher labels only an image built from that commit's own files.
    assert "'--build-arg', 'MOZAIKS_SOURCE_REVISION=' + revision, '-'" in launcher
    assert "'archive', '--format=tar', revision" in launcher
    assert f'.Config.Labels "{source_revision.VALIDATOR_IMAGE_REVISION_LABEL}"' in launcher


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
    ("./vendor/mozaiks-0.2.0-py3-none-any.whl[azure]", True),
    (f"mozaiks[azure] @ {runtime_archive_url(COMMIT)}", True),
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


def test_runtime_requirement_extras_are_read_from_every_runtime_line_form():
    url = runtime_archive_url(COMMIT)
    assert runtime_requirement(COMMIT, ["Azure", "gemini", "azure"]) == f"mozaiks[azure,gemini] @ {url}"
    with pytest.raises(ValueError):
        runtime_requirement(COMMIT, ["azure]; os_name=='nt"])
    for line, extras in (
        ("mozaiks[gemini,azure]==0.2.0", ["azure", "gemini"]),
        (f"mozaiks[azure] @ {url}", ["azure"]),
        ("./vendor/mozaiks-0.2.0-py3-none-any.whl[azure]", ["azure"]),
        ("-e git+https://example.invalid/mozaiks.git#egg=mozaiks[dev]", ["dev"]),
        ("mozaiks==0.2.0", []),
        ("httpx[http2]", []),  # not a runtime line
    ):
        assert source_revision.runtime_requirement_extras(line) == extras, line


@pytest.mark.parametrize("line,expected", [
    ("httpx", True), ("httpx>=0.27,<1", True), ("python-dateutil==2.9.0 ; python_version < '3.12'", True),
    ("pydantic[email]~=2.7", True), ("PyYAML==6.0.2 --hash=sha256:" + "a" * 64, True), ("# comment", True), ("", True),
    ("git+https://github.com/someone/mozaiks.git", False),
    ("https://files.pythonhosted.org/packages/mozaiks-0.2.0.tar.gz", False),
    ("https://github.com/someone/mozaiks/archive/main.zip", False),
    ("./vendor/mozaiks-0.2.0.tar.gz", False), ("../mozaiks", False), ("C:\\src\\mozaiks", False),
    ("-e ../mozaiks", False), ("-r base.txt", False), ("-c constraints.txt", False),
    ("--index-url https://example.invalid/simple", False), ("--extra-index-url https://example.invalid", False),
    ("--find-links ./wheels", False), ("helper @ https://example.invalid/helper.zip", False),
    ("helper.whl", False), ("helper-1.0.tar.gz", False),
    ("helpers.tlz", False), ("helpers.tar.lz", False), ("helpers.tar.lzma", False), ("HELPERS.TLZ", False),
])
def test_index_requirement_lines(line, expected):
    assert source_revision.is_index_requirement_line(line) is expected


def test_every_local_archive_pip_installs_is_not_an_index_line():
    filetypes = pytest.importorskip("pip._internal.utils.filetypes")
    for suffix in filetypes.ARCHIVE_EXTENSIONS:
        assert source_revision.is_index_requirement_line(f"helpers{suffix}") is False, suffix
        assert source_revision.is_index_requirement_line(f"helpers{suffix.upper()}") is False, suffix


@pytest.mark.parametrize("line,expected", [
    ("mozaiksai", True), ("MozaiksAI==0.2.0", True), ("mozaiks_cli>=1", True), ("mozaiks.cli", True),
    ("factory-app", True), ("mozaiks-chat-ui", True), ("web_shell", True), ("logs==0.1 # helper", True),
    ("mozaiks", False),  # the runtime line itself
    ("logs-helper", False), ("httpx", False), ("# mozaiksai", False), ("-r mozaiksai.txt", False), ("", False),
])
def test_lines_naming_a_mozaiks_package_are_recognized(line, expected):
    assert source_revision.is_runtime_package_requirement_line(line) is expected


def test_runtime_package_names_are_every_package_a_mozaiks_install_provides():
    tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"))
    includes = next(
        node.value for node in tree.body
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "PACKAGE_INCLUDES" for t in node.targets)
    )
    roots = {ast.literal_eval(item).split(".", 1)[0] for item in includes.elts} | {"mozaiks_chat_ui"}
    normalized = {root.replace("_", "-") for root in roots} - {source_revision.RUNTIME_DISTRIBUTION}
    assert normalized == set(source_revision.RUNTIME_PACKAGE_NAMES)


@pytest.mark.parametrize("refusal", [
    RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", "uncommitted packaged changes: mozaiksai/x.py"),
    RuntimeRevisionRefused("RUNTIME_REVISION_UNKNOWN", "no Git checkout", reason="no_revision_record"),
    RuntimeRevisionRefused("RUNTIME_REVISION_MISMATCH", "the app test image records no Mozaiks commit"),
])
def test_unpinned_comment_records_the_refusal_without_its_detail(refusal):
    comment = source_revision.unpinned_runtime_comment(refusal)
    assert comment.startswith(source_revision.UNPINNED_RUNTIME_PREFIX) and "\n" not in comment
    assert "mozaiksai/x.py" not in comment and not is_runtime_requirement_line(comment)
    recorded = source_revision.recorded_runtime_refusal(f"{comment}\nhttpx\n")
    assert recorded is not None and (recorded.code, recorded.reason) == (refusal.code, refusal.reason)
    assert recorded.message == refusal.message
    assert source_revision.recorded_runtime_refusal("httpx\n# Mozaiks runtime not pinned: nonsense\n") is None


def test_pinned_line_may_carry_extras_but_nothing_else():
    url = runtime_archive_url(COMMIT)
    assert pinned_runtime_extras(f"mozaiks @ {url}", COMMIT) == ""
    assert pinned_runtime_extras(f"mozaiks[azure] @ {url}", COMMIT) == "[azure]"
    assert pinned_runtime_extras(f"  mozaiks[azure,dev]@{url}  ", COMMIT) == "[azure,dev]"
    for other in (f"mozaiks @ {runtime_archive_url(OTHER)}", f"mozaiks-ops @ {url}", f"mozaiks @ {url}#egg=x",
                  f"mozaiks[] @ {url}", "mozaiks==0.2.0"):
        assert pinned_runtime_extras(other, COMMIT) is None


def test_refusal_messages_are_plain_and_path_free():
    assert set(RUNTIME_REFUSAL_MESSAGES) == {
        "RUNTIME_REVISION_UNKNOWN", "RUNTIME_REVISION_DIRTY", "RUNTIME_REVISION_UNPUBLISHED",
        "RUNTIME_REVISION_UNVERIFIED", "RUNTIME_REVISION_MISMATCH",
    }
    messages = [(code, None, message) for code, message in RUNTIME_REFUSAL_MESSAGES.items()]
    messages += [(code, reason, message) for reason, (code, message) in RUNTIME_REFUSAL_REASONS.items()]
    for code, reason, message in messages:
        refusal = RuntimeRevisionRefused(code, r"C:\private\path", reason=reason)
        assert refusal.message == message and len(message) > 40
        assert "\\" not in message and "/" not in message and "RUNTIME_" not in message
        assert RuntimeRevisionRefused.from_record(refusal.record()).message == message
    with pytest.raises(ValueError):
        RuntimeRevisionRefused("RUNTIME_SOMETHING_ELSE")
    with pytest.raises(ValueError):
        RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", reason="github_error")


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
    # Every file MANIFEST.in ships is inside a checked path.
    for line in (ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words[:1] in (["include"], ["recursive-include"]):
            target = words[1]
            assert any(target == path or target.startswith(path + "/") for path in RUNTIME_SOURCE_PATHS), target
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
    prod_text = (ROOT / "infra/compose/docker-compose.prod.yml").read_text(encoding="utf-8")
    runtime = yaml.safe_load(prod_text)["services"]["runtime"]
    # The value never comes from Compose interpolation (an --env-file outlives
    # a git pull); the documented build sends exactly one commit.
    assert "MOZAIKS_SOURCE_REVISION" not in prod_text and "args" not in runtime["build"]
    assert "factory_app/workflows:/app/factory_app/workflows" not in prod_text
    # A host path for local Studio in the --env-file never reaches the container.
    assert runtime["environment"]["MOZAIKS_WORKFLOWS_PATH"] == ""
    assert runtime["environment"]["MOZAIKS_FACTORY_APP_PATH"] == ""
    guide = (ROOT / "docs/guides/self-hosting.md").read_text(encoding="utf-8")
    assert 'git archive "$rev" | docker build' in guide and "git rev-parse HEAD)\" ." not in guide
