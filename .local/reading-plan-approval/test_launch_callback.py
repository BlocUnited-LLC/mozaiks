import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import launch_callback as launch


def test_callback_job_refuses_untrusted_runner():
    with pytest.raises(ValueError, match="Ubuntu"):
        launch.require_public_job({"RUNNER_ENVIRONMENT": "self-hosted"}, "linux")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_digest, registered", [(True, True), (False, True), (False, False)])
async def test_launcher_validates_draft_before_invoking_supervisor(monkeypatch, tmp_path, bad_digest, registered, capsys):
    from mozaiksai.core import artifacts
    from mozaiksai.core.artifacts import models
    from mozaiksai.core.sandbox import preview_sessions

    archive = tmp_path / "ReadingList.zip"
    archive.write_bytes(b"synthetic archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    receipt = {"appId": "app", "artifactId": "draft", "version": 2, "ownerSubject": "owner",
               "archiveSha256": "f" * 64 if bad_digest else digest, "workflowArtifactId": "workflow",
               "buildRegistryId": "build"}
    settings = {"job": "job", "identityId": "identity", "networkId": "network", "browserImage": "image"}
    actor = {"subject": "owner", "username": "fixture-owner", "password": "synthetic"}
    for name, payload in (("reading-list-workbench.json", receipt),
                          ("reading-callback-job.json", settings),
                          ("reading-callback-actor.json", actor)):
        (tmp_path / name).write_text(json.dumps(payload))
    monkeypatch.setattr(launch, "private_json", lambda root, name: json.loads((root / name).read_text()))
    metadata = SimpleNamespace(author_user_id="owner", metadata={"artifact_path": str(archive)})
    record = SimpleNamespace(app_id="app", id="draft", version_number=2, commit_metadata=metadata,
                             build_family="app_bundle", lifecycle_status="draft",
                             canonical_inputs_version={"workflow_bundle": "workflow"})
    store = SimpleNamespace(get_build_record=AsyncMock(return_value=record))
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    monkeypatch.setattr(models, "resolve_canonical_bundle_entry", lambda _: SimpleNamespace(sha256=digest))
    row = {"app_id": "mozaiks-factory", "target_app_id": "app", "sandbox_id": "sandbox", "artifact_id": "draft", "build_registry_id": "build", "user_id": "owner",
           "provider": "docker", "phase": "active", "status": "running", "session_id": "e" * 64}
    if registered:
        row["keycloak_issuer"] = "http://127.0.0.1:18182/realms/native-fixture"
    monkeypatch.setattr(preview_sessions, "MongoPreviewStore",
                        lambda: SimpleNamespace(list=AsyncMock(side_effect=[[row], []])))
    stop = AsyncMock()
    monkeypatch.setattr(preview_sessions, "get_artifact_preview_sessions", lambda: SimpleNamespace(stop=stop))
    monkeypatch.setattr(launch, "docker", Mock(return_value=SimpleNamespace(stdout="")))
    verify = Mock(return_value=({"job": "job"}, receipt))
    invoke = Mock()
    monkeypatch.setattr(launch, "verify_namespace", verify)
    monkeypatch.setattr(launch, "run_callback", invoke)
    if bad_digest:
        with pytest.raises(ValueError, match="digest mismatch"):
            await launch.main(tmp_path)
        verify.assert_not_called()
        invoke.assert_not_called()
    elif not registered:
        with pytest.raises(RuntimeError, match="client registration unconfirmed"):
            await launch.main(tmp_path)
        stop.assert_awaited_once_with("sandbox")
        assert "client_deregistration result=failed" in capsys.readouterr().out
    else:
        await launch.main(tmp_path)
        assert verify.call_args.kwargs["preview_id"] == row["session_id"]
        assert invoke.call_args.kwargs["receipt"] == receipt
        assert invoke.call_args.kwargs["actor"] == actor
        stop.assert_awaited_once_with("sandbox")
        assert "client_deregistration result=passed" in capsys.readouterr().out
