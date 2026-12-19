"""Keyless controller checks; no Docker, browser, provider or hosted job runs."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from scripts.ci import keyless_reading_list_hosted as hosted


def ledger(root, phase="prepared"):
    state = {"owner": "a" * 32, "source": hosted.SOURCE, "candidate": hosted.CANDIDATE,
             "control": "b" * 40, "phase": phase, "images": {}, "preview": None,
             "run_started": False, "child_settled": True, "child_returncode": None,
             "artifact_continuity": False}
    hosted.save(root, state)
    return state


def test_candidate_and_control_are_different_exact_boundaries(monkeypatch, tmp_path):
    for name in hosted.CANDIDATE_FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("synthetic\n")
    values = {("rev-parse", "HEAD"): hosted.CANDIDATE,
              ("status", "--porcelain", "--untracked-files=normal"): "",
              ("merge-base", "--is-ancestor", hosted.SOURCE, hosted.CANDIDATE): "",
              ("diff", "--name-only", hosted.SOURCE, hosted.CANDIDATE): "\n".join(hosted.CANDIDATE_FILES)}
    monkeypatch.setattr(hosted, "git", lambda repo, *args: values[args])
    assert set(hosted.audit_candidate(tmp_path)["files"]) == hosted.CANDIDATE_FILES
    values[("diff", "--name-only", hosted.SOURCE, hosted.CANDIDATE)] += "\nmozaiksai/hosts/platform.py"
    with pytest.raises(ValueError, match="path_boundary"):
        hosted.audit_candidate(tmp_path)
    control = "c" * 40
    values.update({("rev-parse", "HEAD"): control,
                   ("merge-base", "--is-ancestor", hosted.CANDIDATE, control): "",
                   ("diff", "--name-only", hosted.CANDIDATE, control): "\n".join(hosted.CONTROL_FILES)})
    hosted.verify_control(tmp_path, control)
    values[("diff", "--name-only", hosted.CANDIDATE, control)] += "\nscripts/keyless_reading_list.py"
    with pytest.raises(ValueError, match="control_path_boundary"):
        hosted.verify_control(tmp_path, control)


def test_candidate_symlink_is_not_publishable(monkeypatch, tmp_path):
    values = {("rev-parse", "HEAD"): hosted.CANDIDATE,
              ("status", "--porcelain", "--untracked-files=normal"): "",
              ("merge-base", "--is-ancestor", hosted.SOURCE, hosted.CANDIDATE): "",
              ("diff", "--name-only", hosted.SOURCE, hosted.CANDIDATE): "\n".join(hosted.CANDIDATE_FILES)}
    monkeypatch.setattr(hosted, "git", lambda repo, *args: values[args])
    for name in hosted.CANDIDATE_FILES:
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("fixture")
    target = tmp_path / sorted(hosted.CANDIDATE_FILES)[0]
    target.unlink()
    target.symlink_to(tmp_path / "external")
    with pytest.raises(ValueError, match="file_type"):
        hosted.audit_candidate(tmp_path)


def test_clean_environment_has_no_credentials_proxy_or_app_overrides(monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HTTPS_PROXY", "DOCKER_HOST", "GITHUB_TOKEN",
                 "MONGO_URI", "AUTH_ENABLED", "GIT_CONFIG_COUNT", "PLATFORM_PATH", "OPENAI_BASE_URL"):
        monkeypatch.setenv(name, "must-never-reach-child")
    child = hosted.clean_env()
    assert not any(value == "must-never-reach-child" for value in child.values())
    assert set(child) <= hosted.OS_KEYS | {"PYTHON_DOTENV_DISABLED", "PYTHONDONTWRITEBYTECODE",
                                        "PIP_DISABLE_PIP_VERSION_CHECK", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"}


def test_one_attempt_phase_guard_and_corrupt_image_receipt(tmp_path):
    state = ledger(tmp_path)
    with pytest.raises(ValueError, match="phase_reuse"):
        hosted.require_phase(tmp_path, "initialized")
    state["images"] = {"mongo": {"reference": "private-token-value", "id": "sha256:" + "c" * 64}}
    hosted.save(tmp_path, state)
    with pytest.raises(ValueError, match="image_identity"):
        hosted.load(tmp_path)


def test_images_use_only_observed_digests_and_exact_archive(monkeypatch, tmp_path):
    state = ledger(tmp_path)
    calls = []
    built = []

    def docker(root, *args):
        calls.append(args)
        if args[:2] == ("image", "inspect"):
            raise subprocess.CalledProcessError(1, args, stderr="Error: No such image")
        assert args[0] == "pull" and "@sha256:" in args[-1]
        return "pulled"

    def image(root, reference):
        item = {"Id": "sha256:" + "c" * 64, "RepoDigests": [reference]}
        if reference.startswith("mozaiks-"):
            item["Config"] = {"Labels": {hosted.SOURCE_LABEL: hosted.SOURCE, hosted.OWNER_LABEL: state["owner"]}}
        return item

    def git(repo, *args):
        assert args[0] == "archive" and args[-1] == hosted.SOURCE
        (tmp_path / "source.tar").write_bytes(b"synthetic tar contract")
        return ""

    monkeypatch.setattr(hosted, "docker", docker)
    monkeypatch.setattr(hosted, "inspect_image", image)
    monkeypatch.setattr(hosted, "git", git)
    monkeypatch.setattr(hosted, "command", lambda args, **kw: built.append((args, kw)))
    hosted.images(tmp_path)
    args, kw = built[0]
    assert args[args.index("--build-context") + 1] == "node:24-bookworm-slim=docker-image://" + hosted.IMAGES["node"]
    assert args[args.index("--build-arg") + 1] == "MOZAIKS_SOURCE_REVISION=" + hosted.SOURCE
    assert kw["stdin"].name == str(tmp_path / "source.tar")
    assert [c[-1] for c in calls if c[0] == "pull"] == list(hosted.IMAGES.values())
    assert hosted.load(tmp_path)["preview"]["pending"] is False
    with pytest.raises(ValueError, match="phase_reuse"):
        hosted.images(tmp_path)


def test_failed_digest_pull_has_no_tag_or_registry_fallback(monkeypatch, tmp_path):
    ledger(tmp_path)
    calls = []

    def fail(root, *args):
        calls.append(args)
        raise subprocess.CalledProcessError(1, args, stderr="synthetic refusal")

    monkeypatch.setattr(hosted, "docker", fail)
    with pytest.raises(subprocess.CalledProcessError):
        hosted.images(tmp_path)
    assert len(calls) == 1 and calls[0][-1] == hosted.IMAGES["mongo"]
    assert hosted.load(tmp_path)["phase"] == "images_started"
    assert hosted.load(tmp_path)["preview"] is None


@pytest.fixture
def complete_run(tmp_path):
    from scripts.keyless_reading_list_fixture import materialize

    state = ledger(tmp_path, "images_ready")
    state["preview"] = {"name": "mozaiks-reading-list-preview:" + state["owner"], "id": "sha256:" + "d" * 64, "pending": False}
    state["images"] = {name: {"reference": hosted.IMAGES[name], "id": "sha256:" + char * 64}
                       for name, char in (("mongo", "e"), ("identity", "f"))}
    hosted.save(tmp_path, state)
    output = tmp_path / "run"
    original = materialize()
    manifest = {}
    for name, contents in original.items():
        manifest[name] = hashlib.sha256(contents.encode()).hexdigest()
        for base in (output / "workspace/app", output / "exported"):
            target = base / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
    (output / "files.sha256.json").write_text(json.dumps(manifest))
    receipt = {"status": "passed", "harness_source_sha": hosted.CANDIDATE, "runtime_source_pin": hosted.SOURCE,
               "provider_calls": 0, "live_ag2": False, "factory_build": "not_run", "mode": "curated_provider_free_fixture",
               "owned_cleanup": "complete", "legs": {name: "passed" for name in hosted.LEGS}}
    identity = {"app_id": "reading-list-keyless", "revision": "synthetic-reading-list-v1",
                "source_sha": hosted.CANDIDATE, "bundle_sha256": hosted.BUNDLE}
    receipt["candidate"] = identity
    (output / "receipt.json").write_text(json.dumps(receipt))
    (output / "profile.json").write_text(json.dumps({"candidate": identity}))
    (output / "image-pins.json").write_text(json.dumps({"preview": state["preview"]["id"], "source_label": hosted.SOURCE,
            "mongo": state["images"]["mongo"]["id"], "identity": state["images"]["identity"]["id"]}))
    (output / "browser-result.json").write_text(json.dumps({"success": True, "runtime_identity": "verified_owned_launch"}))
    boot = {"status": "passed", "source_sha": hosted.SOURCE, "artifact_hashes": manifest,
            "canonical_hashes_verified": True, "build_context": "python:3.13-slim=docker-image://" + hosted.IMAGES["python"],
            "cleanup": {"verified": True, "pending_mutations": []}}
    (output / "boot").mkdir()
    (output / "boot/boot-export.json").write_text(json.dumps(boot))
    return tmp_path


def test_same_unmodified_export_and_pinned_boot_receipt_are_required(complete_run):
    assert hosted.canonical_continuity(complete_run)
    path = complete_run / "run/exported/app.json"
    path.write_text(path.read_text() + "\n")
    with pytest.raises(ValueError, match="bytes_changed"):
        hosted.canonical_continuity(complete_run)


@pytest.mark.parametrize("change", ["foreign_file", "missing_leg", "paid_call", "wrong_source", "mutable_base", "pending", "wrong_worker", "wrong_bundle", "unowned_browser"])
def test_acceptance_receipt_cannot_silently_lose_a_gate(complete_run, change):
    output = complete_run / "run"
    if change == "foreign_file":
        (output / "exported/foreign.txt").write_text("synthetic")
    elif change in {"wrong_worker", "wrong_bundle", "unowned_browser"}:
        filename = {"wrong_worker": "image-pins.json", "wrong_bundle": "profile.json", "unowned_browser": "browser-result.json"}[change]
        path = output / filename
        data = json.loads(path.read_text())
        if change == "wrong_worker":
            data["preview"] = "sha256:" + "1" * 64
        elif change == "wrong_bundle":
            data["candidate"]["bundle_sha256"] = "1" * 64
        else:
            data["runtime_identity"] = "unowned"
        path.write_text(json.dumps(data))
    elif change in {"missing_leg", "paid_call", "wrong_source"}:
        path = output / "receipt.json"
        data = json.loads(path.read_text())
        if change == "missing_leg":
            data["legs"].pop("second_account_isolation")
        elif change == "paid_call":
            data["provider_calls"] = 1
        else:
            data["runtime_source_pin"] = "f" * 40
        path.write_text(json.dumps(data))
    else:
        path = output / "boot/boot-export.json"
        data = json.loads(path.read_text())
        if change == "mutable_base":
            data["build_context"] = "python:3.13-slim"
        else:
            data["cleanup"]["pending_mutations"] = ["late_creation"]
        path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        hosted.canonical_continuity(complete_run)


def test_real_cli_parser_export_preserves_the_exact_fixture(monkeypatch, tmp_path):
    from mozaiks_cli.commands import export as export_command
    from mozaiks_cli.main import create_parser
    from mozaiksai import source_revision
    from scripts.keyless_reading_list_fixture import write_workspace

    app = write_workspace(tmp_path / "workspace")
    published = AsyncMock()
    monkeypatch.setattr(source_revision, "verify_runtime_published", published)
    args = create_parser().parse_args(["export", str(app), "--output", str(tmp_path / "export")])
    assert args.vendor_runtime is False and export_command.run(args) == 0
    published.assert_awaited_once_with(hosted.SOURCE)
    def tree(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert tree(app) == tree(tmp_path / "export")


def test_real_cli_export_refuses_unverified_public_runtime(monkeypatch, tmp_path):
    from mozaiks_cli.commands import export as export_command
    from mozaiks_cli.main import create_parser
    from mozaiksai import source_revision
    from scripts.keyless_reading_list_fixture import write_workspace

    app = write_workspace(tmp_path / "workspace")
    refused = source_revision.RuntimeRevisionRefused("RUNTIME_REVISION_UNVERIFIED", "synthetic offline check")
    check = AsyncMock(side_effect=refused)
    monkeypatch.setattr(source_revision, "verify_runtime_published", check)
    args = create_parser().parse_args(["export", str(app), "--output", str(tmp_path / "export")])
    assert export_command.run(args) == 1
    assert not (tmp_path / "export").exists()


def test_single_run_uses_pinned_checkout_and_tracks_settlement(monkeypatch, tmp_path):
    state = ledger(tmp_path, "images_ready")
    state["preview"] = {"name": "mozaiks-reading-list-preview:" + state["owner"], "id": "sha256:" + "d" * 64, "pending": False}
    state["images"] = {key: {"reference": hosted.IMAGES[key], "id": "sha256:" + char * 64}
                       for key, char in (("mongo", "e"), ("identity", "f"))}
    hosted.save(tmp_path, state)
    monkeypatch.setattr(hosted, "audit_candidate", lambda repo: {})
    monkeypatch.setattr(hosted, "canonical_continuity", lambda root: True)
    calls = []
    def run(args, **kw):
        calls.append((args, kw))
        kw["on_settled"](True)
        return ""
    monkeypatch.setattr(hosted, "command", run)
    hosted.exercise(tmp_path)
    args, kw = calls[0]
    assert kw["cwd"] == tmp_path / "candidate"
    assert "--vendor-runtime" not in args
    assert args[args.index("--preview-image") + 1] == state["preview"]["id"]
    assert hosted.load(tmp_path)["child_settled"] is True
    assert hosted.load(tmp_path)["artifact_continuity"] is True
    with pytest.raises(ValueError, match="phase_reuse"):
        hosted.exercise(tmp_path)
    assert len(calls) == 1


def test_command_timeout_settles_only_its_owned_process_group(tmp_path):
    observed = []
    with pytest.raises(subprocess.TimeoutExpired):
        hosted.command([sys.executable, "-c", "import time; time.sleep(10)"], cwd=tmp_path,
                       timeout=0.02, on_settled=observed.append)
    assert observed == [True]


@pytest.mark.parametrize("child_error,expected", [("RuntimeError", "RuntimeError"), ("private-message", "UnclassifiedError")])
def test_public_summary_reports_only_child_class_and_checkpoint(tmp_path, monkeypatch, child_error, expected):
    monkeypatch.setattr(hosted, "load", lambda root: {
        "control": "c" * 40, "run_started": True, "images": {}, "failure_type": "CalledProcessError",
    })
    run = tmp_path / "run"
    run.mkdir()
    legs = dict.fromkeys(hosted.LEGS, "not_run")
    legs["normal_signin"] = "attempted_unverified"
    (run / "receipt.json").write_text(json.dumps({"legs": legs, "failure_type": child_error, "message": "private-message"}))
    result = hosted.public_summary(tmp_path)
    assert result["failure_type"] == "CalledProcessError" and result["child_failure_type"] == expected
    assert result["child_checkpoint"] == "browser_call_entered"
    assert "private-message" not in json.dumps(result)
    (run / "browser-result.json").write_text("private-message")
    assert hosted.public_summary(tmp_path)["child_checkpoint"] == "browser_result_written"
    progress = run / "private/browser-progress"
    progress.mkdir(parents=True)
    for mark in ("chromium_page_ready", "signin_surface_ready", "signed_in", "reload_verified", "private-message"):
        (progress / f"generated-desktop.{mark}").write_text("private-message")
    result = hosted.public_summary(tmp_path)
    assert result["browser_checkpoints"] == {"generated-desktop": "signed_in", "generated-mobile": "not_observed"}
    assert "private-message" not in json.dumps(result)
    for mark in ("app_ready", "crud_verified", "peer_context_ready", "peer_signed_in", "peer_direct_write_denied"):
        (progress / f"generated-desktop.{mark}").write_text("private-message")
    result = hosted.public_summary(tmp_path)
    assert result["browser_checkpoints"]["generated-desktop"] == "peer_signed_in"
    assert "private-message" not in json.dumps(result)


def test_public_summary_never_echoes_private_payload(tmp_path):
    state = ledger(tmp_path)
    state.update(failure_type="private-sensitive-text", private_token="must-never-publish", phase="executed",
                 child_returncode=0, artifact_continuity=True, run_started=True, cleanup={"verified": True, "errors": ["must-never-publish"], "pending_mutations": {"private": "must-never-publish"}, "checked_resources": "must-never-publish"})
    hosted.save(tmp_path, state)
    summary = hosted.public_summary(tmp_path)
    assert "must-never-publish" not in json.dumps(summary)
    assert "private-sensitive-text" not in json.dumps(summary)
    assert summary["failure_type"] == "UnclassifiedError" and summary["status"] == "failed"
    assert summary["cleanup"]["pending_mutations"] == summary["cleanup"]["checked_resources"] == 0


def test_workflow_is_one_bounded_keyless_job_with_pinned_actions():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / ".github/workflows/keyless-reading-list-0a80b92e-owned-theme.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["permissions"] == {}
    assert set(workflow["on"]) == {"push"}
    assert workflow["on"]["push"]["branches"] == [hosted.BRANCH.removeprefix("refs/heads/")]
    assert set(workflow["on"]["push"]["paths"]) == hosted.CANDIDATE_FILES | hosted.CONTROL_FILES
    assert workflow["concurrency"]["cancel-in-progress"] == "false"
    job, = workflow["jobs"].values()
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == "55"
    assert [step["uses"] for step in job["steps"] if "uses" in step] == [
        "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        "actions/setup-node@8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce"]
    assert all("secrets." not in json.dumps(step) and "github.event." not in json.dumps(step) for step in job["steps"])
    assert all(step["with"]["token"] == "" for step in job["steps"] if "uses" in step)
    assert job["steps"][1]["with"]["package-manager-cache"] == "false"
    for step in job["steps"]:
        if "run" in step:
            subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
    assert job["steps"][-1]["if"] == job["steps"][-2]["if"] == "always()"


def test_prepare_fetches_candidate_ancestry_and_uses_only_keyless_install_commands(monkeypatch, tmp_path):
    ledger(tmp_path, "initialized")
    calls = []
    def git(repo, *args):
        calls.append(("git", repo.name, args))
        if args == ("rev-parse", "HEAD"):
            return hosted.CANDIDATE if repo.name == "candidate" else hosted.SOURCE
        return ""
    monkeypatch.setattr(hosted, "git", git)
    monkeypatch.setattr(hosted, "audit_candidate", lambda repo: {"candidate": hosted.CANDIDATE})
    monkeypatch.setattr(hosted, "command", lambda args, **kw: calls.append(("command", args, kw)))
    hosted.prepare(tmp_path)
    fetch, = [args for kind, name, args in calls if kind == "git" and name == "candidate" and args[0] == "fetch"]
    assert "--depth=8" in fetch and fetch[-1] == hosted.CANDIDATE
    commands = [call[1] for call in calls if call[0] == "command"]
    assert len([args for args in commands if args[0] == "npm"]) == 2
    assert commands[-1] == ["node", "node_modules/@playwright/test/cli.js", "install", "--with-deps", "chromium"]
    assert hosted.load(tmp_path)["phase"] == "prepared"


def test_main_ref_check_uses_anonymous_fixed_endpoint_and_fails_closed(monkeypatch):
    seen = []
    def response(args, **options):
        seen.append((args, options["timeout"]))
        return hosted.SOURCE + "\trefs/heads/main"
    monkeypatch.setattr(hosted, "command", response)
    hosted.verify_current_main()
    assert seen == [(["git", "--no-replace-objects", "-c", "credential.helper=", "ls-remote",
                      "--exit-code", "--refs", hosted.REPOSITORY, "refs/heads/main"], 30)]
    for result in ("", "a" * 40 + "\trefs/heads/main", hosted.SOURCE + "\trefs/heads/other",
                   hosted.SOURCE + "\trefs/heads/main\nextra"):
        monkeypatch.setattr(hosted, "command", lambda *a, result=result, **k: result)
        with pytest.raises(ValueError, match="main_pin_changed"):
            hosted.verify_current_main()


def test_init_admits_only_one_exact_hosted_context(monkeypatch, tmp_path):
    root = tmp_path / "owned"
    root.mkdir()
    for key, value in {"RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": "BlocUnited-LLC/mozaiks",
                       "GITHUB_REF": hosted.BRANCH, "GITHUB_EVENT_NAME": "push", "RUNNER_TEMP": str(tmp_path),
                       "GITHUB_SHA": "b" * 40}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(hosted.sys, "version_info", (3, 13, 0))
    controls = []
    monkeypatch.setattr(hosted, "verify_control", lambda repo, sha: controls.append((repo, sha)))
    monkeypatch.setattr(hosted, "verify_current_main", lambda: None)
    calls = []
    monkeypatch.setattr(hosted, "command", lambda args, **kw: calls.append(args))
    hosted.initialize(root)
    assert controls == [(root / "control", "b" * 40)]
    assert calls[-1] == ["docker", "buildx", "version"]
    assert hosted.load(root)["phase"] == "initialized"
    with pytest.raises(ValueError, match="one_attempt"):
        hosted.initialize(root)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request_target")
    with pytest.raises(ValueError, match="unsupported_hosted"):
        hosted.initialize(root)



def test_final_summary_rechecks_artifact_and_requires_six_absence_checks(monkeypatch, complete_run):
    state = hosted.load(complete_run)
    state.update(phase="executed", child_returncode=0, artifact_continuity=True, run_started=True,
                 publication_manifest={"candidate": hosted.CANDIDATE},
                 cleanup={"verified": True, "errors": [], "pending_mutations": 0, "checked_resources": 6})
    hosted.save(complete_run, state)
    monkeypatch.setattr(hosted, "audit_candidate", lambda repo: {"candidate": hosted.CANDIDATE})
    assert hosted.public_summary(complete_run)["status"] == "passed"
    state["cleanup"]["checked_resources"] = 5
    hosted.save(complete_run, state)
    assert hosted.public_summary(complete_run)["status"] == "failed"
    state["cleanup"]["checked_resources"] = 6
    hosted.save(complete_run, state)
    (complete_run / "run/exported/app.json").write_text("changed after acceptance")
    result = hosted.public_summary(complete_run)
    assert result["status"] == "failed" and result["artifact_continuity"] is False


def test_public_network_diagnostics_report_only_categories_and_capped_counts(tmp_path):
    ledger(tmp_path)
    progress = tmp_path / "run/private/browser-progress"
    progress.mkdir(parents=True)
    counts = {"external_font_stylesheet": 1, "external_font_binary": 0, "other_external": 1000}
    (progress / "generated-desktop.network-counts.json").write_text(json.dumps(counts))
    summary = hosted.public_summary(tmp_path)
    assert summary["status"] == "failed"  # Diagnostic progress cannot promote acceptance.
    assert summary["browser_network_count_limit"] == 1000
    assert summary["browser_network"]["generated-desktop"] == {"status": "observed", "counts": counts}
    assert summary["browser_network"]["generated-mobile"]["status"] == "not_observed"


@pytest.mark.parametrize("bad", [
    {"external_font_stylesheet": True, "external_font_binary": 0, "other_external": 0},
    {"external_font_stylesheet": -1, "external_font_binary": 0, "other_external": 0},
    {"external_font_stylesheet": 1001, "external_font_binary": 0, "other_external": 0},
    {"external_font_stylesheet": "must-never-publish", "external_font_binary": 0, "other_external": 0},
    {"external_font_stylesheet": 1, "external_font_binary": 0, "other_external": 0,
     "unknown": "must-never-publish"},
    ["must-never-publish"],
    None,
])
def test_public_network_diagnostics_reject_unknown_payload_and_invalid_counts(tmp_path, bad):
    ledger(tmp_path)
    progress = tmp_path / "run/private/browser-progress"
    progress.mkdir(parents=True)
    (progress / "generated-desktop.network-counts.json").write_text(json.dumps(bad))
    summary = hosted.public_summary(tmp_path)
    entry = summary["browser_network"]["generated-desktop"]
    assert entry == {"status": "invalid", "counts": dict.fromkeys(hosted.NETWORK_CATEGORIES, 0)}
    assert "must-never-publish" not in json.dumps(summary)
    assert summary["status"] == "failed"


def test_oversized_network_diagnostics_are_not_read_as_public_payload(tmp_path):
    ledger(tmp_path)
    progress = tmp_path / "run/private/browser-progress"
    progress.mkdir(parents=True)
    (progress / "generated-desktop.network-counts.json").write_text("must-never-publish" * 100)
    summary = hosted.public_summary(tmp_path)
    assert summary["browser_network"]["generated-desktop"]["status"] == "invalid"
    assert "must-never-publish" not in json.dumps(summary)
