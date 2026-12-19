"""Contract checks for the keyless driver's fail-closed source/profile boundary."""
import argparse
from unittest.mock import Mock

import pytest

from scripts import keyless_reading_list as runner


def test_dirty_or_unowned_product_source_is_not_frozen(monkeypatch):
    monkeypatch.setattr(runner, "git", lambda *args: " M mozaiksai/hosts/platform.py")
    with pytest.raises(ValueError, match="clean"):
        runner.source_identity()
    values = {("status", "--porcelain", "--untracked-files=normal"): "",
              ("diff", "--name-only", runner.SOURCE_SHA, "HEAD"): "mozaiksai/hosts/platform.py"}
    monkeypatch.setattr(runner, "git", lambda *args: values[args])
    monkeypatch.setattr(runner.subprocess, "run", Mock())
    with pytest.raises(ValueError, match="outside"):
        runner.source_identity()


def test_harness_commit_is_distinct_from_runtime_pin(monkeypatch):
    candidate = "a" * 40
    values = {("status", "--porcelain", "--untracked-files=normal"): "",
              ("diff", "--name-only", runner.SOURCE_SHA, "HEAD"): "scripts/keyless_reading_list.py",
              ("rev-parse", "HEAD"): candidate}
    monkeypatch.setattr(runner, "git", lambda *args: values[args])
    ancestor = Mock()
    monkeypatch.setattr(runner.subprocess, "run", ancestor)
    assert runner.source_identity() == candidate != runner.SOURCE_SHA
    ancestor.assert_called_once_with(["git", "merge-base", "--is-ancestor", runner.SOURCE_SHA, "HEAD"],
                                     cwd=runner.ROOT, check=True)


def test_preflight_reports_missing_services_without_starting_them(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner.shutil, "which", lambda _: None)
    launch = Mock(side_effect=AssertionError("preflight must not launch"))
    monkeypatch.setattr(runner.subprocess, "run", launch)
    missing = runner.prerequisites(argparse.Namespace(preview_image=None, mongo_image=None, identity_image=None))
    assert "Docker unavailable" in missing
    assert len([row for row in missing if "immutable image ID" in row]) == 3
    launch.assert_not_called()


def test_profile_never_excludes_a_custom_application_route():
    files = {"ui/route_manifest.json": '{"pages":[{"path":"/extra","component":"Custom"}]}'}
    with pytest.raises(ValueError, match="Unexpected"):
        runner.profile_for(files, {})


def test_profile_covers_books_in_both_existing_viewports():
    files = {"ui/route_manifest.json": '{"pages":[{"path":"/login","component":"LoginPage"}]}'}
    profile = runner.profile_for(files, {"app_id": "fixture"})
    books, = [route for route in profile["routes"] if route["path"] == "/books"]
    assert books.get("excluded_reason") is None
    assert {case["project"] for case in profile["cases"]} == {"generated-desktop", "generated-mobile"}
    assert all(case["route"] == "/books" for case in profile["cases"])


def test_run_setup_failure_cannot_leave_prepared_receipt(monkeypatch, tmp_path):
    import json

    from mozaiksai import source_revision
    from scripts import generated_ui_acceptance as acceptance

    monkeypatch.setattr(runner, "source_identity", lambda: runner.SOURCE_SHA)
    monkeypatch.setattr(runner, "prerequisites", lambda args: [])
    monkeypatch.setattr(acceptance, "validate_real_host_profile", lambda *args, **kwargs: None)
    monkeypatch.setattr(source_revision, "image_runtime_revision", Mock(side_effect=ValueError("wrong source label")))
    output = tmp_path / "new-output"
    result = runner.execute(argparse.Namespace(mode="run", output=output,
        preview_image="sha256:" + "a"*64, mongo_image="sha256:" + "b"*64,
        identity_image="sha256:" + "c"*64))
    assert result["status"] == "failed"
    persisted = json.loads((output / "receipt.json").read_text())
    assert persisted["status"] == "failed" and persisted["failure_type"] == "ValueError"
    assert set(persisted["legs"].values()) == {"not_run"}
    assert persisted["owned_cleanup"] == "no_resources_started"
