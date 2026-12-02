from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "prune_agent_worktrees", ROOT / "scripts" / "prune_agent_worktrees.py"
)
prune = importlib.util.module_from_spec(_spec)
# Register before exec: dataclass field resolution reads sys.modules.
sys.modules["prune_agent_worktrees"] = prune
_spec.loader.exec_module(prune)


def test_squash_merged_branch_counts_as_landed():
    # A squash merge leaves the branch a non-ancestor of main, so git-only
    # ancestry reports finished work as unmerged.
    assert prune.landed("cc/done", merged={"cc/done"}, in_main=set()) is True


def test_ancestor_of_main_counts_as_landed():
    assert prune.landed("cc/done", merged=set(), in_main={"cc/done"}) is True


def test_unlanded_branch_is_not_landed():
    assert prune.landed("cc/wip", merged={"cc/other"}, in_main={"main"}) is False


def test_missing_gh_never_reports_landed_from_pr_state():
    # merged=None means gh was unavailable; the prune must stay conservative
    # rather than treat unknown PR state as merged.
    assert prune.landed("cc/done", merged=None, in_main=set()) is False
    assert prune.landed("cc/done", merged=None, in_main={"cc/done"}) is True


@pytest.mark.parametrize("branch", sorted(prune.PROTECTED_BRANCHES))
def test_protected_branches_are_never_planned_for_deletion(branch, monkeypatch):
    monkeypatch.setattr(prune, "merged_pr_branches", lambda: {branch})
    monkeypatch.setattr(prune, "branches_in_main", lambda: {branch})
    monkeypatch.setattr(prune, "list_worktrees", list)
    monkeypatch.setattr(
        prune, "git",
        lambda *a, **k: type("R", (), {"stdout": branch, "stderr": "", "returncode": 0})(),
    )
    assert branch not in prune.build_plan(set()).branches


def test_branch_held_by_a_kept_worktree_is_not_deleted(monkeypatch, tmp_path):
    held = tmp_path / "wip"
    held.mkdir()
    monkeypatch.setattr(prune, "merged_pr_branches", lambda: {"cc/held"})
    monkeypatch.setattr(prune, "branches_in_main", set)
    monkeypatch.setattr(
        prune, "list_worktrees",
        lambda: [prune.Worktree(path=str(held), branch="cc/held")],
    )
    monkeypatch.setattr(prune, "is_clean", lambda path: False)
    monkeypatch.setattr(
        prune, "git",
        lambda *a, **k: type("R", (), {"stdout": "cc/held\n", "stderr": "", "returncode": 0})(),
    )
    plan = prune.build_plan(set())
    assert [t.reason for t in plan.kept] == ["uncommitted changes"]
    assert plan.branches == []


def _link(link, target):
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_remove_links_unhooks_links_without_touching_their_targets(tmp_path):
    shared = tmp_path / "shared_node_modules"
    shared.mkdir()
    (shared / "package.json").write_text("{}", encoding="utf-8")
    tree = tmp_path / "worktree"
    (tree / "web_shell").mkdir(parents=True)
    (tree / "web_shell" / "app.js").write_text("app", encoding="utf-8")
    _link(tree / "web_shell" / "node_modules", shared)

    assert prune.remove_links(str(tree)) == 1

    assert not (tree / "web_shell" / "node_modules").exists()
    assert (tree / "web_shell" / "app.js").exists()
    assert (shared / "package.json").read_text(encoding="utf-8") == "{}"


def test_apply_plan_removes_links_before_removing_the_worktree(monkeypatch, tmp_path):
    tree = tmp_path / "landed"
    tree.mkdir()
    calls = []
    monkeypatch.setattr(prune, "is_clean", lambda path: True)
    monkeypatch.setattr(prune, "remove_links", lambda path: calls.append(("links", path)) or 0)

    def fake_git(*args, **kwargs):
        calls.append(("git", *args))
        return type("R", (), {"stdout": "", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(prune, "git", fake_git)
    plan = prune.Plan(removable=[prune.Worktree(path=str(tree), branch="cc/landed")])

    removed, _deleted, failures = prune.apply_plan(plan)

    assert removed == 1 and failures == []
    assert calls[0] == ("links", str(tree))
    assert calls[1] == ("git", "worktree", "remove", "--force", str(tree))


def test_remove_links_refuses_a_root_that_is_itself_a_link(tmp_path):
    shared = tmp_path / "shared_node_modules"
    shared.mkdir()
    (shared / "package.json").write_text("{}", encoding="utf-8")
    other = tmp_path / "other_checkout"
    other.mkdir()
    _link(other / "node_modules", shared)
    root_link = tmp_path / "planned_worktree"
    _link(root_link, other)

    with pytest.raises(OSError, match="is itself a link"):
        prune.remove_links(str(root_link))

    assert (other / "node_modules" / "package.json").exists()
    assert (shared / "package.json").read_text(encoding="utf-8") == "{}"


def test_apply_plan_skips_a_worktree_path_that_is_a_link(monkeypatch, tmp_path):
    other = tmp_path / "other_checkout"
    other.mkdir()
    root_link = tmp_path / "planned_worktree"
    _link(root_link, other)
    calls = []
    monkeypatch.setattr(prune, "is_clean", lambda path: calls.append(("clean", path)) or True)

    def fake_git(*args, **kwargs):
        calls.append(("git", *args))
        return type("R", (), {"stdout": "", "stderr": "", "returncode": 0})()

    monkeypatch.setattr(prune, "git", fake_git)
    plan = prune.Plan(removable=[prune.Worktree(path=str(root_link), branch="cc/linked")])

    removed, _deleted, failures = prune.apply_plan(plan)

    assert removed == 0
    assert failures == [f"{root_link}: is a link, skipped"]
    assert ("git", "worktree", "remove", "--force", str(root_link)) not in calls
    assert not any(call[0] == "clean" for call in calls)
    assert other.is_dir()
