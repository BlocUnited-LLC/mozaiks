"""Prepare or run one keyless Reading List fixture on an owned Linux worker.

The app is a curated deterministic fixture, not a live Factory/model build.
Only run mode starts services; prepare/preflight never launch Chromium or Docker.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

SOURCE_SHA = "0a80b92e47e61f016e6d44197956f17944bed5f9"
ROOT = Path(__file__).resolve().parents[1]
OWNED_FILES = frozenset({
    "scripts/keyless_reading_list.py", "scripts/keyless_reading_list_fixture.py",
    "scripts/keyless_reading_list_boot.py", "tests/test_keyless_reading_list_fixture.py",
    "tests/test_keyless_reading_list_boot.py", "tests/test_keyless_reading_list_runner.py",
    "web_shell/playwright/generated-ui/reading-list.real-host.acceptance.spec.js",
    "web_shell/playwright/fixtures/readingListNetworkGuard.js",
    "web_shell/tests/readingListNetworkGuard.test.js",
})
HISTORY = {
    "fixture_commit": "fcc57fe584a55a487c0d3e92e08f4f24510e593b",
    "reader_v2_sha256": "a681b961c60253aba8461bc4d22fcb27dfbf598f5cfd3d9dc6ac57b036d355b0",
    "browser_journey_sha256": "c984ef4cf0fb6cebecc3ba3b6ab002a2bc89488d2c56ca8e99f5515017976dbd",
    "historical_product_pins": ["08d05134fb7b7bbb29d080d4e39df5531b1d8dd8", "395e72f3b82de3f3f594a13cbcf86359f057f5e3"],
    "reuse": "Native Keycloak selectors, distinct contexts/subjects, fresh-list reload and peer-isolation assertions; no historical app handler or old acceptance result reused.",
    "historical_receipt": "https://github.com/BlocUnited-LLC/mozaiks/actions/runs/48905066830/job/150405732173",
    "historical_result": "failed browser display; seed/Mongo/cleanup passed; zero model requests",
}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def source_identity() -> str:
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Use a clean locally committed harness candidate, not a dirty exact-main claim.")
    subprocess.run(["git", "merge-base", "--is-ancestor", SOURCE_SHA, "HEAD"], cwd=ROOT, check=True)
    changed = set(git("diff", "--name-only", SOURCE_SHA, "HEAD").splitlines())
    if changed - OWNED_FILES:
        raise ValueError("Harness candidate changes product files outside this acceptance task.")
    return git("rev-parse", "HEAD")


def hashes(app_root: Path) -> dict[str, str]:
    from scripts.generated_ui_acceptance import _app_files
    return {name: hashlib.sha256(data).hexdigest() for name, data in _app_files(app_root).items()}


def profile_for(files: dict[str, str], candidate: dict) -> dict:
    from mozaiksai.core.runtime.app.auth_contract import APP_AUTH_COMPONENTS
    routes = [{"path": "/books", "component": "SchemaPage", "schema": "books",
               "kind": "declarative", "heading": "Reading List"}]
    for page in json.loads(files["ui/route_manifest.json"])["pages"]:
        if page["path"] == "/books":
            continue
        if page["component"] not in APP_AUTH_COMPONENTS:
            raise ValueError("Unexpected fixture route outside the reviewed Reading List inventory.")
        routes.append({"path": page["path"], "component": page["component"], "kind": "auth",
                       "excluded_reason": "Normal OIDC sign-in/callback is exercised within each books case; other auth routes are not separately evaluated."})
    routes.extend([
        {"path": "/me", "component": "ProfilePage", "kind": "extension",
         "excluded_reason": "Inherited profile editing is outside this book-record fixture."},
        {"path": "/u/:username", "component": "ProfilePage", "kind": "extension",
         "excluded_reason": "Public profile lookup is outside this private book-record fixture."},
    ])
    return {"candidate": candidate, "routes": routes, "cases": [
        {"id": "route:/books", "route": "/books", "project": project}
        for project in ("generated-desktop", "generated-mobile")
    ]}


def prerequisites(args: argparse.Namespace) -> list[str]:
    missing = []
    if sys.platform != "linux":
        missing.append("supported off-laptop Linux worker required")
    if shutil.which("docker") is None:
        missing.append("Docker unavailable")
    if shutil.which("node") is None or shutil.which("npm") is None:
        missing.append("Node/npm unavailable")
    if not (ROOT / "web_shell/node_modules/@playwright/test").is_dir():
        missing.append("lockfile browser dependencies and supported Chromium required")
    for name in ("preview_image", "mongo_image", "identity_image"):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", getattr(args, name, "") or ""):
            missing.append(name + " must be an already available immutable image ID")
    return missing


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def execute(args: argparse.Namespace) -> dict:
    from scripts import generated_ui_acceptance as acceptance
    from scripts.keyless_reading_list_fixture import APP_ID, materialize
    from tests.test_paired_experience_browser import (
        _identity_realm_fixture,
        _live_owner,
        _ports,
        _sanitized,
    )

    source = source_identity()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    files = materialize()
    app_root = output / "workspace/app"
    app_root.mkdir(parents=True)
    for name, content in files.items():
        target = app_root / name
        if not target.resolve().is_relative_to(app_root):
            raise ValueError("Fixture path escaped the app bundle.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    canonical = hashes(app_root)
    candidate = {"app_id": APP_ID, "revision": "synthetic-reading-list-v1",
                 "source_sha": source, "bundle_sha256": acceptance.bundle_digest(app_root)}
    profile = profile_for(files, candidate)
    acceptance.validate_real_host_profile(profile, app_root=app_root, repo_root=ROOT)
    write_json(output / "files.sha256.json", canonical)
    write_json(output / "profile.json", profile)
    result = {"status": "prepared", "runtime_source_pin": SOURCE_SHA, "harness_source_sha": source,
              "candidate": candidate, "history": HISTORY, "mode": "curated_provider_free_fixture",
              "live_ag2": False, "factory_build": "not_run", "provider_calls": 0,
              "legs": {key: "not_run" for key in (
                  "normal_signin", "add_edit_ui", "reload_persistence", "second_account_isolation",
                  "cli_export_same_bytes", "exported_artifact_boot")},
              "owned_cleanup": "no_resources_started"}
    receipt = output / "receipt.json"
    write_json(receipt, result)
    if args.mode == "prepare":
        return result
    missing = prerequisites(args)
    result["prerequisites"] = missing
    if missing:
        result["status"] = "blocked"
        write_json(receipt, result)
        return result
    if args.mode == "preflight":
        result["status"] = "preflight_only"
        result["note"] = "No browser or service launch. Chromium socket support remains an execution prerequisite."
        write_json(receipt, result)
        return result
    result["status"] = "running"
    write_json(receipt, result)
    try:
        live = _live_owner()
        from mozaiksai.source_revision import image_runtime_revision
        if image_runtime_revision(args.preview_image) != SOURCE_SHA:
            raise ValueError("Preview image source label must match the exact public runtime pin.")
        for image in (args.mongo_image, args.identity_image):
            value = json.loads(live.docker("image", "inspect", image))
            if len(value) != 1 or value[0]["Id"] != image:
                raise ValueError("Fixture image identity changed.")
        live.IMAGES = {"mongo": args.mongo_image, "identity": args.identity_image}
        private = live.EVIDENCE_ROOT / ("reading-list-" + uuid4().hex)
        realm = _identity_realm_fixture(output / "private/identity-realm.json", files)
        mongo, oidc, api, web = _ports()
        launch = argparse.Namespace(workspace=app_root.parent, mongo_port=mongo, oidc_port=oidc,
            api_port=api, web_port=web, native_callback=None, client_origin=None, identity_realm=realm)
        write_json(output / "image-pins.json", {"preview": args.preview_image, "source_label": SOURCE_SHA,
                   "mongo": args.mongo_image, "identity": args.identity_image})

        def exercise(state, backend, runtime_env):
            with live.frontend_preview(state, private, runtime_env) as preview:
                owned = acceptance.OwnedBrowserLaunch.from_driver(app_root=app_root, repo_root=ROOT,
                    candidate=candidate, state=state, backend=backend, runtime_env=runtime_env, preview=preview)
                child_env = live.clean_environment(dict(os.environ), {
                    "PYTHON_DOTENV_DISABLED": "1", "COMMUNITY_LIVE_CONFIG": str(private / "environment.json")})
                for key in ("normal_signin", "add_edit_ui", "reload_persistence", "second_account_isolation"):
                    result["legs"][key] = "attempted_unverified"
                write_json(receipt, result)
                progress = output / "private/browser-progress"
                try:
                    progress.mkdir(mode=0o700)
                except OSError:
                    pass  # Diagnostics cannot be a release gate.
                else:
                    child_env["MOZAIKS_READING_LIST_PROGRESS"] = str(progress)
                with patch.dict(os.environ, child_env, clear=True):
                    browser = acceptance.run_playwright_acceptance(app_root=app_root, repo_root=ROOT,
                        mode="real_host", profile_path=output / "profile.json", base_url=state["base_url"],
                        spec_path="playwright/generated-ui/reading-list.real-host.acceptance.spec.js",
                        owned_launch=owned, evidence_dir=output / "private/browser", timeout_seconds=420)
                write_json(output / "browser-result.json", _sanitized(browser, [u["password"] for u in state["users"]]))
                if not browser["success"] or browser.get("runtime_identity") != "verified_owned_launch":
                    raise RuntimeError("Owned browser Reading List acceptance failed; no export acceptance claimed.")
                for key in ("normal_signin", "add_edit_ui", "reload_persistence", "second_account_isolation"):
                    result["legs"][key] = "passed"
                if hashes(app_root) != canonical:
                    raise ValueError("Browser run changed the frozen app artifact.")
                exported = output / "exported"
                env = live.clean_environment(dict(os.environ), {"PYTHON_DOTENV_DISABLED": "1"})
                cli = str(Path(sys.executable).with_name("mozaiks"))
                result["legs"]["cli_export_same_bytes"] = "running"
                write_json(receipt, result)
                with (output / "private/export.log").open("wb") as log:
                    subprocess.run([cli, "export", str(app_root), "--output", str(exported)], cwd=ROOT,
                        env=env, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)
                if hashes(exported) != canonical:
                    raise ValueError("Exported canonical bytes differ from the browser-tested artifact.")
                result["legs"]["cli_export_same_bytes"] = "passed"
                from scripts.keyless_reading_list_boot import boot_export
                boot_state = {**state, "runtime_database": runtime_env["MOZAIKS_APP_DATABASE_NAME"]}
                if "MOZAIKS_APP_DATA_DATABASE_NAME" in runtime_env:
                    boot_state["runtime_data_database"] = runtime_env["MOZAIKS_APP_DATA_DATABASE_NAME"]
                result["legs"]["exported_artifact_boot"] = "running"
                write_json(receipt, result)
                boot = boot_export(exported, source_sha=SOURCE_SHA, canonical_hashes=canonical,
                                   state=boot_state, evidence=output / "boot")
                if boot.get("status") != "passed" or not boot.get("cleanup", {}).get("verified"):
                    raise RuntimeError("Exported app boot or owned cleanup was not verified.")
                result["legs"]["exported_artifact_boot"] = "passed"
                result["exported_record_data"] = "not_exported; Mongo remains external to source export"
        result["owned_cleanup"] = "unverified"
        write_json(receipt, result)
        try:
            live.run(launch, private, exercise=exercise)
            result["status"] = "passed"
        except Exception as exc:
            result.update(status="failed", failure_type=type(exc).__name__)
            result["legs"] = {key: ("failed" if value == "running" else value) for key, value in result["legs"].items()}
        finally:
            if (private / "environment.json").is_file():
                state = json.loads((private / "environment.json").read_text())
                result["owned_cleanup"] = state.get("cleanup_status", "unverified")
                if result["owned_cleanup"] != "complete":
                    result["status"] = "failed"
            write_json(receipt, result)
        return result

    except Exception as exc:
        result.update(status="failed", failure_type=type(exc).__name__)
        write_json(receipt, result)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "preflight", "run"))
    parser.add_argument("--output", type=Path, required=True, help="New directory outside tracked source")
    parser.add_argument("--preview-image")
    parser.add_argument("--mongo-image")
    parser.add_argument("--identity-image")
    args = parser.parse_args()
    try:
        result = execute(args)
    except Exception as exc:
        print(json.dumps({"status": "failed", "failure_type": type(exc).__name__}))
        return 1
    print(json.dumps({key: result[key] for key in ("status", "runtime_source_pin", "harness_source_sha", "legs")}))
    return 0 if result["status"] in {"prepared", "preflight_only", "passed"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
