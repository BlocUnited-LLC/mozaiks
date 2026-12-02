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

# `git worktree list` always names the main working tree first, and the plan
# never touches it. Listings in these tests start with this stand-in.
_MAIN = prune.Worktree(path=str(ROOT / "_main_checkout_stand_in"), branch="main", head="m0")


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
        lambda: [_MAIN, prune.Worktree(path=str(held), branch="cc/held")],
    )
    monkeypatch.setattr(prune, "is_clean", lambda path: False)
    monkeypatch.setattr(
        prune, "git",
        lambda *a, **k: type("R", (), {"stdout": "cc/held\n", "stderr": "", "returncode": 0})(),
    )
    plan = prune.build_plan(set())
    assert [t.reason for t in plan.kept] == ["uncommitted changes"]
    assert plan.branches == []


def _plan_for(monkeypatch, trees, *, merged, in_main, mainline, listing_has_main=False):
    listing = trees if listing_has_main else [_MAIN, *trees]
    monkeypatch.setattr(prune, "merged_pr_branches", lambda: merged)
    monkeypatch.setattr(prune, "branches_in_main", lambda: in_main)
    monkeypatch.setattr(prune, "mainline_commits", lambda: mainline)
    monkeypatch.setattr(prune, "list_worktrees", lambda: listing)
    monkeypatch.setattr(prune, "is_clean", lambda path: True)
    monkeypatch.setattr(
        prune, "git",
        lambda *a, **k: type("R", (), {"stdout": "", "stderr": "", "returncode": 0})(),
    )
    return prune.build_plan(set())


def test_fresh_worktree_with_no_commits_of_its_own_is_kept(monkeypatch, tmp_path):
    # Cut from main minutes ago in another session: clean, and an ancestor of
    # main, but nothing on it is finished work.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    tree = prune.Worktree(path=str(fresh), branch="cc/just-started", head="m2")
    plan = _plan_for(
        monkeypatch, [tree], merged=set(), in_main={"cc/just-started"}, mainline={"m1", "m2"},
    )
    assert plan.removable == []
    assert [t.reason for t in plan.kept] == ["no commits of its own; may be a task just started"]


def test_merged_pr_head_is_removed_even_when_its_tip_is_on_main(monkeypatch, tmp_path):
    done = tmp_path / "done"
    done.mkdir()
    tree = prune.Worktree(path=str(done), branch="cc/done", head="m2")
    plan = _plan_for(
        monkeypatch, [tree], merged={"cc/done"}, in_main={"cc/done"}, mainline={"m2"},
    )
    assert [t.path for t in plan.removable] == [str(done)]


def test_squash_merged_branch_with_its_own_commits_is_removed(monkeypatch, tmp_path):
    done = tmp_path / "done"
    done.mkdir()
    tree = prune.Worktree(path=str(done), branch="cc/done", head="b7")
    plan = _plan_for(monkeypatch, [tree], merged={"cc/done"}, in_main=set(), mainline={"m1"})
    assert [t.reason for t in plan.removable] == ["clean, already on main"]


def test_main_working_tree_is_never_planned_from_a_linked_worktree(monkeypatch, tmp_path):
    # git lists the main working tree first. Run from a linked worktree, the
    # script must still leave it alone even when it is clean and on a merged branch.
    main_tree = tmp_path / "repo"
    main_tree.mkdir()
    linked = tmp_path / "repo" / ".local" / "worktrees" / "runner"
    linked.mkdir(parents=True)
    monkeypatch.setattr(prune, "REPO_ROOT", linked)
    trees = [
        prune.Worktree(path=str(main_tree), branch="cc/merged", head="b1"),
        prune.Worktree(path=str(linked), branch="cc/runner", head="b2"),
    ]
    plan = _plan_for(
        monkeypatch, trees, merged={"cc/merged", "cc/runner"}, in_main=set(), mainline=set(),
        listing_has_main=True,
    )
    assert plan.removable == [] and plan.kept == []


def test_branch_of_the_excluded_main_checkout_is_not_planned_for_deletion(monkeypatch, tmp_path):
    # Skipping the main working tree must not release its branch: git refuses
    # to delete a checked-out branch, so --apply would report a failure.
    main_tree = tmp_path / "repo"
    main_tree.mkdir()
    linked = tmp_path / "repo" / ".local" / "worktrees" / "runner"
    linked.mkdir(parents=True)
    monkeypatch.setattr(prune, "REPO_ROOT", linked)
    monkeypatch.setattr(prune, "merged_pr_branches", lambda: {"cc/main-held", "cc/stale"})
    monkeypatch.setattr(prune, "branches_in_main", set)
    monkeypatch.setattr(prune, "mainline_commits", set)
    monkeypatch.setattr(prune, "is_clean", lambda path: True)
    monkeypatch.setattr(
        prune, "list_worktrees",
        lambda: [
            prune.Worktree(path=str(main_tree), branch="cc/main-held", head="b1"),
            prune.Worktree(path=str(linked), branch="cc/runner", head="b2"),
        ],
    )

    def fake_git(*args, **kwargs):
        if args[:2] == ("branch", "--show-current"):
            stdout = "cc/runner\n"
        elif args[:1] == ("branch",):
            stdout = "cc/main-held\ncc/runner\ncc/stale\n"
        else:
            stdout = ""
        return type("R", (), {"stdout": stdout, "stderr": "", "returncode": 0})()

    monkeypatch.setattr(prune, "git", fake_git)

    plan = prune.build_plan(set())

    assert plan.branches == ["cc/stale"]


def test_list_worktrees_reads_each_head(monkeypatch):
    porcelain = (
        "worktree C:/repo\nHEAD aaa\nbranch refs/heads/main\n\n"
        "worktree C:/repo/.local/worktrees/x\nHEAD bbb\nbranch refs/heads/cc/x\n\n"
    )
    monkeypatch.setattr(
        prune, "git",
        lambda *a, **k: type("R", (), {"stdout": porcelain, "stderr": "", "returncode": 0})(),
    )
    trees = prune.list_worktrees()
    assert [(t.path, t.branch, t.head) for t in trees] == [
        ("C:/repo", "main", "aaa"),
        ("C:/repo/.local/worktrees/x", "cc/x", "bbb"),
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths are case-insensitive")
def test_keep_paths_match_regardless_of_case_and_separator(tmp_path):
    path = str(tmp_path / "Some" / "Tree")
    assert prune.norm(path.upper()) == prune.norm(path.replace("\\", "/"))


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
