"""The subscription trust split (ADR 0029) refuses rules and code in one change.

``scripts/check_subscription_trust_split.py`` runs in the required lint job as
``--base HEAD^1``, from the base commit's copy of the file. These tests pin its
classification and run it, through a subprocess, against real merge commits
built the way GitHub builds the pull_request checkout, including a depth-2
shallow clone like the CI checkout and a change that weakens the check itself.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_RELATIVE = "scripts/check_subscription_trust_split.py"
SCRIPT = REPO_ROOT / SCRIPT_RELATIVE
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_STEP_NAME = "Subscription trust split"
# The exact step body: the base commit's copy of the check judges the change,
# and the head copy runs only while the base has none.
CI_RUN = (
    "check=scripts/check_subscription_trust_split.py\n"
    'runner="$RUNNER_TEMP/check_subscription_trust_split.py"\n'
    'if git cat-file -e "HEAD^1:$check" 2>/dev/null; then\n'
    '  git show "HEAD^1:$check" > "$runner"\n'
    "else\n"
    '  cp "$check" "$runner"\n'
    "fi\n"
    'python -I "$runner" --base HEAD^1\n'
)

TABLE = "mozaiksai/core/subscriptions/policy_table.yaml"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("tests.check_subscription_trust_split", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


trust_split = _load_script()


def test_check_imports_only_the_standard_library() -> None:
    # CI runs main's copy of this check with `python -I` before any dependency is
    # installed. A third-party import would pass on a pull request (judged by the
    # old copy) and then turn every later pull request red, including the one
    # that removes it, so the script must stay standard-library only.
    import ast

    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
    outside = sorted(name for name in imported if name not in sys.stdlib_module_names)
    assert not outside, f"non-standard-library imports in {SCRIPT_RELATIVE}: {outside}"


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


def _workflow() -> dict[str, Any]:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    return workflow


def _lint_job() -> dict[str, Any]:
    job = _workflow()["jobs"]["lint"]
    assert isinstance(job, dict)
    return job


# The only steps allowed before the check. Neither runs repository code, so
# nothing a pull request brings can rewrite the checkout (a git replace ref, a
# moved HEAD) or the environment ($GITHUB_ENV, $GITHUB_PATH) before the check
# reads it. Each may set only the inputs listed; checkout's `ref`, for one,
# would change what the check diffs.
_STEPS_BEFORE_THE_CHECK = (
    ("actions/checkout@", {"persist-credentials", "fetch-depth"}),
    ("actions/setup-python@", {"python-version", "cache"}),
)


def test_ci_lint_job_runs_the_base_copy_of_the_check() -> None:
    workflow = _workflow()
    job = _lint_job()
    steps = job["steps"]
    assert isinstance(steps, list)
    matching = [index for index, step in enumerate(steps) if step.get("name") == CI_STEP_NAME]
    assert len(matching) == 1, "the required lint job must run the subscription trust split (ADR 0029)"
    position = matching[0]
    step = steps[position]
    assert step.get("run") == CI_RUN
    # Anything that lets the step fail without failing the required job, or
    # changes what the step runs or reads, defeats the check.
    for key in ("if", "continue-on-error", "shell", "working-directory", "env"):
        assert key not in step, f"the trust-split step must not set {key!r}"
    # `needs` can skip the required job, and a skipped required job reports
    # success; env, defaults and container change which git and python run.
    for key in ("if", "continue-on-error", "needs", "env", "defaults", "container"):
        assert key not in job, f"the lint job must not set {key!r}"
    for key in ("env", "defaults"):
        assert key not in workflow, f"the CI workflow must not set top-level {key!r}"
    before = steps[:position]
    assert len(before) == len(_STEPS_BEFORE_THE_CHECK), (
        "only checkout and Python setup may run before the trust-split step"
    )
    for earlier, (action, inputs) in zip(before, _STEPS_BEFORE_THE_CHECK, strict=True):
        assert str(earlier.get("uses", "")).startswith(action), earlier
        assert set(earlier) <= {"name", "uses", "with"}, earlier
        assert set(earlier.get("with", {})) <= inputs, earlier
    depth = int(before[0].get("with", {}).get("fetch-depth", 1))
    assert depth == 0 or depth >= 2, "HEAD^1 must be fetched for the diff"


@pytest.mark.parametrize(
    "mutation",
    [
        "step_env",
        "job_needs",
        "job_env",
        "workflow_env",
        "earlier_run_step",
        "checkout_ref",
        "step_after_install",
    ],
)
def test_ci_guard_refuses_known_bypasses(
    mutation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each mutation is an edit to ci.yml that would let a pull request defeat
    # the check without editing it; the guard above must fail on every one.
    workflow = _workflow()
    job = workflow["jobs"]["lint"]
    steps = job["steps"]
    position = next(i for i, step in enumerate(steps) if step.get("name") == CI_STEP_NAME)
    if mutation == "step_env":
        steps[position]["env"] = {"GIT_DIR": "/tmp/other"}
    elif mutation == "job_needs":
        job["needs"] = ["frontend"]
    elif mutation == "job_env":
        job["env"] = {"PATH": "/tmp/fake-git:/usr/bin"}
    elif mutation == "workflow_env":
        workflow["env"] = {"GIT_DIR": "/tmp/other"}
    elif mutation == "earlier_run_step":
        steps.insert(position, {"name": "Prepare", "run": "git replace HEAD HEAD^1"})
    elif mutation == "checkout_ref":
        steps[0]["with"]["ref"] = "main"
    elif mutation == "step_after_install":
        step = steps.pop(position)
        install = next(i for i, s in enumerate(steps) if s.get("name") == "Install dev dependencies")
        steps.insert(install + 1, step)
    monkeypatch.setattr(sys.modules[__name__], "_workflow", lambda: workflow)
    with pytest.raises(AssertionError):
        test_ci_lint_job_runs_the_base_copy_of_the_check()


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


def _pull_request_merge(
    tmp_path: Path,
    changes: dict[str, str | None],
    base_files: dict[str, str] | None = None,
) -> Path:
    """Build main, a feature branch with ``changes``, and a --no-ff merge commit.

    The merge commit on ``main`` has the base tip as its first parent, exactly
    like GitHub's ``refs/pull/<n>/merge`` checkout. ``None`` deletes a path.
    ``base_files`` are extra files committed on ``main`` before the branch.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _write(repo, TABLE, "schema_version: mozaiks.subscription_policy_table.v1\n")
    _write(repo, "mozaiksai/core/runtime/app/entitlements.py", "VALUE = 1\n")
    _write(repo, "docs/index.md", "# Docs\n")
    for relative, text in (base_files or {}).items():
        _write(repo, relative, text)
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
    assert "protected set (one pull request, with no runtime code)" in result.stderr
    assert "runtime code (a separate pull request" in result.stderr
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


