"""GitHub-hosted Ubuntu entry point for the registered Reading Plan callback."""
import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from callback_supervisor import run_callback
from isolated_preview import ID, LABEL

EGRESS_CHECK = """
import socket
from pathlib import Path
assert all(row.split()[1] != '00000000' for row in Path('/proc/net/route').read_text().splitlines()[1:])
assert all(not (row.split()[1] == '00' and int(row.split()[8], 16) & 1)
           for row in Path('/proc/net/ipv6_route').read_text().splitlines())
try:
    socket.getaddrinfo('outside-reading-fixture.invalid', 443)
except socket.gaierror:
    pass
else:
    raise RuntimeError('external_dns_resolved')
with socket.create_connection(('127.0.0.1', 18763), timeout=2):
    pass
"""


def require_public_job(env, platform):
    expected = {
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "BlocUnited-LLC/mozaiks",
        "GITHUB_REF": "refs/heads/test/factory-launcher-boundary",
        "GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ATTEMPT": "1",
        "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted",
        "MONGO_URI": "mongodb://127.0.0.1:27028/mozaiksai",
    }
    if platform != "linux" or any(env.get(key) != value for key, value in expected.items()):
        raise ValueError("callback requires the exact credentialless Ubuntu job")


def private_json(root, name):
    path = root / name
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("expected a private fixture handoff file")
    return json.loads(path.read_text(encoding="utf-8"))


def verify_draft(receipt, record, rows, digest, workflow_version):
    expected = (receipt["appId"], receipt["artifactId"], receipt["version"], receipt["ownerSubject"])
    actual = (record.app_id, record.id, record.version_number, record.commit_metadata.author_user_id)
    if actual != expected or digest != receipt["archiveSha256"] or workflow_version != receipt["workflowArtifactId"]:
        raise ValueError("registered draft identity or digest mismatch")
    candidates = [
        row for row in rows if (
            row.get("app_id") == "mozaiks-factory" and row.get("target_app_id") == receipt["appId"] and row.get("artifact_id") == receipt["artifactId"]
            and row.get("build_registry_id") == receipt["buildRegistryId"]
            and row.get("user_id") == receipt["ownerSubject"] and row.get("provider") == "docker"
            and row.get("phase") == "active" and row.get("status") == "running"
        )
    ]
    if len(candidates) != 1 or not ID.fullmatch(candidates[0].get("session_id") or ""):
        raise ValueError("exact saved preview is not active")
    return candidates[0]


def docker(args, *, timeout, input=None):
    return subprocess.run(["docker", *args], input=input, text=True, capture_output=True,
                          env={key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ},
                          timeout=timeout, check=True)


def verify_namespace(*, receipt, preview_id, job, network_id, identity_id, image_id, runner=docker):
    from browser_namespace import browser_command

    def inspect(kind, identifier):
        row, = json.loads(runner([kind, "inspect", identifier], timeout=10).stdout)
        return row

    inventory = {"job": job, "network": inspect("network", network_id),
                 "preview": inspect("container", preview_id), "identity": inspect("container", identity_id),
                 "image": inspect("image", image_id), "browser_image": image_id}
    browser_command(**inventory)
    if inventory["preview"]["Config"]["Labels"].get(LABEL) != job:
        raise ValueError("preview ownership mismatch")
    host = inventory["preview"]["HostConfig"]
    if host.get("Dns") != ["127.0.0.1"] or host.get("NetworkMode") != network_id:
        raise ValueError("preview DNS or network mode differs from the isolated fixture")
    runner(["exec", preview_id, "python", "-IB", "-c", EGRESS_CHECK], timeout=10)
    active = {name: receipt[name] for name in ("appId", "artifactId", "version", "buildRegistryId", "archiveSha256")}
    return inventory, active


async def verify_deregistered(sandbox_id):
    import httpx
    from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar

    registrar = resolve_keycloak_preview_registrar()
    if registrar is None:
        raise RuntimeError("exact identity registrar missing")
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        await registrar._authenticate(client)
        if await registrar._lookup(client, sandbox_id) is not None:
            raise RuntimeError("exact identity client remains")

async def main(root):
    from mozaiksai.core.artifacts import get_artifact_store
    from mozaiksai.core.artifacts.models import resolve_canonical_bundle_entry
    from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore, get_artifact_preview_sessions

    receipt = private_json(root, "reading-list-workbench.json")
    settings = private_json(root, "reading-callback-job.json")
    actor = private_json(root, "reading-callback-actor.json")
    print("reading_plan_callback_stage=draft_readback", flush=True)
    record = await get_artifact_store().get_build_record(app_id=receipt["appId"], build_record_id=receipt["artifactId"])
    if record is None or record.build_family != "app_bundle" or record.lifecycle_status != "draft":
        raise ValueError("registered fixture draft missing")
    archive = Path(record.commit_metadata.metadata["artifact_path"]).resolve(strict=True)
    if not archive.is_relative_to(root) or archive.stat().st_size > 80_000_000:
        raise ValueError("fixture archive is outside the disposable root or oversized")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if resolve_canonical_bundle_entry(record).sha256 != digest:
        raise ValueError("stored fixture archive digest mismatch")
    store = MongoPreviewStore()
    preview = verify_draft(receipt, record, await store.list(), digest,
                           record.canonical_inputs_version.get("workflow_bundle"))
    failure = None
    try:
        print("reading_plan_callback_stage=preview_egress", flush=True)
        inventory, active = verify_namespace(receipt=receipt, preview_id=preview["session_id"], job=settings["job"],
            network_id=settings["networkId"], identity_id=settings["identityId"], image_id=settings["browserImage"])
        print("reading_plan_callback_stage=browser_callback", flush=True)
        run_callback(docker, receipt=receipt, active_preview=active, actor=actor,
                     issuer="http://127.0.0.1:18182/realms/native-fixture", **inventory)
    except BaseException as error:
        failure = error
        raise
    finally:
        phase = "client_deregistration"
        try:
            await get_artifact_preview_sessions().stop(preview["sandbox_id"])
            await verify_deregistered(preview["sandbox_id"])
            print("reading_plan_browser_phase=client_deregistration result=passed", flush=True)
            phase = "preview_cleanup"
            if any(row.get("sandbox_id") == preview["sandbox_id"] for row in await store.list()):
                raise RuntimeError("exact preview teardown unconfirmed")
            if docker(["container", "ls", "-aq", "--no-trunc", "--filter", f"id={preview['session_id']}"],
                      timeout=10).stdout.strip():
                raise RuntimeError("exact preview container remains")
            print("reading_plan_browser_phase=preview_cleanup result=passed", flush=True)
        except Exception:
            print(f"reading_plan_browser_phase={phase} result=failed", flush=True)
            if failure is None:
                raise
    print("reading_plan_signed_callback=passed", flush=True)


if __name__ == "__main__":
    try:
        require_public_job(os.environ, sys.platform)
        job_root = Path(sys.argv[1]).resolve(strict=True)
        if not job_root.is_relative_to(Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)):
            raise ValueError("fixture root must be runner-owned scratch")
        asyncio.run(main(job_root))
    except Exception as error:
        print(f"reading_plan_callback_launch=failed category={type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
