"""Remove agent worktrees and local branches whose work has already landed.

Reports by default; pass --apply to delete. Anything with uncommitted changes,
or whose work is not provably on main, is always kept. So is a worktree whose
branch has no commits of its own, unless it was a merged pull request's head:
it cannot be told apart from a task started minutes ago. The repository's main
working tree is never a candidate, whichever checkout runs this script.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PROTECTED_BRANCHES = {"main", "master"}


def git(*args: str, cwd: Path | str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, cwd=str(cwd or REPO_ROOT)
    )


@dataclass
class Worktree:
    path: str
    branch: str | None = None
    head: str | None = None
    verdict: str = ""
    reason: str = ""


@dataclass
class Plan:
    removable: list[Worktree] = field(default_factory=list)
    kept: list[Worktree] = field(default_factory=list)
    branches: list[str] = field(default_factory=list)


def list_worktrees() -> list[Worktree]:
    out = git("worktree", "list", "--porcelain").stdout
    trees: list[Worktree] = []
    current: Worktree | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            if current:
                trees.append(current)
            current = Worktree(path=line[len("worktree ") :])
        elif line.startswith("HEAD ") and current:
            current.head = line[len("HEAD ") :].strip()
        elif line.startswith("branch ") and current:
            current.branch = line[len("branch ") :].replace("refs/heads/", "")
    if current:
        trees.append(current)
    return trees


def merged_pr_branches() -> set[str] | None:
    """Head branches of merged PRs, or None when gh is unavailable.

    Required because a squash merge leaves the branch a non-ancestor of main,
    so git alone reports finished work as unmerged.
    """
    probe = subprocess.run(
        ["gh", "auth", "status"], capture_output=True, text=True
    )
    if probe.returncode != 0:
        return None
    result = subprocess.run(
        [
            "gh", "pr", "list", "--state", "merged", "--limit", "500",
            "--json", "headRefName", "-q", ".[].headRefName",
        ],
        capture_output=True, text=True, cwd=str(REPO_ROOT),
    )
    if result.returncode != 0:
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def is_clean(path: str) -> bool:
    result = git("status", "--porcelain", cwd=path)
    return result.returncode == 0 and not result.stdout.strip()


def landed(branch: str, merged: set[str] | None, in_main: set[str]) -> bool:
    if branch in in_main:
        return True
    return merged is not None and branch in merged


def branches_in_main() -> set[str]:
    out = git("branch", "--merged", "origin/main", "--format=%(refname:short)").stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def mainline_commits() -> set[str]:
    """Commits on origin/main's first-parent line.

    A branch whose tip is one of these has no commits of its own: it was cut
    from main and nothing was added yet, exactly like a task started minutes
    ago in another session.
    """
    return set(git("rev-list", "--first-parent", "origin/main").stdout.split())


def norm(path: str) -> str:
    """Comparable form of a path: absolute, and case-folded on Windows."""
    return os.path.normcase(os.path.abspath(path))


def build_plan(keep_paths: set[str]) -> Plan:
    merged = merged_pr_branches()
    if merged is None:
        print(
            "warning: gh unavailable — squash-merged branches will be kept as "
            "unmerged. Install/authenticate gh for a complete prune.",
            file=sys.stderr,
        )
    in_main = branches_in_main()
    mainline = mainline_commits()
    current = git("branch", "--show-current").stdout.strip()

    trees = list_worktrees()
    # Neither the checkout running this script nor the repository's main
    # working tree (git lists it first) is ever a candidate. Run from a linked
    # worktree, the main checkout would otherwise be planned like any other.
    never = {norm(str(REPO_ROOT))}
    if trees:
        never.add(norm(trees[0].path))

    plan = Plan()
    excluded: list[Worktree] = []
    for tree in trees:
        abspath = norm(tree.path)
        if abspath in never:
            excluded.append(tree)
            continue
        if abspath in keep_paths:
            tree.verdict, tree.reason = "keep", "excluded by --keep"
        elif not os.path.isdir(tree.path):
            tree.verdict, tree.reason = "remove", "directory already gone"
        elif not tree.branch:
            tree.verdict, tree.reason = "keep", "detached HEAD"
        elif not is_clean(tree.path):
            tree.verdict, tree.reason = "keep", "uncommitted changes"
        elif not landed(tree.branch, merged, in_main):
            tree.verdict, tree.reason = "keep", "work not on main"
        elif tree.head in mainline and tree.branch not in (merged or set()):
            tree.verdict, tree.reason = "keep", "no commits of its own; may be a task just started"
        else:
            tree.verdict, tree.reason = "remove", "clean, already on main"
        (plan.removable if tree.verdict == "remove" else plan.kept).append(tree)

    # A branch checked out in any worktree that stays, planned or not, is held:
    # git refuses to delete it, and the plan must not offer to.
    held = {t.branch for t in [*plan.kept, *excluded] if t.branch}
    for line in git("branch", "--format=%(refname:short)").stdout.splitlines():
        branch = line.strip()
        if not branch or branch in PROTECTED_BRANCHES or branch == current:
            continue
        if branch in held or not landed(branch, merged, in_main):
            continue
        plan.branches.append(branch)
    return plan


def _is_link(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    # Windows junctions are reparse points that is_symlink() does not report on
    # Python 3.11, so check the attribute directly.
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def is_link_path(path: str) -> bool:
    """True when ``path`` itself is a symlink or junction, checked without following it."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def remove_links(root: str) -> int:
    """Delete every symlink and junction under ``root`` without following it.

    A recursive delete, including ``git worktree remove``, can follow a Windows
    junction and empty the directory it points at; an agent worktree once took
    the main checkout's node_modules with it. Removing only the link entries
    first leaves every link target intact.
    """
    if is_link_path(root):
        raise OSError(f"{root} is itself a link; refusing to walk its target")
    removed = 0
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if _is_link(entry):
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        os.rmdir(entry.path)
                    removed += 1
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
    return removed


