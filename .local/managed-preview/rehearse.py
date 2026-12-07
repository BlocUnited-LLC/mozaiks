"""Managed draft lifecycle rehearsal for the disposable native Studio runner."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import httpx


async def seed(owner, scratch, owner_email=None):
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService
    from mozaiksai.core.artifacts import get_artifact_store
    from mozaiksai.core.session.build_binding import RunBuildBinding
    from tests import test_paired_experience_demo_960 as replay
    from unittest.mock import patch

    original = replay._candidate_files

    def candidate(presentation):
        files = original(presentation)
        manifest = json.loads(files["app.json"])
        manifest["admins"] = [owner_email]
        files["app.json"] = json.dumps(manifest)
        return files

    from contextlib import nullcontext
    with patch.object(replay, "_candidate_files", candidate) if owner_email else nullcontext():
        files, context = await replay._scripted_replay("A", build_context_root=scratch / "build_context")
    if owner_email:
        assert json.loads(files["app.json"])["admins"] == [owner_email]
    assert context["app_task_batch_status"] == "completed"
    app = json.loads(files["app.json"])["appId"]
    created = await AppRegistryService().create_app_record(
        owner_user_id=owner, name="Managed preview fixture", app_id=app,
        chat_app_id="mozaiks-factory", status="draft",
    )
    registry = created["app"]["build_registry_id"]
    binding = RunBuildBinding(build_registry_id=registry, target_app_id=app,
                              build_id=f"build_{uuid4().hex}", phase="genesis")
    archive = scratch / "fixture.zip"
    with ZipFile(archive, "w") as bundle:
        for name, content in sorted(files.items()):
            bundle.writestr(f"fixture/{name}", content)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    record = await get_artifact_store().create_build_record(
        app_id=app, build_family="app_bundle", build_key="app_bundle", lifecycle_status="draft",
        files_manifest=[{"path": "fixture/fixture.zip", "sha256": digest,
                         "size_bytes": archive.stat().st_size, "content_type": "application/zip"}],
        commit_metadata={"author_user_id": owner, "metadata": {
            **binding.model_dump(), "bundle_name": "fixture", "artifact_path": str(archive.resolve()),
        }},
    )
    return registry, record.id


def container_exists(session_id):
    assert re.fullmatch(r"[0-9a-f]{64}", session_id)
    result = subprocess.run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"id={session_id}"],
                            check=True, capture_output=True, text=True, timeout=10)
    return session_id in result.stdout.splitlines()


async def lifecycle(api, registrar, store, registry, artifact, browser_check=None):
    sandbox = None
    session = None
    async with httpx.AsyncClient(timeout=20, trust_env=False) as keycloak:
        await registrar._authenticate(keycloak)
        try:
            response = await api.post(f"/api/artifacts/{artifact}/sandbox", params={"build_registry_id": registry})
            assert response.status_code == 200, f"Studio allocation HTTP {response.status_code}"
            sandbox = response.json()["sandboxId"]
            state = await store.get(sandbox)
            assert state["provider"] == "docker"
            session = state["session_id"]
            assert container_exists(session)
            response = await api.post(f"/api/sandbox/{sandbox}/start")
            assert response.status_code == 200, f"Studio start HTTP {response.status_code}"
            result = response.json()
            assert result["status"] == "running"
            preview = urlsplit(result["previewUrl"])
            assert preview.scheme == "http" and preview.hostname in {"localhost", "127.0.0.1"}
            expected = f"{preview.scheme}://{preview.netloc}/auth/callback"
            client = await registrar._lookup(keycloak, sandbox)
            assert client and client["redirectUris"] == [expected]
            print(json.dumps({"phase": "managed_preview", "callback_exact": True, "container_present": True}))
            if browser_check:
                await browser_check(preview.geturl(), sandbox, client["clientId"])
        finally:
            if sandbox:
                try:
                    stop_status = (await api.post(f"/api/sandbox/{sandbox}/stop")).status_code
                except httpx.HTTPError:
                    stop_status = None
                try:
                    client_absent = await registrar._lookup(keycloak, sandbox) is None
                except Exception:
                    client_absent = False
                container_absent = bool(session) and not container_exists(session)
                print(json.dumps({"phase": "managed_preview_cleanup", "stop_status": stop_status,
                                  "client_absent": client_absent, "container_absent": container_absent}))
                assert stop_status == 200 and client_absent and container_absent


async def main(root):
    from mozaiksai.core.sandbox.keycloak_registration import resolve_keycloak_preview_registrar
    from mozaiksai.core.sandbox.preview_sessions import MongoPreviewStore

    # File is created by the owned runner from the same synthetic browser login.
    path = root / "owner-session.json"
    assert not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o600
    try:
        inputs = json.loads(path.read_text())
    finally:
        path.unlink()
    assert inputs["origin"] == "http://127.0.0.1:8187"
    registrar = resolve_keycloak_preview_registrar()
    assert registrar is not None, "Native Studio registrar configuration is required"
    check = None
    identities = None
    if node := os.getenv("NATIVE_PRIVATE_NODE"):
        private_path = root / "private-identities.json"
        assert not private_path.is_symlink() and stat.S_IMODE(private_path.stat().st_mode) == 0o600
        try:
            identities = json.loads(private_path.read_text())
        finally:
            private_path.unlink()

        async def check(preview, sandbox, client_id):
            fixture = {"preview": preview, "issuer": os.environ["NATIVE_PRIVATE_ISSUER"],
                       "clientId": client_id, "apiAudience": f"mozaiks-preview-api-{sandbox}",
                       "owner": identities[0], "members": identities[1:]}
            env = {key: os.environ[key] for key in ("PATH", "PLAYWRIGHT_BROWSERS_PATH")}
            result = await asyncio.to_thread(
                subprocess.run, ["timeout", "--kill-after=5", "105", node,
                                 str(Path(__file__).with_name("private-preview.mjs"))],
                input=json.dumps(fixture), text=True, capture_output=True, timeout=115, env=env)
            if result.returncode:
                allowed = {"browser_setup", "owner_sign_in", "member_sign_in", "preview_claims",
                           "admin_permissions", "member_private_save", "member_private_reload", "private_cross_reads"}
                for line in result.stdout.splitlines():
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict) and event.get("phase") in allowed and event.get("status") == "failed":
                        print(json.dumps({"phase": event["phase"], "status": "failed"}))
                raise RuntimeError("Managed private browser failed")
            print(json.dumps({"phase": "managed_private_browser", "owner_admin": True,
                              "members_admin_denied": 2, "private_records_reloaded": 2,
                              "cross_reads_denied": 2}))

    registry, artifact = await seed(inputs["subject"], root,
                                    owner_email=identities[0]["email"] if identities else None)
    async with httpx.AsyncClient(base_url=inputs["origin"], trust_env=False, timeout=180,
                                 headers={"Authorization": "Bearer " + inputs["access_token"]}) as api:
        await lifecycle(api, registrar, MongoPreviewStore(), registry, artifact, browser_check=check)


if __name__ == "__main__":
    import sys

    try:
        asyncio.run(main(Path(sys.argv[1]).resolve(strict=True)))
    except Exception as exc:
        print(json.dumps({"phase": "managed_rehearsal", "failure_type": type(exc).__name__}))
        raise SystemExit(1) from None
