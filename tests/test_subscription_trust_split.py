"""The subscription trust split (ADR 0029) refuses rules and code in one change.

``scripts/check_subscription_trust_split.py`` runs in the required lint job as
``--base HEAD^1``. These tests pin its classification and run it, through a
subprocess, against real merge commits built the way GitHub builds the
pull_request checkout, including a depth-2 shallow clone like the CI checkout.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_subscription_trust_split.py"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_COMMAND = "python scripts/check_subscription_trust_split.py --base HEAD^1"

TABLE = "mozaiksai/core/subscriptions/policy_table.yaml"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tests.check_subscription_trust_split", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


trust_split = _load_script()


@pytest.mark.parametrize(
    ("paths", "protected", "runtime"),
    [
        (
            [TABLE, "mozaiksai/core/runtime/app/entitlements.py"],
            [TABLE],
            ["mozaiksai/core/runtime/app/entitlements.py"],
        ),
        ([TABLE, "docs/adr/0029-deterministic-subscriptions.md"], [TABLE], []),
        (
            ["mozaiksai/core/billing/fulfillment.py", "docs/guides/billing.md"],
            [],
            ["mozaiksai/core/billing/fulfillment.py"],
        ),
        (
            [
                "tests/goldens/subscriptions/compiler-v1/tool_lending.json",
                "factory_app/workflows/SubscriptionContractDesigner/agents.yaml",
            ],
            ["tests/goldens/subscriptions/compiler-v1/tool_lending.json"],
            ["factory_app/workflows/SubscriptionContractDesigner/agents.yaml"],
        ),
        (
            [
                "scripts/check_subscription_trust_split.py",
                "factory_app/build_context/mozaikspay/context.yaml",
            ],
            ["scripts/check_subscription_trust_split.py"],
            ["factory_app/build_context/mozaikspay/context.yaml"],
        ),
        (
            ["scripts/check_subscription_trust_split.py", "mozaiks_cli/main.py"],
            ["scripts/check_subscription_trust_split.py"],
            ["mozaiks_cli/main.py"],
        ),
        (
            [
                TABLE,
                "web_shell/tests/traversalScenarios.test.js",
                ".github/workflows/ci.yml",
                "tests/test_subscription_policy_table.py",
            ],
            [TABLE],
            [],
        ),
        (
            [
                "mozaiksai/core/subscriptions/conformance/oracle.py",
                "mozaiksai/core/subscriptions/conformance/scenarios.py",
            ],
            [
                "mozaiksai/core/subscriptions/conformance/oracle.py",
                "mozaiksai/core/subscriptions/conformance/scenarios.py",
            ],
            [],
        ),
    ],
)
def test_classify(paths: list[str], protected: list[str], runtime: list[str]) -> None:
    assert trust_split.classify(paths) == (protected, runtime)


def test_renaming_the_table_is_caught() -> None:
    # --no-renames reports a rename as a deletion of the old path plus an
    # addition of the new one, so moving the table out of the protected set
    # while editing runtime code still mixes both groups.
    protected, runtime = trust_split.classify([TABLE, "mozaiksai/core/subscriptions/rules.yaml"])
    assert protected == [TABLE]
    assert runtime == ["mozaiksai/core/subscriptions/rules.yaml"]


def test_protected_set_names_the_policy_table() -> None:
    assert TABLE in trust_split.PROTECTED_PATHS
    assert (REPO_ROOT / TABLE).is_file()
    assert "scripts/check_subscription_trust_split.py" in trust_split.PROTECTED_PATHS
    assert trust_split.PROTECTED_PREFIXES == ("tests/goldens/subscriptions/",)
    assert trust_split.RUNTIME_PREFIXES == ("mozaiksai/", "factory_app/", "mozaiks_cli/")


def test_ci_lint_job_runs_the_check_on_the_merge_commit_parent() -> None:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    assert any(step.get("run") == CI_COMMAND for step in steps), (
        "the required lint job must run the subscription trust split (ADR 0029)"
    )
    checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
    depth = int(checkout.get("with", {}).get("fetch-depth", 1))
    assert depth == 0 or depth >= 2, "HEAD^1 must be fetched for the diff"


# --- the script as CI runs it, against real merge commits -------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return result.stdout


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    # Keep the temp repo hermetic against a contributor's global gitignore.
    empty_excludes = repo / ".git" / "empty-global-ignore"
    empty_excludes.write_text("", encoding="utf-8")
    _git(repo, "config", "core.excludesFile", str(empty_excludes))


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _pull_request_merge(tmp_path: Path, changes: dict[str, str | None]) -> Path:
    """Build main, a feature branch with ``changes``, and a --no-ff merge commit.

    The merge commit on ``main`` has the base tip as its first parent, exactly
    like GitHub's ``refs/pull/<n>/merge`` checkout. ``None`` deletes a path.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _write(repo, TABLE, "schema_version: mozaiks.subscription_policy_table.v1\n")
    _write(repo, "mozaiksai/core/runtime/app/entitlements.py", "VALUE = 1\n")
    _write(repo, "docs/index.md", "# Docs\n")
    _commit_all(repo, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    for relative, text in changes.items():
        if text is None:
            (repo / relative).unlink()
        else:
            _write(repo, relative, text)
    _commit_all(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    # Advance main so HEAD^1 is not the branch point, as on a busy main.
    _write(repo, "docs/other.md", "# Other\n")
    _commit_all(repo, "main moves on")
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge feature", "feature")
    return repo


def _run_script(
    cwd: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_table_and_runtime_in_one_change_fail(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {
            TABLE: "schema_version: mozaiks.subscription_policy_table.v1\nlimits: {}\n",
            "mozaiksai/core/runtime/app/entitlements.py": "VALUE = 2\n",
        },
    )
    result = _run_script(repo, "--base", "HEAD^1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert TABLE in result.stderr
    assert "mozaiksai/core/runtime/app/entitlements.py" in result.stderr
    assert "protected set (land first" in result.stderr
    assert "runtime code (land after" in result.stderr
    assert "Trust split" in result.stderr


def test_table_with_docs_passes(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {
            TABLE: "schema_version: mozaiks.subscription_policy_table.v1\nlimits: {}\n",
            "docs/index.md": "# Docs, edited\n",
        },
    )
    result = _run_script(repo, "--base", "HEAD^1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "protected 1, runtime 0, changed 2" in result.stdout


def test_runtime_with_docs_passes(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {
            "mozaiksai/core/runtime/app/entitlements.py": "VALUE = 2\n",
            "docs/index.md": "# Docs, edited\n",
        },
    )
    result = _run_script(repo, "--base", "HEAD^1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "protected 0, runtime 1, changed 2" in result.stdout


def test_moving_the_table_is_caught(tmp_path: Path) -> None:
    # Same content at a new path: git would call it a rename, the check sees both.
    repo = _pull_request_merge(
        tmp_path,
        {
            TABLE: None,
            "mozaiksai/core/subscriptions/rules.yaml": (
                "schema_version: mozaiks.subscription_policy_table.v1\n"
            ),
        },
    )
    result = _run_script(repo, "--base", "HEAD^1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert TABLE in result.stderr
    assert "mozaiksai/core/subscriptions/rules.yaml" in result.stderr


def test_shallow_ci_checkout_reads_the_same_diff(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {
            TABLE: "schema_version: mozaiks.subscription_policy_table.v1\nlimits: {}\n",
            "mozaiksai/core/runtime/app/entitlements.py": "VALUE = 2\n",
        },
    )
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "2", repo.resolve().as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    result = _run_script(clone, "--base", "HEAD^1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert TABLE in result.stderr
    assert "mozaiksai/core/runtime/app/entitlements.py" in result.stderr


def test_unresolvable_base_fails_closed(tmp_path: Path) -> None:
    repo = _pull_request_merge(tmp_path, {"docs/index.md": "# Docs, edited\n"})
    result = _run_script(repo, "--base", "no-such-ref")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "cannot read the change" in result.stderr


def test_repo_option_runs_git_in_that_directory(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {
            TABLE: "schema_version: mozaiks.subscription_policy_table.v1\nlimits: {}\n",
            "mozaiksai/core/runtime/app/entitlements.py": "VALUE = 2\n",
        },
    )
    result = _run_script(tmp_path, "--base", "HEAD^1", "--repo", str(repo))
    assert result.returncode == 1, result.stdout + result.stderr


def test_outside_a_git_repository_fails_closed(tmp_path: Path) -> None:
    empty = tmp_path / "not-a-repo"
    empty.mkdir()
    # Stop git from finding a repository in a parent of the temp directory.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    result = _run_script(empty, "--base", "HEAD^1", "--repo", str(empty), env=env)
    assert result.returncode == 2, result.stdout + result.stderr
