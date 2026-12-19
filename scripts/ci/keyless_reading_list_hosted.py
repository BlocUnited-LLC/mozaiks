"""One keyless hosted Reading List attempt; never a provider or release runner.

The control checkout and immutable candidate checkout are distinct. Private
runtime records stay on the ephemeral worker; only an allowlisted summary is
printed. This command is intentionally not a general workflow dispatcher.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

SOURCE = "0a80b92e47e61f016e6d44197956f17944bed5f9"
BUNDLE = "1806c6386fefdb3ee7a44cc33e1df38c27561ade36652af903228508660efcf4"
CANDIDATE = "f0890c275d69398233769ab29e215c3cc91f9d92"
REPOSITORY = "https://github.com/BlocUnited-LLC/mozaiks.git"
BRANCH = "refs/heads/ci/keyless-reading-list-0a80b92e-owned-theme"
OWNER_LABEL = "io.mozaiks.reading-list-hosted"
SOURCE_LABEL = "org.mozaiks.source-revision"
IMAGES = {
    "mongo": "public.ecr.aws/docker/library/mongo@sha256:2e7d41a1f44c2298ee549ab9be485f1e09fc80864b39d55b2a738d7bd8651208",
    "identity": "quay.io/keycloak/keycloak@sha256:09a381c715ab0b111835b70f2905955274843a219c6f27efb348e4d9f4086858",
    "node": "public.ecr.aws/docker/library/node@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8",
    "python": "public.ecr.aws/docker/library/python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7",
}
CANDIDATE_FILES = frozenset({
    "scripts/keyless_reading_list.py", "scripts/keyless_reading_list_fixture.py",
    "scripts/keyless_reading_list_boot.py", "tests/test_keyless_reading_list_fixture.py",
    "tests/test_keyless_reading_list_boot.py", "tests/test_keyless_reading_list_runner.py",
    "web_shell/playwright/generated-ui/reading-list.real-host.acceptance.spec.js",
    "web_shell/playwright/fixtures/readingListNetworkGuard.js",
    "web_shell/tests/readingListNetworkGuard.test.js",
})
CONTROL_FILES = frozenset({
    "scripts/ci/keyless_reading_list_hosted.py", "scripts/ci/keyless_reading_list_cleanup.py",
    "tests/test_keyless_reading_list_hosted.py", "tests/test_keyless_reading_list_cleanup.py",
    ".github/workflows/keyless-reading-list-0a80b92e-owned-theme.yml",
})
LEGS = frozenset({"normal_signin", "add_edit_ui", "reload_persistence",
                  "second_account_isolation", "cli_export_same_bytes", "exported_artifact_boot"})
_SHA = re.compile(r"[0-9a-f]{40}")
_ID = re.compile(r"sha256:[0-9a-f]{64}")
OS_KEYS = {"PATH", "HOME", "LANG", "TMPDIR", "TEMP", "TMP"}


def clean_env(values: dict[str, str] | None = None) -> dict[str, str]:
    return {**{k: v for k, v in os.environ.items() if k in OS_KEYS},
            "PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", **(values or {})}


def save(root: Path, state: dict) -> None:
    temporary = root / "ledger.new"
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.chmod(0o600)
    temporary.replace(root / "ledger.json")


def read_json(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("regular_json_required")
    for parent in path.parents:
        if parent.is_symlink():
            raise ValueError("symlink_parent")
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError("json_object_required")
    return result


def load(root: Path) -> dict:
    state = read_json(root / "ledger.json")
    if (not re.fullmatch(r"[0-9a-f]{32}", state.get("owner", ""))
            or state.get("source") != SOURCE or state.get("candidate") != CANDIDATE):
        raise ValueError("ledger_identity_mismatch")
    if (not _SHA.fullmatch(state.get("control", ""))
            or state.get("phase") not in {"initialized", "preparing", "prepared", "images_started", "images_ready", "running", "executed"}
            or any(type(state.get(key)) is not bool for key in ("run_started", "child_settled", "artifact_continuity"))
            or state.get("child_returncode") not in (None, 0, 1)
            or not isinstance(state.get("images"), dict) or set(state["images"]) - IMAGES.keys()):
        raise ValueError("ledger_shape")
    for name, image in state["images"].items():
        if (not isinstance(image, dict) or set(image) != {"reference", "id"}
                or image["reference"] != IMAGES[name] or not _ID.fullmatch(image.get("id", ""))):
            raise ValueError("ledger_image_identity")
    preview = state.get("preview")
    if preview is not None and (not isinstance(preview, dict) or set(preview) != {"name", "id", "pending"}
            or preview["name"] != "mozaiks-reading-list-preview:" + state["owner"]
            or type(preview["pending"]) is not bool
            or preview["id"] is not None and not _ID.fullmatch(preview["id"])):
        raise ValueError("ledger_preview_identity")
    return state


def settle(process: subprocess.Popen) -> bool:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            process.wait(timeout=5)
            return True
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            process.poll()
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
    return False


def command(args: list[str], *, cwd: Path, timeout: int, log: Path | None = None,
            on_settled=None, stdin=None) -> str:
    process = None
    try:
        process = subprocess.Popen(args, cwd=cwd, env=clean_env(), start_new_session=True,
                                   stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = process.communicate(timeout=timeout)
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(stdout + stderr, encoding="utf-8")
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args, output=stdout, stderr=stderr)
        return stdout.strip()
    finally:
        settled = process is None or settle(process)
        if on_settled is not None:
            on_settled(settled)
        if not settled:
            raise RuntimeError("owned_process_group_unsettled")


def git(repo: Path, *args: str) -> str:
    return command(["git", "--no-replace-objects", "-c", "credential.helper=", "-C", str(repo), *args],
                   cwd=repo, timeout=90)


def audit_candidate(repo: Path) -> dict:
    if (git(repo, "rev-parse", "HEAD") != CANDIDATE
            or git(repo, "status", "--porcelain", "--untracked-files=normal")):
        raise ValueError("candidate_not_exact_clean_commit")
    git(repo, "merge-base", "--is-ancestor", SOURCE, CANDIDATE)
    changed = set(git(repo, "diff", "--name-only", SOURCE, CANDIDATE).splitlines())
    if changed != CANDIDATE_FILES:
        raise ValueError("candidate_path_boundary")
    manifest = {}
    for name in sorted(changed):
        path = repo / name
        if path.is_symlink() or not path.is_file() or any(p.is_symlink() for p in path.parents):
            raise ValueError("candidate_file_type")
        manifest[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"source": SOURCE, "candidate": CANDIDATE, "files": manifest}


def verify_control(repo: Path, expected: str) -> None:
    if (not _SHA.fullmatch(expected) or git(repo, "rev-parse", "HEAD") != expected
            or git(repo, "status", "--porcelain", "--untracked-files=normal")):
        raise ValueError("control_not_exact_clean_commit")
    git(repo, "merge-base", "--is-ancestor", CANDIDATE, expected)
    changed = set(git(repo, "diff", "--name-only", CANDIDATE, expected).splitlines())
    if changed != CONTROL_FILES:
        raise ValueError("control_path_boundary")


def verify_current_main() -> None:
    result = command(
        ["git", "--no-replace-objects", "-c", "credential.helper=", "ls-remote",
         "--exit-code", "--refs", REPOSITORY, "refs/heads/main"],
        cwd=Path(__file__).resolve().parent, timeout=30,
    )
    if result != SOURCE + "\trefs/heads/main":
        raise ValueError("main_pin_changed")


def initialize(root: Path) -> None:
    if (sys.platform != "linux" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("GITHUB_REPOSITORY") != "BlocUnited-LLC/mozaiks"
            or os.environ.get("GITHUB_REF") != BRANCH or os.environ.get("GITHUB_EVENT_NAME") != "push"
            or any(os.environ.get(key) for key in ("DOCKER_HOST", "DOCKER_CONTEXT"))):
        raise ValueError("unsupported_hosted_context")
    temporary = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    if root.is_symlink() or not root.resolve(strict=True).is_relative_to(temporary) or root == temporary:
        raise ValueError("owned_root_required")
    if (root / "ledger.json").exists():
        raise ValueError("one_attempt_only")
    verify_control(root / "control", os.environ["GITHUB_SHA"])
    verify_current_main()
    if sys.version_info[:2] != (3, 13):
        raise ValueError("python_version_mismatch")
    command(["node", "-e", "if(process.versions.node.split('.')[0] !== '24') process.exit(1)"], cwd=root, timeout=10)
    command(["docker", "buildx", "version"], cwd=root, timeout=15)
    (root / "docker-config").mkdir()
    (root / "private").mkdir()
    save(root, {"owner": uuid4().hex, "source": SOURCE, "candidate": CANDIDATE,
                "control": os.environ["GITHUB_SHA"], "phase": "initialized", "images": {},
                "preview": None, "run_started": False, "child_settled": True,
                "child_returncode": None, "artifact_continuity": False})


def require_phase(root: Path, phase: str) -> dict:
    state = load(root)
    if state["phase"] != phase:
        raise ValueError("phase_reuse_or_wrong_order")
    return state


def prepare(root: Path) -> None:
    state = require_phase(root, "initialized")
    state["phase"] = "preparing"
    save(root, state)
    for name, revision, depth in (("candidate", CANDIDATE, "8"), ("source", SOURCE, "1")):
        path = root / name
        path.mkdir()
        git(path, "init", "--quiet")
        git(path, "remote", "add", "origin", REPOSITORY)
        git(path, "fetch", "--quiet", "--no-tags", "--depth=" + depth, "origin", revision)
        git(path, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        if git(path, "rev-parse", "HEAD") != revision:
            raise ValueError("fetched_revision_mismatch")
    state["publication_manifest"] = audit_candidate(root / "candidate")
    command([sys.executable, "-m", "venv", str(root / "venv")], cwd=root, timeout=60)
    command([str(root / "venv/bin/python"), "-m", "pip", "install", "-e", str(root / "candidate") + "[dev]"],
            cwd=root, timeout=360, log=root / "private/python-install.log")
    for directory in ("chat-ui", "web_shell"):
        command(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=root / "candidate" / directory,
                timeout=120, log=root / ("private/" + directory + "-install.log"))
    command(["node", "--test", "tests/readingListNetworkGuard.test.js"],
            cwd=root / "candidate/web_shell", timeout=20, log=root / "private/network-guard-contract.log")
    command(["node", "node_modules/@playwright/test/cli.js", "install", "--with-deps", "chromium"],
            cwd=root / "candidate/web_shell", timeout=180, log=root / "private/chromium-install.log")
    audit_candidate(root / "candidate")
    state["phase"] = "prepared"
    save(root, state)


def docker(root: Path, *args: str) -> str:
    return command(["docker", "--config", str(root / "docker-config"), "--host", "unix:///var/run/docker.sock", *args],
                   cwd=root, timeout=900 if args[:1] == ("build",) else 120,
                   log=root / "private/docker-last.log")


def inspect_image(root: Path, reference: str) -> dict:
    rows = json.loads(docker(root, "image", "inspect", reference))
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or not _ID.fullmatch(rows[0].get("Id", ""))
            or rows[0].get("Os") != "linux" or rows[0].get("Architecture") != "amd64"):
        raise ValueError("image_platform_or_identity")
    return rows[0]


def images(root: Path) -> None:
    state = require_phase(root, "prepared")
    state["phase"] = "images_started"
    save(root, state)
    for name, reference in IMAGES.items():
        docker(root, "pull", "--platform", "linux/amd64", reference)
        item = inspect_image(root, reference)
        if reference not in item.get("RepoDigests", []):
            raise ValueError("image_digest_mismatch")
        state["images"][name] = {"reference": reference, "id": item["Id"]}
        save(root, state)
    name = "mozaiks-reading-list-preview:" + state["owner"]
    try:
        docker(root, "image", "inspect", name)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1 or not re.search(r"no such (?:image|object)", exc.stderr or "", re.I):
            raise
    else:
        raise ValueError("preview_name_collision")
    state["preview"] = {"name": name, "id": None, "pending": True}
    save(root, state)
    archive = root / "source.tar"
    git(root / "source", "archive", "--format=tar", "--output=" + str(archive), SOURCE)
    with archive.open("r") as stream:
        command(["docker", "--config", str(root / "docker-config"), "--host", "unix:///var/run/docker.sock",
                 "build", "--build-context", "node:24-bookworm-slim=docker-image://" + IMAGES["node"],
                 "--file", "infra/docker/Dockerfile.preview", "--build-arg", "MOZAIKS_SOURCE_REVISION=" + SOURCE,
                 "--label", OWNER_LABEL + "=" + state["owner"], "--tag", name, "-"],
                cwd=root, timeout=900, log=root / "private/preview-build.log", stdin=stream)
    item = inspect_image(root, name)
    labels = item.get("Config", {}).get("Labels") or {}
    if labels.get(SOURCE_LABEL) != SOURCE or labels.get(OWNER_LABEL) != state["owner"]:
        raise ValueError("preview_label_mismatch")
    state["preview"].update(id=item["Id"], pending=False)
    state["phase"] = "images_ready"
    save(root, state)


def canonical_continuity(root: Path) -> bool:
    output = root / "run"
    receipt = read_json(output / "receipt.json")
    if (receipt.get("status") != "passed" or receipt.get("harness_source_sha") != CANDIDATE
            or receipt.get("runtime_source_pin") != SOURCE or receipt.get("provider_calls") != 0
            or receipt.get("live_ag2") is not False or receipt.get("factory_build") != "not_run"
            or receipt.get("mode") != "curated_provider_free_fixture"
            or receipt.get("owned_cleanup") != "complete"
            or receipt.get("legs") != {name: "passed" for name in LEGS}):
        raise ValueError("acceptance_receipt_not_complete")
    identity = {"app_id": "reading-list-keyless", "revision": "synthetic-reading-list-v1",
                "source_sha": CANDIDATE, "bundle_sha256": BUNDLE}
    if (receipt.get("candidate") != identity
            or read_json(output / "profile.json").get("candidate") != identity):
        raise ValueError("accepted_bundle_identity")
    state = load(root)
    pins = read_json(output / "image-pins.json")
    if pins != {"preview": state["preview"]["id"], "source_label": SOURCE,
                "mongo": state["images"]["mongo"]["id"], "identity": state["images"]["identity"]["id"]}:
        raise ValueError("worker_image_identity")
    browser = read_json(output / "browser-result.json")
    if browser.get("success") is not True or browser.get("runtime_identity") != "verified_owned_launch":
        raise ValueError("browser_launch_identity")
    manifest = read_json(output / "files.sha256.json")
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if len(manifest) != 24 or digest != BUNDLE:
        raise ValueError("canonical_inventory_mismatch")
    for name, digest in manifest.items():
        if (not isinstance(name, str) or name.startswith("/") or ".." in Path(name).parts
                or "\\" in name or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("canonical_path_or_digest")
        for base in (output / "workspace/app", output / "exported"):
            path = base / name
            if (path.is_symlink() or not path.is_file() or any(p.is_symlink() for p in path.parents)
                    or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
                raise ValueError("canonical_bytes_changed")
    exported = output / "exported"
    if {p.relative_to(exported).as_posix() for p in exported.rglob("*") if p.is_file()} != set(manifest):
        raise ValueError("export_inventory_changed")
    boot = read_json(output / "boot/boot-export.json")
    if (boot.get("status") != "passed" or boot.get("source_sha") != SOURCE
            or boot.get("artifact_hashes") != manifest or boot.get("canonical_hashes_verified") is not True
            or boot.get("build_context") != "python:3.13-slim=docker-image://" + IMAGES["python"]
            or boot.get("cleanup", {}).get("verified") is not True
            or boot.get("cleanup", {}).get("pending_mutations") != []):
        raise ValueError("boot_receipt_not_complete")
    return True


def exercise(root: Path) -> None:
    state = require_phase(root, "images_ready")
    audit_candidate(root / "candidate")
    state.update(phase="running", run_started=True, child_settled=False)
    save(root, state)

    def settled(value):
        current = load(root)
        current["child_settled"] = value
        save(root, current)

    args = [str(root / "venv/bin/python"), "-m", "scripts.keyless_reading_list", "run",
            "--output", str(root / "run"), "--preview-image", state["preview"]["id"],
            "--mongo-image", state["images"]["mongo"]["id"], "--identity-image", state["images"]["identity"]["id"]]
    try:
        command(args, cwd=root / "candidate", timeout=1260, log=root / "private/candidate.log", on_settled=settled)
    except BaseException:
        current = load(root)
        current["child_returncode"] = 1
        save(root, current)
        raise
    current = load(root)
    current["child_returncode"] = 0
    save(root, current)
    current["artifact_continuity"] = canonical_continuity(root)
    current["phase"] = "executed"
    save(root, current)


def cleanup(root: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "keyless_reading_list_owned_cleanup", Path(__file__).with_name("keyless_reading_list_cleanup.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    state = load(root)
    state["cleanup"] = module.cleanup(root, lambda *args: docker(root, *args))
    save(root, state)
    if not state["cleanup"]["verified"]:
        raise RuntimeError("cleanup_unverified")


NETWORK_CATEGORIES = ("external_font_stylesheet", "external_font_binary", "other_external")
NETWORK_COUNT_LIMIT = 1000


def browser_network_counts(progress_dir: Path) -> dict:
    """Expose only validated fixed categories and capped integers, never request data."""
    result = {}
    for project in ("generated-desktop", "generated-mobile"):
        counts = dict.fromkeys(NETWORK_CATEGORIES, 0)
        result[project] = {"status": "not_observed", "counts": counts}
        path = progress_dir / f"{project}.network-counts.json"
        if not path.exists() and not path.is_symlink():
            continue
        result[project]["status"] = "invalid"
        try:
            if (path.is_symlink() or not path.is_file()
                    or any(parent.is_symlink() for parent in path.parents)
                    or path.stat().st_size > 512):
                continue
            observed = read_json(path)
            if (not isinstance(observed, dict) or set(observed) != set(NETWORK_CATEGORIES)
                    or any(type(value) is not int or not 0 <= value <= NETWORK_COUNT_LIMIT
                           for value in observed.values())):
                continue
            result[project] = {"status": "observed",
                               "counts": {name: observed[name] for name in NETWORK_CATEGORIES}}
        except (OSError, ValueError, TypeError):
            pass  # Diagnostics never change acceptance status or print private data.
    return result


def public_summary(root: Path) -> dict:
    state = load(root)
    legs = {name: "unverified" for name in LEGS}
    child = {}
    if (root / "run/receipt.json").is_file():
        child = read_json(root / "run/receipt.json")
        actual = child.get("legs", {})
        allowed = {"not_run", "attempted_unverified", "running", "failed", "passed"}
        if set(actual) == LEGS and all(value in allowed for value in actual.values()):
            legs = actual
    raw_cleanup = state.get("cleanup")
    cleanup_result = raw_cleanup if isinstance(raw_cleanup, dict) else {}

    def valid_count(name):
        value = cleanup_result.get(name)
        return type(value) is int and 0 <= value <= 1000

    valid_cleanup = (set(cleanup_result) == {"verified", "errors", "pending_mutations", "checked_resources"}
                     and type(cleanup_result.get("verified")) is bool
                     and isinstance(cleanup_result.get("errors"), list)
                     and all(isinstance(code, str) for code in cleanup_result["errors"])
                     and valid_count("pending_mutations") and valid_count("checked_resources"))
    cleanup_summary = {
        "verified": valid_cleanup and cleanup_result["verified"],
        "errors_count": len(cleanup_result.get("errors", [])) if isinstance(cleanup_result.get("errors"), list) else 0,
        "pending_mutations": cleanup_result["pending_mutations"] if valid_count("pending_mutations") else 0,
        "checked_resources": cleanup_result["checked_resources"] if valid_count("checked_resources") else 0,
    }
    continuity = False
    if state.get("phase") == "executed" and state.get("child_returncode") == 0 and state.get("artifact_continuity") is True:
        try:
            continuity = (canonical_continuity(root)
                          and audit_candidate(root / "candidate") == state.get("publication_manifest"))
        except (ValueError, OSError, TypeError, subprocess.SubprocessError):
            pass  # Final evidence is rechecked; private failures are never echoed.
    passed = (continuity and cleanup_summary["verified"] and cleanup_summary["errors_count"] == 0
              and cleanup_summary["pending_mutations"] == 0 and cleanup_summary["checked_resources"] == 6)
    known_errors = {"ValueError", "RuntimeError", "CalledProcessError", "TimeoutExpired", "KeyboardInterrupt",
                    "FileNotFoundError", "HTTPError", "URLError", "JSONDecodeError", "PermissionError"}
    error = state.get("failure_type")
    child_error = child.get("failure_type")
    if not isinstance(child_error, str) or child_error not in known_errors:
        child_error = "UnclassifiedError" if child_error is not None else None
    if legs["exported_artifact_boot"] in {"running", "failed", "passed"}:
        child_checkpoint = "export_boot_entered"
    elif legs["cli_export_same_bytes"] in {"running", "failed", "passed"}:
        child_checkpoint = "cli_export_entered"
    elif (root / "run/browser-result.json").is_file():
        child_checkpoint = "browser_result_written"
    elif legs["normal_signin"] in {"attempted_unverified", "passed"}:
        child_checkpoint = "browser_call_entered"
    else:
        child_checkpoint = "before_browser" if child else "no_child_receipt"
    progress_dir = root / "run/private/browser-progress"
    checkpoints = ("chromium_page_ready", "signin_surface_ready", "signed_in", "app_ready", "crud_verified",
                   "reload_verified", "peer_context_ready", "peer_signed_in", "peer_list_ready",
                   "peer_own_add_verified", "peer_list_isolated", "peer_direct_read_denied",
                   "peer_direct_write_denied", "owner_after_peer_verified", "anonymous_denied",
                   "no_page_errors", "peer_isolation_verified")
    browser_checkpoints = {}
    for project in ("generated-desktop", "generated-mobile"):
        checkpoint = "not_observed"
        for mark in checkpoints:
            marker = progress_dir / f"{project}.{mark}"
            if marker.is_symlink() or not marker.is_file():
                break
            checkpoint = mark
        browser_checkpoints[project] = checkpoint
    return {"status": "passed" if passed else "failed", "source": SOURCE, "candidate": CANDIDATE,
            "control": state["control"], "mode": "curated_provider_free_fixture", "live_ag2": False,
            "provider_calls": 0, "attempts": int(state["run_started"]),
            "images": {name: {key: item[key] for key in ("reference", "id")} for name, item in state["images"].items()},
            "preview_id": (state.get("preview") or {}).get("id"),
            "artifact_continuity": bool(continuity), "cleanup": cleanup_summary,
            "legs": dict(sorted(legs.items())),
            "exported_signed_in_readback": "not_run", "factory_generation": "not_run",
            "failure_type": error if error in known_errors or error is None else "UnclassifiedError",
            "child_failure_type": child_error, "child_checkpoint": child_checkpoint,
            "browser_checkpoints": browser_checkpoints,
            "browser_network_count_limit": NETWORK_COUNT_LIMIT,
            "browser_network": browser_network_counts(progress_dir)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("init", "prepare", "images", "run", "cleanup", "summary", "audit"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--candidate", type=Path)
    args = parser.parse_args()
    root = args.root.absolute()
    try:
        if args.mode == "audit":
            print(json.dumps(audit_candidate(args.candidate or root / "candidate")))
            return 0
        if args.mode == "summary":
            value = public_summary(root)
            print(json.dumps(value))
            return 0 if value["status"] == "passed" else 1
        if args.mode == "cleanup" and not (root / "ledger.json").exists():
            print(json.dumps({"cleanup": "no_resources_registered"}))
            return 0
        {"init": initialize, "prepare": prepare, "images": images, "run": exercise, "cleanup": cleanup}[args.mode](root)
        print(json.dumps({"phase": args.mode, "status": "completed"}))
        return 0
    except BaseException as exc:
        if (root / "ledger.json").is_file():
            try:
                state = load(root)
                state["failure_type"] = type(exc).__name__
                save(root, state)
            except Exception:
                pass  # A corrupt ledger cannot be repaired or echoed as public evidence.
        print(json.dumps({"phase": args.mode, "status": "failed", "failure_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt("hosted_step_interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    raise SystemExit(main())
