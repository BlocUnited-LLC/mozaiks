#!/usr/bin/env python3
"""Keyless CI-only preflight; never a live journey or production supervisor."""
from __future__ import annotations
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

PIN = "5bc4f95ba125daf2f3990b5bbebe19656a6453c9"
LABEL = "org.mozaiks.keyless-preflight.owner"
APP_IMAGE = re.compile(r"mozaiks-generated-app-smoke:[0-9a-f]{12}")
APP_CONTAINER = re.compile(r"mozaiks-generated-app-smoke-[0-9a-f]{12}")

def load(root):
    return json.loads((root / "ledger.json").read_text())

def save(root, state):
    target = root / "ledger.new"
    with target.open("w") as stream:
        json.dump(state, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    target.chmod(0o600)
    target.replace(root / "ledger.json")

def settle_group(process):
    """Settle only the new process group allocated by group_run."""
    for sig, grace in ((signal.SIGTERM, 2), (signal.SIGKILL, 2)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            process.wait(timeout=5)
            return True
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            process.poll()  # Reap the direct child, including after timeout.
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
    return False

def group_run(args, *, timeout, capture_output=False, **kwargs):
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process = subprocess.Popen(args, start_new_session=True, **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    finally:
        if not settle_group(process):
            raise RuntimeError("owned subprocess group did not settle")


def raw(root, args, *, timeout=30, capture=True, **kwargs):
    state = load(root)
    env = {**os.environ, "DOCKER_CONFIG": str(root / "docker-config")}
    run = subprocess.run if os.environ.get("MOZAIKS_PREFLIGHT_SMOKE_GROUP") == "1" else group_run
    return run(
        [state["docker"], *args], timeout=timeout, text=True,
        capture_output=capture, env=env, **kwargs,
    )

def inspect(root, kind, ref):
    result = raw(root, [kind, "inspect", ref])
    if result.returncode == 0:
        rows = json.loads(result.stdout)
        if len(rows) != 1:
            raise RuntimeError("ambiguous Docker inspect")
        return rows[0]
    missing = {
        "Error: No such object: " + ref,
        "Error: No such " + kind + ": " + ref,
        "Error response from daemon: No such " + kind + ": " + ref,
    }
    if kind == "network":
        missing.add("Error response from daemon: network " + ref + " not found")
    if result.returncode == 1 and result.stderr.strip() in missing:
        return None
    raise RuntimeError("Docker inspect failed; absence is unconfirmed")

def allowed(state, kind, ref):
    owner = state["owner"]
    return (
        (kind == "image" and (APP_IMAGE.fullmatch(ref) or ref == "mozaiks-keyless-preview:" + owner))
        or (kind == "container" and (APP_CONTAINER.fullmatch(ref) or ref == "mozaiks-keyless-mongo-" + owner))
        or (kind == "network" and ref == "mozaiks-keyless-net-" + owner)
    )

def register(root, kind, ref):
    state = load(root)
    if not allowed(state, kind, ref):
        raise RuntimeError("unapproved resource name")
    if any(row["kind"] == kind and row["ref"] == ref for row in state["resources"]):
        raise RuntimeError("resource already registered")
    if inspect(root, kind, ref) is not None:
        raise RuntimeError("resource collision; existing resource is not owned")
    entry = {"kind": kind, "ref": ref}
    state["resources"].append(entry)
    state.setdefault("pending_creations", []).append(entry)
    save(root, state)  # Durable before creation, including failed builds.

def owned(root, kind, ref):
    state = load(root)
    if not any(row == {"kind": kind, "ref": ref} for row in state["resources"]):
        raise RuntimeError("refusing removal of an unregistered resource")
    row = inspect(root, kind, ref)
    if row is None:
        return False
    labels = row.get("Labels") if kind == "network" else (row.get("Config") or {}).get("Labels")
    if (labels or {}).get(LABEL) != state["owner"]:
        raise RuntimeError("resource owner label mismatch; refusing removal")
    return True

def option(args, name):
    if args.count(name) != 1:
        raise RuntimeError("one explicit " + name + " is required")
    return args[args.index(name) + 1]

def docker(root, args, *, timeout=120, capture=False, **kwargs):
    state = load(root)
    label = LABEL + "=" + state["owner"]
    args = list(args)
    created = None
    if args[:1] == ["build"]:
        created = {"kind": "image", "ref": option(args, "--tag")}
        register(root, **created)
        args[1:1] = ["--label", label]
    elif args[:1] == ["run"]:
        name = option(args, "--name")
        created = {"kind": "container", "ref": name}
        register(root, **created)
        args[1:1] = ["--label", label]
        if APP_CONTAINER.fullmatch(name):
            args[1:1] = [
                "--network", "mozaiks-keyless-net-" + state["owner"],
                "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--memory=1g", "--cpus=1", "--pids-limit=256",
            ]
    elif args[:2] == ["network", "create"]:
        created = {"kind": "network", "ref": args[-1]}
        register(root, **created)
        args[2:2] = ["--label", label]
    elif args[:1] == ["rm"] or args[:2] in (["image", "rm"], ["network", "rm"]):
        kind, start = ("container", 1) if args[0] == "rm" else (args[0], 2)
        refs = [a for a in args[start:] if not a.startswith("-")]
        if len(refs) != 1:
            raise RuntimeError("cleanup requires exactly one registered reference")
        if not owned(root, kind, refs[0]):
            return subprocess.CompletedProcess(args, 0)
    elif args[:1] in (["exec"], ["logs"]):
        if len(args) < 2 or not owned(root, "container", args[1]):
            raise RuntimeError("inspection requires an owned running container")
    else:
        raise RuntimeError("unsupported Docker command in smoke shim")
    result = raw(root, args, timeout=timeout, capture=capture, **kwargs)
    if created is not None and result.returncode == 0:
        state = load(root)
        state["pending_creations"].remove(created)
        save(root, state)
    return result

def initialize(root, source):
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("only an ephemeral GitHub-hosted runner is supported")
    if (root / "ledger.json").exists():
        raise RuntimeError("refusing to reuse a preflight ledger")
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != PIN:
        raise RuntimeError("checkout does not match the literal runtime pin")
    if any(os.environ.get(key) for key in ("DOCKER_HOST", "DOCKER_CONTEXT")):
        raise RuntimeError("remote or overridden Docker context is not supported")
    real_docker = shutil.which("docker")
    if not real_docker:
        raise RuntimeError("Docker is required")
    state = {"owner": uuid.uuid4().hex, "source": PIN, "docker": str(Path(real_docker).resolve()), "resources": []}
    (root / "docker-config").mkdir()
    save(root, state)
    (root / "bin").mkdir()
    (root / "bin" / "docker").symlink_to(Path(__file__).resolve())

def preview(root, source):
    owner = load(root)["owner"]
    tag = "mozaiks-keyless-preview:" + owner
    with tempfile.TemporaryFile(dir=root) as archive:
        subprocess.run(["git", "-C", str(source), "archive", PIN], stdout=archive, check=True, timeout=90)
        archive.seek(0)
        result = docker(root, [
            "build", "--file", "infra/docker/Dockerfile.preview",
            "--build-arg", "MOZAIKS_SOURCE_REVISION=" + PIN, "--tag", tag, "-",
        ], stdin=archive, timeout=900)
        result.check_returncode()
    image = inspect(root, "image", tag)
    image_id = image["Id"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise RuntimeError("preview image did not produce an immutable ID")
    sys.path.insert(0, str(source))
    from mozaiksai.source_revision import require_validator_runtime, verify_runtime_published
    require_validator_runtime(PIN, image_id)  # Real Docker inspection, outside pytest fakes.
    asyncio.run(verify_runtime_published(PIN))  # Real public branch/ancestry check; no model.
    state = load(root)
    state["preview"] = {"image_id": image_id, "source_label": image["Config"]["Labels"]["org.mozaiks.source-revision"]}
    save(root, state)
    print(json.dumps({"source": PIN, "preview": state["preview"]}), flush=True)

def smoke(root, source):
    state = load(root)
    owner = state["owner"]
    network = "mozaiks-keyless-net-" + owner
    mongo = "mozaiks-keyless-mongo-" + owner
    docker(root, ["network", "create", "--internal", network]).check_returncode()
    docker(root, [
        "run", "--detach", "--name", mongo, "--network", network, "--network-alias", "mongo",
        "--publish", "127.0.0.1::27017", "--tmpfs", "/data/db",
        "public.ecr.aws/docker/library/mongo:7.0",
    ]).check_returncode()
    deadline = time.monotonic() + 60
    while True:
        ping = raw(root, ["exec", mongo, "mongosh", "--quiet", "--eval", "db.adminCommand({ping:1}).ok"], timeout=10)
        if ping.returncode == 0 and ping.stdout.strip() == "1":
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("dedicated Mongo did not become ready")
        time.sleep(1)
    row = inspect(root, "container", mongo)
    host_port = row["NetworkSettings"]["Ports"]["27017/tcp"][0]["HostPort"]
    env = {k: v for k, v in os.environ.items() if not re.search(r"(?:API_KEY|TOKEN|SECRET|PASSWORD|PROXY)", k, re.I)}
    env.update({
        "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
        "MOZAIKS_PREFLIGHT_ROOT": str(root),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHON_DOTENV_DISABLED": "1",
        "MONGO_URI": "mongodb://127.0.0.1:" + host_port + "/keyless_preflight",
        "MOZAIKS_GENERATED_APP_SMOKE_MONGO_URI": "mongodb://mongo:27017/keyless_preflight",
        "MOZAIKS_RUN_GENERATED_APP_DOCKER_SMOKE": "1",
        "MOZAIKS_GENERATED_APP_RUNTIME_PIN": PIN,
        "MOZAIKS_APP_RUNTIME_IMAGE_ID": state["preview"]["image_id"],
        "OPENAI_API_KEY": "sk-test-placeholder", "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
        "MOZAIKS_PREFLIGHT_SMOKE_GROUP": "1",
    })
    junit = root / "smoke.xml"
    result = group_run([
        sys.executable, "-m", "pytest", "-q", "--no-cov", "--reruns", "0",
        "--basetemp", str(root / "pytest"), "--junitxml", str(junit),
        "tests/test_generated_app_container_smoke.py",
    ], cwd=source, env=env, timeout=600)
    state = load(root)
    state["smoke_exit_code"] = result.returncode
    save(root, state)
    result.check_returncode()
    cases = list(ET.parse(junit).getroot().iter("testcase"))
    if len(cases) != 2 or any(case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")):
        raise RuntimeError("expected exactly two executed passing cases, without skips")
    requirements = list((root / "pytest").rglob("generated-app/requirements.txt"))
    expected = "mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/" + PIN + ".zip"
    if len(requirements) != 1 or expected not in requirements[0].read_text().splitlines():
        raise RuntimeError("generated requirements did not preserve the exact public runtime pin")
    if list((root / "pytest").rglob("wheel/mozaiks-*.whl")):
        raise RuntimeError("local wheel fallback was used")
    state = load(root)
    state["smoke"] = {"cases": 2, "skips": 0, "runtime_requirement": expected}
    save(root, state)

def cleanup(root):
    if not (root / "ledger.json").exists():
        print(json.dumps({"cleanup": "no_resources_registered"}))
        return
    state = load(root)
    errors = [
        {**entry, "error": "creation was interrupted; absence cannot prove no late daemon result"}
        for entry in state.get("pending_creations", [])
    ]
    for kind in ("container", "image", "network"):
        for item in reversed(state["resources"]):
            if item["kind"] != kind:
                continue
            try:
                if owned(root, kind, item["ref"]):
                    args = (["rm", "--force", "--volumes"] if kind == "container"
                            else ["image", "rm"] if kind == "image" else ["network", "rm"])
                    raw(root, [*args, item["ref"]], timeout=30).check_returncode()
                if inspect(root, kind, item["ref"]) is not None:
                    raise RuntimeError("resource remains after cleanup")
            except Exception as exc:
                errors.append({"kind": kind, "ref": item["ref"], "error": str(exc)})
    state = load(root)
    state["cleanup"] = {"verified": not errors, "errors": errors, "registered_resources": len(state["resources"])}
    save(root, state)
    print(json.dumps(state, indent=2))
    if errors:
        raise RuntimeError("owned-resource cleanup was not verified")

def interrupted(signum, frame):
    raise KeyboardInterrupt("preflight interrupted")

def main():
    signal.signal(signal.SIGTERM, interrupted)
    if Path(sys.argv[0]).name == "docker":
        root = Path(os.environ["MOZAIKS_PREFLIGHT_ROOT"]).resolve()
        return docker(root, sys.argv[1:], timeout=600).returncode
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("init", "preview", "smoke", "cleanup"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    source = root / "source"
    {"init": lambda: initialize(root, source), "preview": lambda: preview(root, source),
     "smoke": lambda: smoke(root, source), "cleanup": lambda: cleanup(root)}[args.mode]()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
