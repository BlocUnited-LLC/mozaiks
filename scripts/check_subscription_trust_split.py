"""Refuse a change that edits the subscription rules together with runtime code.

ADR 0029 (docs/adr/0029-deterministic-subscriptions.md, "Trust split") keeps the
rules that judge subscription behaviour apart from the code they judge. A pull
request may change the protected set or runtime code, never both:

- protected set: the policy table, the conformance oracle and scenarios, the
  subscription goldens and this check itself;
- runtime code: everything else under ``mozaiksai/``, ``factory_app/`` and
  ``mozaiks_cli/``.

Docs, tests outside the goldens, CI configuration, ``web_shell/``, ``chat-ui/``
and other scripts belong to neither group.

The check reads committed changes only. It diffs ``--head`` against the merge
base of ``--base`` and ``--head``, with rename detection off, so a rename
reports both its old and its new path. Uncommitted edits are not seen.

In CI the required lint job runs ``--base HEAD^1``. On a pull request the
checkout is GitHub's merge commit, whose first parent is the tip of the base
branch, so the diff is exactly what the pull request adds to ``main``. On a
push ``HEAD^1`` is the commit before the pushed head (the previous ``main``
commit for a squash or merge commit). CI runs the copy of this file from
``HEAD^1``, not the one the change brings, so a pull request that edits this
file is judged by the copy already on ``main``. A new protected path, or a new
command-line flag, therefore takes effect only after the change that adds it
here has merged.

Exit codes: 0 when the change is allowed, 1 when it mixes both groups, and 2
when git cannot answer (an unknown revision, or git failing). The check fails
closed: it never passes a change it could not read.

Standard library only, and no repository imports, so it runs before anything is
installed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterable, Sequence

PROTECTED_PATHS: tuple[str, ...] = (
    "mozaiksai/core/subscriptions/policy_table.yaml",
    "mozaiksai/core/subscriptions/conformance/oracle.py",
    "mozaiksai/core/subscriptions/conformance/scenarios.py",
    "scripts/check_subscription_trust_split.py",
)
PROTECTED_PREFIXES: tuple[str, ...] = ("tests/goldens/subscriptions/",)
RUNTIME_PREFIXES: tuple[str, ...] = ("mozaiksai/", "factory_app/", "mozaiks_cli/")

ADR_POINTER = 'docs/adr/0029-deterministic-subscriptions.md, section "Trust split"'


class GitQueryError(RuntimeError):
    """git could not answer, so the check cannot decide."""


def is_protected(path: str) -> bool:
    return path in PROTECTED_PATHS or path.startswith(PROTECTED_PREFIXES)


def classify(paths: Iterable[str]) -> tuple[list[str], list[str]]:
    """Split changed paths into (protected, runtime); other paths are dropped.

    A protected path is protected even when it also sits under a runtime
    prefix, as the policy table does.
    """
    protected: list[str] = []
    runtime: list[str] = []
    for path in sorted(set(paths)):
        if is_protected(path):
            protected.append(path)
        elif path.startswith(RUNTIME_PREFIXES):
            runtime.append(path)
    return protected, runtime


def _git(repo: str, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitQueryError(f"git {' '.join(args)} could not run: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise GitQueryError(f"git {' '.join(args)} failed ({result.returncode}): {detail}")
    return result.stdout.decode("utf-8", "surrogateescape")


def _resolve_commit(repo: str, revision: str) -> str:
    commit = _git(repo, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}").strip()
    if not commit:
        raise GitQueryError(f"revision {revision!r} does not name a commit")
    return commit


def changed_paths(repo: str, base: str, head: str) -> list[str]:
    """Paths changed between merge-base(base, head) and head, renames split."""
    base_commit = _resolve_commit(repo, base)
    head_commit = _resolve_commit(repo, head)
    merge_base = _git(repo, "merge-base", base_commit, head_commit).strip()
    if not merge_base:
        raise GitQueryError(f"no merge base between {base!r} and {head!r}")
    output = _git(repo, "diff", "--name-only", "-z", "--no-renames", merge_base, head_commit)
    return [entry for entry in output.split("\0") if entry]


def _report_violation(protected: Sequence[str], runtime: Sequence[str]) -> None:
    lines = [
        "Subscription trust split: this change edits the subscription rules and the",
        "code they judge together. Split it into two pull requests.",
        "",
        "protected set (one pull request, with no runtime code):",
        *(f"  {path}" for path in protected),
        "",
        "runtime code (a separate pull request; the ADR gives which lands first):",
        *(f"  {path}" for path in runtime),
        "",
        f"See {ADR_POINTER}.",
    ]
    print("\n".join(lines), file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Refuse a change that edits the subscription protected set and runtime code together.",
    )
    parser.add_argument("--base", required=True, help="Base revision, e.g. HEAD^1 or origin/main.")
    parser.add_argument("--head", default="HEAD", help="Head revision (default: HEAD).")
    parser.add_argument(
        "--repo",
        default=".",
        help="Directory git runs in (default: the current directory).",
    )
    args = parser.parse_args(argv)

    try:
        paths = changed_paths(args.repo, args.base, args.head)
    except GitQueryError as exc:
        print(f"Subscription trust split: cannot read the change: {exc}", file=sys.stderr)
        return 2

    protected, runtime = classify(paths)
    if protected and runtime:
        _report_violation(protected, runtime)
        return 1
    print(
        "Subscription trust split: OK "
        f"(protected {len(protected)}, runtime {len(runtime)}, changed {len(paths)})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
