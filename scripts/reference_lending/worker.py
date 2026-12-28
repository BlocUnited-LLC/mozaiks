"""Private worker qualification for the lending rehearsal. No paid mode."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not __package__:
    # -I retains installed runtime precedence. scripts/ is outside the OSS wheel.
    sys.path.append(str(ROOT))

from mozaiksai import source_revision
from scripts.isolated_journey_supervisor import IsolatedJourneySupervisor
from scripts.reference_lending.fixture import APP_ID, build_fixture

SCENARIO = "scripts/journeys/tool-lending-library.json"
EXPECTED_SCENARIO = "b6a81b71b135fb4b7f5e7161149b8f461309bd0010f7a0f194bf16157c18a47d"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def saved_fixture() -> bytes:
    files = build_fixture()
    app = json.loads(files["app.json"])
    require(app["appId"] == APP_ID and app["authRequired"] is True, "Expected signed-in lending app")
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, source in sorted(files.items()):
            require(all(part not in {".", "..", ""} for part in name.split("/")) and "\\" not in name,
                    "Invalid fixture path")
            archive.writestr(zipfile.ZipInfo(APP_ID + "/" + name), source.encode("utf-8"))
    return data.getvalue()


def read_saved(archive: bytes, digest: str) -> dict[str, str]:
    require(sha(archive) == digest and archive == saved_fixture(), "Unexpected fixture bytes")
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        return {p.removeprefix(APP_ID + "/"): z.read(p).decode("utf-8") for p in z.namelist()}


def qualify(revision: str, wheel: Path, output: Path) -> dict:
    require(re.fullmatch("[0-9a-f]{40}", revision) is not None, "Use a full commit")
    require(source_revision.clean_checkout_commit(ROOT) == revision, "Source pin mismatch")
    require(source_revision.current_runtime_revision() == source_revision.RuntimeRevision(
        revision, "installed_revision_file"), "Run with -I from the installed matching OSS wheel")
    origin = json.loads(importlib.metadata.distribution("mozaiks").read_text("direct_url.json") or "{}")
    wheel_sha = sha(wheel.read_bytes())
    require(origin.get("archive_info", {}).get("hashes", {}).get("sha256") == wheel_sha,
            "Install this exact wheel with pip so direct_url.json records its archive digest")
    with zipfile.ZipFile(wheel) as package:
        require(json.loads(package.read(source_revision.REVISION_FILE)) == {
            "schema_version": source_revision.REVISION_SCHEMA, "commit": revision,
        }, "Wheel revision mismatch")
    require(sha((ROOT / SCENARIO).read_bytes()) == EXPECTED_SCENARIO, "Unreviewed lending scenario")
    saved = saved_fixture()
    digest = sha(saved)
    output.mkdir(mode=0o700, exist_ok=False)
    path = output / "fixture.zip"
    path.write_bytes(saved)
    files = read_saved(path.read_bytes(), digest)
    return {"evidence": "synthetic_fixture_only", "source": revision, "wheel_sha256": wheel_sha,
            "scenario_sha256": EXPECTED_SCENARIO, "app_id": APP_ID, "fixture_sha256": digest,
            "fixture_files": len(files), "fixture_version": "fixture-" + digest[:24]}


def preview_context(dest: Path, revision: str) -> None:
    """Stage only tracked bytes. Supply the stock preview Dockerfile's exact revision default."""
    require(re.fullmatch("[0-9a-f]{40}", revision) is not None, "Invalid source revision")
    with tempfile.TemporaryFile() as buf:
        subprocess.run(["git", "--no-replace-objects", "-C", str(ROOT), "archive", "--format=tar", revision],
                       env={"PATH": os.environ["PATH"]}, stdout=buf, check=True, timeout=60)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as archive:
            require(archive.pax_headers.get("comment") == revision, "Unexpected archive revision")
            archive.extractall(dest, filter="data")
    recipe = (dest / "infra/docker/Dockerfile.preview").read_text("utf-8")
    arg = "ARG MOZAIKS_SOURCE_REVISION=\n"
    require(recipe.count(arg) == 1 and not (dest / "Dockerfile").exists(), "Unknown preview build contract")
    (dest / "Dockerfile").write_text(recipe.replace(arg, f"ARG MOZAIKS_SOURCE_REVISION={revision}\n"), "utf-8")


def registrar(args, evidence: dict) -> dict:
    from scripts.reference_lending.rehearsal import verify_registrar

    with tempfile.TemporaryDirectory(dir=args.output) as tmp:
        with IsolatedJourneySupervisor(timeout_seconds=240, cleanup_timeout_seconds=15) as owner:
            asyncio.run(verify_registrar(owner, args.keycloak, Path(tmp)))
    require(owner.cleanup_verified, "Unverified issuer cleanup")
    return {**evidence, "evidence": "registrar_only", "model_calls": 0, "cleanup_verified": True}


HOST_SUITES = ("isolated_journey_supervisor", "docker_test_run", "journey_preview",
               "journey_provider_meter", "journey_luna_responses")


