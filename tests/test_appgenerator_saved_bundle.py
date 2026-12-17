from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import recover_saved_bundle as recovery
from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge


@pytest.fixture
def saved():
    binding = RunBuildBinding(build_registry_id="registry", build_id="build", target_app_id="target", phase="genesis")
    files = {"app.json": '{"appId":"target"}\n', "brand/name.txt": "Café\r\n"}
    session = {
        "_id": "generation", "chat_id": "generation", "status": 2, "workflow_name": "AppGenerator",
        "user_id": "owner", "app_id": "factory", "run_build_binding": binding.model_dump(), "app_plan_outcome": "ready",
        "app_build_plan": {"build_tasks": []}, "app_task_batch_status": "completed", "app_assembly_status": "passed",
        "generated_files": files, "app_validation_fingerprint": {"bundle": recovery.validation_files_digest(files)},
        "workflow_bundle_artifact_version_id": "workflows",
    }
    return {"source_session": session, "binding": binding, "owner_user_id": "owner", "execution_app_id": "factory"}


@pytest.mark.parametrize("key,value,error", [
    ("user_id", "other", "owner"), ("run_build_binding", {}, "owner"), ("app_task_batch_status", "partial", "assembled"),
    ("status", 0, "failed"), ("artifact_version_id", "existing", "failed"), ("app_id", "other-host", "owner"),
    ("app_validation_fingerprint", {"bundle": "0" * 64}, "snapshot"),
    ("code_files", [{"filename": "app.json", "content": "{}"}], "snapshot"),
])
@pytest.mark.asyncio
async def test_saved_source_rejected_before_accessing_store(saved, monkeypatch, key, value, error):
    saved["source_session"][key] = value
    monkeypatch.setattr(recovery, "get_artifact_store", lambda: pytest.fail("Invalid source accessed the artifact store"))
    with pytest.raises(ValueError, match=error):
        await recovery.stage_saved_genesis_bundle(**saved)


@pytest.mark.asyncio
async def test_foreign_workflow_cannot_rehydrate_design(saved):
    session = saved["source_session"]
    session["workflow_integration_metadata"] = {"source_artifact_version_id": "workflows"}
    workflow = SimpleNamespace(
        id="workflows", app_id="target", build_family="workflow_bundle", source_workflow="AgentGenerator",
        commit_metadata=SimpleNamespace(author_user_id="other"),
    )
    store = SimpleNamespace(get_build_record=AsyncMock(return_value=workflow))
    with pytest.raises(ValueError, match="workflow bundle does not match"):
        await recovery._saved_context(session, saved["binding"], "owner", store)


@pytest.mark.asyncio
async def test_stage_only_validated_saved_bytes_and_reuse_orphan(saved, monkeypatch, tmp_path):
    session = saved["source_session"]
    saved_files = dict(session["generated_files"])
    # Recovery stages the saved files plus the exact runtime pin, as a normal build does.
    pin = "mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/" + "f" * 40 + ".zip\n"
    ctx = ContextVariablesBridge({
        **session, "design_docs_artifact_version_id": "design", "subscription_contract_artifact_version_id": "sub",
        # This saved source has no provenance.yaml; the pin creates one stamped with the build time.
        "build_timestamp": "2026-12-15T00:00:00Z",
    })
    image = "sha256:" + "a" * 64
    validation_state = {"passed": False}
    store = SimpleNamespace(list_build_records=AsyncMock(return_value=[]))
    monkeypatch.setattr(recovery, "get_artifact_store", lambda: store)
    monkeypatch.setattr(recovery, "_resolve_app_output_dir", lambda **_: tmp_path / "app")
    monkeypatch.setattr(recovery, "_saved_context", AsyncMock(return_value=ctx))

    async def validate(observed, *, request, context_variables):
        assert {path: body for path, body in observed.items() if path not in {"requirements.txt", "provenance.yaml"}} == saved_files
        assert observed["requirements.txt"] == pin
        assert yaml.safe_load(observed["provenance.yaml"])["runtime"] == {"revision": "f" * 40, "source": "pinned"}
        files.clear()
        files.update(observed)
        assert request == {"validation_strategy": "docker", "start_dev_server": False}
        passed = validation_state["passed"]
        status = "passed" if passed else "failed"
        evidence = {"snapshot_digest": artifact_snapshot_digest(ctx, observed), "status": status}
        ctx.set("app_bundle_acceptance_status", status)
        ctx.set("app_validation_status", status)
        ctx.set("app_bundle_acceptance_result", evidence)
        ctx.set("integration_tests_passed", passed)
        return {"status": "success" if passed else "failed", "app_bundle_acceptance_result": evidence,
                "app_validation_result": {"sandbox_image_id": image}}

    files: dict[str, str] = {}

    async def register(**kwargs):
        assert kwargs["include_current_theme"] is False
        assert kwargs["runtime_revision"] == {"status": "pinned", "revision": "f" * 40}
        assert kwargs["chat_id"] == "generation" and kwargs["app_id"] == "target"
        assert kwargs["artifact_store"] is store and kwargs["user_id"] == "owner"
        archive = kwargs["zip_path"]
        with ZipFile(archive) as bundle:
            assert {name: bundle.read(name) for name in bundle.namelist()} == {
                "target/" + name: body.encode() for name, body in files.items()
            }
        metadata = {
            **saved["binding"].model_dump(), "workspace_dir": str(kwargs["app_dir"]), "artifact_path": str(archive),
            "bundle_name": "target", "app_bundle_acceptance": dict(ctx.get("app_bundle_acceptance_result")),
            "app_validation_result": {"sandbox_image_id": image},
        }
        draft = SimpleNamespace(
            id="draft", lifecycle_status="draft", validation_status="passed", source_workflow="AppGenerator",
            source_chat_id="generation", commit_metadata=SimpleNamespace(author_user_id="owner", metadata=metadata),
            canonical_inputs_version={"design_docs": "design", "workflow_bundle": "workflows", "subscription_contract": "sub"},
        )
        store.list_build_records.return_value = [draft]
        return draft

    monkeypatch.setattr(recovery, "validate_materialized_app_bundle", validate)
    registrar = AsyncMock(side_effect=register)
    monkeypatch.setattr(recovery, "_register_app_bundle_artifact_version", registrar)
    with pytest.raises(ValueError, match="has not passed Factory validation"):
        await recovery.stage_saved_genesis_bundle(**saved)
    registrar.assert_not_called()
    assert not list(tmp_path.iterdir())

    assert session["generated_files"] == saved_files  # the saved source is never modified
    validation_state["passed"] = True
    result = await recovery.stage_saved_genesis_bundle(**saved)
    monkeypatch.setattr(recovery, "read_artifact_bundle", AsyncMock(return_value=(files.copy(), [])))
    assert await recovery.stage_saved_genesis_bundle(**saved) == result
    registrar.assert_awaited_once()
    (Path(result["bundle_path"]) / "app.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="workspace differs"):
        await recovery.stage_saved_genesis_bundle(**saved)