def apply_plan(plan: Plan) -> tuple[int, int, list[str]]:
    removed = 0
    failures: list[str] = []
    for tree in plan.removable:
        # A worktree path that is itself a link would lead every check below,
        # and the removal, into whatever directory it points at.
        if is_link_path(tree.path):
            failures.append(f"{tree.path}: is a link, skipped")
            continue
        # Re-check immediately before deleting; state can change after planning.
        if os.path.isdir(tree.path) and not is_clean(tree.path):
            failures.append(f"{tree.path}: became dirty, skipped")
            continue
        if os.path.isdir(tree.path):
            try:
                remove_links(tree.path)
            except OSError as exc:
                failures.append(f"{tree.path}: could not remove links ({exc}), skipped")
                continue
        result = git("worktree", "remove", "--force", tree.path)
        if result.returncode == 0:
            removed += 1
        else:
            failures.append(f"{tree.path}: {result.stderr.strip().splitlines()[0]}")
    git("worktree", "prune")

    deleted = 0
    for branch in plan.branches:
        if git("branch", "-D", branch).returncode == 0:
            deleted += 1
        else:
            failures.append(f"branch {branch}: still checked out")
    return removed, deleted, failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete; default reports only")
    parser.add_argument("--keep", action="append", default=[], metavar="PATH",
                        help="worktree path to preserve (repeatable)")
    parser.add_argument("--json", action="store_true", help="emit the plan as JSON")
    args = parser.parse_args()

    if git("rev-parse", "--git-dir").returncode != 0:
        print("error: not a git repository", file=sys.stderr)
        return 2
    git("fetch", "--prune", "origin")

    keep_paths = {norm(p) for p in args.keep}
    plan = build_plan(keep_paths)

    if args.json:
        print(json.dumps({
            "remove": [{"path": t.path, "branch": t.branch} for t in plan.removable],
            "keep": [{"path": t.path, "branch": t.branch, "reason": t.reason} for t in plan.kept],
            "branches": plan.branches,
        }, indent=2))
        return 0

    print(f"worktrees to remove: {len(plan.removable)}")
    for tree in plan.removable:
        print(f"  - {tree.path}  [{tree.branch or 'detached'}]")
    print(f"worktrees kept: {len(plan.kept)}")
    for tree in plan.kept:
        print(f"  = {tree.path}  [{tree.branch or 'detached'}] — {tree.reason}")
    print(f"local branches to delete: {len(plan.branches)}")

    if not args.apply:
        print("\ndry run — nothing deleted. Re-run with --apply.")
        return 0

    removed, deleted, failures = apply_plan(plan)
    print(f"\nremoved {removed} worktree(s), deleted {deleted} branch(es)")
    for failure in failures:
        print(f"  ! {failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