# --- a change that weakens the check itself ---------------------------------

_EDITED_TABLE = "schema_version: mozaiks.subscription_policy_table.v1\nlimits: {}\n"
_RUNTIME_FILE = "mozaiksai/core/runtime/app/entitlements.py"


def _weakened_script() -> str:
    """The real check with an empty protected set, as a bypass would edit it."""
    weakened, count = re.subn(
        r"PROTECTED_PATHS: tuple\[str, \.\.\.\] = \(\n.*?\n\)\n",
        "PROTECTED_PATHS: tuple[str, ...] = ()\n",
        SCRIPT.read_text(encoding="utf-8"),
        flags=re.DOTALL,
    )
    assert count == 1
    return weakened


def _self_edit_merge(tmp_path: Path) -> Path:
    # main carries the real check; the change weakens it and edits the table
    # and runtime code together.
    return _pull_request_merge(
        tmp_path,
        {SCRIPT_RELATIVE: _weakened_script(), TABLE: _EDITED_TABLE, _RUNTIME_FILE: "VALUE = 2\n"},
        base_files={SCRIPT_RELATIVE: SCRIPT.read_text(encoding="utf-8")},
    )


def _run_file(script: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), "--base", "HEAD^1"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def test_base_copy_refuses_a_change_that_weakens_the_check(tmp_path: Path) -> None:
    repo = _self_edit_merge(tmp_path)
    # The change's own copy judges itself and passes: the hole the base copy closes.
    head = _run_file(repo / SCRIPT_RELATIVE, repo)
    assert head.returncode == 0, head.stdout + head.stderr
    base_copy = tmp_path / "base_copy.py"
    base_copy.write_text(_git(repo, "show", f"HEAD^1:{SCRIPT_RELATIVE}"), encoding="utf-8")
    base = _run_file(base_copy, repo)
    assert base.returncode == 1, base.stdout + base.stderr
    for path in (SCRIPT_RELATIVE, TABLE, _RUNTIME_FILE):
        assert path in base.stderr, path


def _run_ci_step(repo: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Run the CI step body with bash -e, as GitHub runs a `run` step."""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "python").symlink_to(sys.executable)
    env = {
        **os.environ,
        "RUNNER_TEMP": str(runner_temp),
        "PATH": os.pathsep.join([str(shims), os.environ.get("PATH", "")]),
    }
    return subprocess.run(
        ["bash", "-e", "-c", CI_RUN],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


_CI_SHELL_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="the lint job runs this step with bash on ubuntu"
)


@_CI_SHELL_ONLY
def test_ci_step_refuses_a_change_that_weakens_the_check(tmp_path: Path) -> None:
    repo = _self_edit_merge(tmp_path)
    result = _run_ci_step(repo, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert SCRIPT_RELATIVE in result.stderr
    assert _RUNTIME_FILE in result.stderr


@_CI_SHELL_ONLY
def test_ci_step_uses_the_head_copy_while_the_base_has_none(tmp_path: Path) -> None:
    # The pull request that adds the check: main has no copy yet.
    repo = _pull_request_merge(
        tmp_path,
        {
            SCRIPT_RELATIVE: SCRIPT.read_text(encoding="utf-8"),
            TABLE: _EDITED_TABLE,
            _RUNTIME_FILE: "VALUE = 2\n",
        },
    )
    result = _run_ci_step(repo, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert TABLE in result.stderr


@_CI_SHELL_ONLY
def test_ci_step_passes_a_runtime_only_change(tmp_path: Path) -> None:
    repo = _pull_request_merge(
        tmp_path,
        {_RUNTIME_FILE: "VALUE = 2\n", "docs/index.md": "# Docs, edited\n"},
        base_files={SCRIPT_RELATIVE: SCRIPT.read_text(encoding="utf-8")},
    )
    result = _run_ci_step(repo, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "protected 0, runtime 1, changed 2" in result.stdout


def test_outside_a_git_repository_fails_closed(tmp_path: Path) -> None:
    empty = tmp_path / "not-a-repo"
    empty.mkdir()
    # Stop git from finding a repository in a parent of the temp directory.
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)}
    result = _run_script(empty, "--base", "HEAD^1", "--repo", str(empty), env=env)
    assert result.returncode == 2, result.stdout + result.stderr