def check_report(report: Path) -> dict:
    from xml.etree.ElementTree import parse

    cases = list(parse(report).iter("testcase"))
    names = {(row.attrib["classname"].split(".")[-1], row.attrib["name"]) for row in cases}
    require(len(names) == len(cases) and {pair[0] for pair in names} == {"test_" + name for name in HOST_SUITES},
            "Incomplete worker suite")
    required = {
        "test_studio_generated_workflow_and_edit_share_one_isolated_allowance[outage]",
        "test_studio_generated_workflow_and_edit_share_one_isolated_allowance[insufficient-remaining]",
        "test_stopping_preview_with_queued_model_request_never_sends_it",
    }
    require(required <= {name for suite, name in names if suite == "test_journey_preview"},
            "Missing Docker preview isolation checks")
    skipped = []
    for row in cases:
        require(row.find("error") is None and row.find("failure") is None, "Worker qualification failed")
        skip = row.find("skipped")
        if skip is not None:
            require(row.attrib["classname"].split(".")[-1] == "test_isolated_journey_supervisor"
                    and skip.get("message") in {"Windows Job admission", "Windows Job containment"},
                    "Worker qualification skipped applicable tests")
            skipped.append(row.attrib["name"])
    return {"passed": len(cases) - len(skipped), "windows_only_skips": skipped}


def host_checks(owner, output: Path, image: str, browsers: Path, executable: Path) -> dict:
    # Only the upstream zero-provider checks. Never forward operator variables.
    report = output.resolve() / "worker.xml"
    home = output.resolve() / "test-home"
    home.mkdir(mode=0o700)
    require(not report.exists() and not report.is_symlink() and not (ROOT / ".env").exists(),
            "Expected a fresh isolated environment")
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home), "ENV": "test", "PYTHONDONTWRITEBYTECODE": "1",
        "LOGS_BASE_DIR": str(home / "logs"), "MOZAIKS_QUALIFICATION_TEST_IMAGE": image,
        "MOZAIKS_QUALIFICATION_PLAYWRIGHT_PYTHON": sys.executable, "PLAYWRIGHT_BROWSERS_PATH": str(browsers),
        "MOZAIKS_QUALIFICATION_CHROMIUM": str(executable),
    }
    child = owner.start("provider-free-qualification", [
        sys.executable, "-B", "-m", "pytest", "-o", "addopts=", "-q", "-p", "no:cacheprovider",
        "--tb=short", "--junitxml", str(report), *(f"tests/test_{suite}.py" for suite in HOST_SUITES),
    ], cwd=ROOT, env=env, output_path=output / "private-qualification.log")
    require(owner.wait(child) == 0, "Worker qualification failed")
    return check_report(report)


def rehearse(args, evidence: dict) -> dict:
    from scripts.reference_lending.rehearsal import preview

    require(not any(os.environ.get(var) for var in ("MOZAIKS_TEST_PEAK_GIB", "MOZAIKS_TEST_RESERVE_GIB")),
            "Use the unmodified physical disk admission limits")
    from playwright.sync_api import sync_playwright

    browsers = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""))
    require(browsers.is_absolute() and browsers.is_dir(), "Set a private, absolute Playwright browsers directory")
    with sync_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        require(executable.resolve().is_relative_to(browsers.resolve()) and os.access(executable, os.X_OK),
                "Install the matching Playwright Chromium first")
    if args.mode == "rehearse":
        require(args.mongod.is_file() and os.access(args.mongod, os.X_OK) and (args.keycloak / "bin/kc.sh").is_file()
                and not (args.keycloak / "data").exists(), "Expected disposable worker prerequisites")
    else:
        require(args.mode == "qualify-host", "Unexpected Docker mode")
    started = time.monotonic()
    with IsolatedJourneySupervisor.docker_journey(workspace=args.output, timeout_seconds=3600,
                                                   cleanup_timeout_seconds=30) as (owner, resources):
        resources.record_runtime("", [args.wheel])
        with tempfile.TemporaryDirectory(dir=args.output) as build:
            preview_context(Path(build), args.revision)
            image = resources.build(Path(build))
        source_revision.require_validator_runtime(args.revision, image)
        evidence.update(image_id=image, run_id=resources.run_id)
        evidence["worker_image_s"] = round(time.monotonic() - started, 2)
        if args.mode == "qualify-host":
            evidence["checks"] = host_checks(owner, args.output, image, browsers, executable)
        else:
            files = read_saved((args.output / "fixture.zip").read_bytes(), evidence["fixture_sha256"])
            asyncio.run(preview(owner, args, evidence, files))
        owner.check()
    require(owner.cleanup_verified, "Unverified worker cleanup")
    kind = "host_checks_only" if args.mode == "qualify-host" else "signed_in_fixture_only"
    return {**evidence, "evidence": kind, "cleanup_verified": True}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--wheel", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("package")
    commands.add_parser("qualify-host")
    auth = commands.add_parser("registrar")
    auth.add_argument("--keycloak", required=True, type=Path, help="Clean disposable Keycloak distribution")
    smoke = commands.add_parser("rehearse")
    smoke.add_argument("--keycloak", type=Path, required=True, help="Clean disposable Keycloak distribution")
    smoke.add_argument("--mongod", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    started = time.monotonic()
    receipt = qualify(args.revision, args.wheel, args.output)
    with (args.output / "package.json").open("x") as out:
        json.dump(receipt, out, sort_keys=True)
    if args.mode in {"registrar", "rehearse", "qualify-host"}:
        try:
            receipt = (registrar if args.mode == "registrar" else rehearse)(args, receipt)
        except BaseException as error:
            with (args.output / "failure.json").open("x") as out:
                json.dump({"status": "unverified", "kind": type(error).__name__,
                           "run_id": receipt.get("run_id"), "image_id": receipt.get("image_id"),
                           "duration_s": round(time.monotonic() - started, 2)}, out)
            raise SystemExit("Rehearsal failed. Inspect private evidence and verify cleanup.") from None
        receipt["duration_s"] = round(time.monotonic() - started, 2)
        filename = {"registrar": "registrar.json", "qualify-host": "host.json", "rehearse": "rehearsal.json"}[args.mode]
        with (args.output / filename).open("x") as out:
            json.dump(receipt, out, sort_keys=True)
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
