from __future__ import annotations

import asyncio
import importlib
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge, _wrap_tool_with_context
from mozaiksai.core.workflow.context.authority import (
    ContextAuthorityError,
    build_context_authority_policy,
)
from tests.factory_context import factory_context
from tests.reviewed_pack_fixture import reviewed_pack_fixture


def _load_generate_and_download_module():
    workspace = Path(__file__).resolve().parents[1]
    file_path = (
        workspace
        / "factory_app"
        / "workflows"
        / "AppGenerator"
        / "tools"
        / "generate_and_download.py"
    )
    module_name = "tests.appgenerator_generate_and_download_persistence_direct"
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generate_and_download_module = _load_generate_and_download_module()


class _Context:
    def __init__(self, initial=None, *, reviewed_pack_ids=None) -> None:
        self.data = factory_context(initial)
        if reviewed_pack_ids is not None:
            self.data = reviewed_pack_fixture(self.data, reviewed_pack_ids)

    def set(self, key, value) -> None:
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)


class _FakeStore:
    def __init__(self) -> None:
        self.calls = []

    async def save_database_migration(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {
            "migration_id": kwargs["migration"]["migration_id"],
            "app_id": kwargs["app_id"],
            "build_id": kwargs["build_id"],
            "status": kwargs["status"],
        }


class _FakeArtifactStore:
    def __init__(self) -> None:
        self.calls = []

    async def create_build_record(self, **kwargs):
        self.calls.append(dict(kwargs))
        from mozaiksai.core.artifacts.models import BuildRecord

        return BuildRecord(
            _id="av_bundle_1",
            app_id=kwargs["app_id"],
            build_family=kwargs["build_family"],
            build_key=kwargs["build_key"],
            version_number=1,
            lineage_root_id="av_bundle_1",
            files_manifest=kwargs.get("files_manifest") or [],
            commit_metadata=kwargs.get("commit_metadata") or {},
        )


def test_download_projects_admitted_bundle_overlays_and_deletions() -> None:
    forbidden_path = "modules/billing/backend/token_wallet_ledger.py"
    context = ContextVariablesBridge(
        {
            "generated_files": {
                "app.json": '{"id":"billing-app"}',
                "modules/billing/backend/service.py": "class BillingService:\n    pass\n",
                forbidden_path: "class TokenWalletLedger:\n    pass\n",
            },
            "code_files": [
                {
                    "filename": "modules/billing/backend/service.py",
                    "content": "class BillingService:\n    async def list_products(self, ctx, **params):\n        return []\n",
                }
            ],
            "deleted_files": [forbidden_path],
        }
    )
    files_map = generate_and_download_module.admitted_app_file_map(context)

    assert files_map["app.json"] == '{"id":"billing-app"}'
    assert "async def list_products" in files_map["modules/billing/backend/service.py"]
    assert forbidden_path not in files_map


def test_persist_pending_schema_migration_records_staged_history(monkeypatch, tmp_path: Path) -> None:
    fake_store = _FakeStore()
    monkeypatch.setattr(generate_and_download_module, "BuilderArtifactStore", lambda: fake_store)

    context = _Context({"artifact_version_id": "artifact_123", "revision_scope": "feature"})
    migration_file = tmp_path / "data/migrations/m_1.json"
    migration_file.parent.mkdir(parents=True)
    accepted_bytes = b'{"migration_id":"m_1","changes":{"new_collections":["users"]}}\r\n'
    migration_file.write_bytes(accepted_bytes)
    record = asyncio.run(
        generate_and_download_module._persist_pending_schema_migration(
            pending_migration={"migration_id": "m_1", "changes": {"new_collections": ["users"]}},
            app_id="app_123",
            build_id="build_123",
            workflow_name="AppGenerator",
            chat_id="chat_123",
            context_variables=context,
            generated_app_dir=str(tmp_path),
        )
    )

    assert record["migration_id"] == "m_1"
    assert fake_store.calls[0]["artifact_version_id"] == "artifact_123"
    assert fake_store.calls[0]["change_class"] == "feature"
    assert context.data["persisted_database_migration"]["status"] == "staged"
    assert context.data["staged_database_migration_path"] == "data/migrations/m_1.json"
    assert migration_file.read_bytes() == accepted_bytes


@pytest.mark.parametrize("pinned_source", [None, "av_stale_app_bundle"])
def test_initial_app_bundle_is_parentless_with_upstream_artifacts(monkeypatch, tmp_path: Path, pinned_source) -> None:
    fake_artifact_store = _FakeArtifactStore()
    artifacts_mod = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: fake_artifact_store)
    async def latest(**kwargs):
        current = {"workflow_bundle": "av_newer_workflow"}
        return {kind: current[kind] for kind in kwargs["artifact_kinds"] if kind in current}

    monkeypatch.setattr(artifacts_mod, "resolve_latest_artifact_version_refs", latest)
    zip_path = tmp_path / "GeneratedApp.zip"
    zip_path.write_bytes(b"fake bundle bytes")
    context = _Context({
        "build_mode": "initial",
        "app_id": "app_123",
        "artifact_version_id": "av_workflow_1",
        "revision_source_artifact_version_id": pinned_source,
        "workflow_integration_metadata": {"source_artifact_version_id": "av_newer_workflow"},
        "app_bundle_acceptance_result": {"workflow_integration": {
            "passed": True, "metadata": {"source_artifact_version_id": "av_workflow_1"},
        }},
    })

    asyncio.run(generate_and_download_module._register_app_bundle_artifact_version(
        app_id="app_123", user_id="user_123", workflow_name="AppGenerator",
        chat_id="chat_123", bundle_name="GeneratedApp", zip_path=zip_path,
        context_variables=context,
    ))

    assert fake_artifact_store.calls[0]["parent_build_record_id"] is None
    assert fake_artifact_store.calls[0]["canonical_inputs_version"] == {"workflow_bundle": "av_workflow_1"}
    metadata = fake_artifact_store.calls[0]["commit_metadata"]["metadata"]
    assert metadata["phase"] == "genesis"
    assert metadata["target_app_id"] == "app_123"


@pytest.mark.parametrize("sequence", ["app_revision", "full_rebuild"])
def test_register_app_bundle_artifact_version_sets_context_and_parent(monkeypatch, tmp_path: Path, sequence) -> None:
    from factory_app.workflows._shared.pack_selection import available_pack_rows
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        verified_selected_pack_sources,
    )

    # Use the real selected descriptor rather than an invented installed path
    # and unsupported pack.config field.
    selected = available_pack_rows({}, pack_ids={"operator_readiness"})["operator_readiness"]
    identities = verified_selected_pack_sources([selected])
    fake_artifact_store = _FakeArtifactStore()
    artifacts_mod = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: fake_artifact_store)

    zip_path = tmp_path / "GeneratedApp.zip"
    zip_path.write_bytes(b"fake bundle bytes")
    context = _Context(
        {
            "artifact_version_id": "av_new_workflow" if sequence == "full_rebuild" else "av_parent_1",
            "refinement_request_meta": {"build_family": "app_bundle", "build_record_id": "av_parent_1"},
            "workflow_sequence": sequence,
            "build_mode": "revision",
            "run_build_binding": {
                "phase": "refinement", "build_registry_id": "appreg_1",
                "target_app_id": "app_123", "build_id": "build_1",
            },
            "build_id": "build_1",
            "build_registry_id": "appreg_1",
            "app_build_plan": {"capability_packs": [selected]},
            "available_capability_packs": [{"id": "unselected_pack"}],
            "app_bundle_acceptance_status": "passed",
            "app_bundle_acceptance_result": {
                "status": "passed",
                "workflow_integration": {"passed": True, "metadata": {"source_artifact_version_id": "av_new_workflow"}},
                "resolved_capability_packs": identities,
                "validation_evidence": {"completed": ["bundle_scan"], "failed": []},
            },
            "app_bundle_validation_evidence": {"completed": ["bundle_scan"], "failed": []},
        }, reviewed_pack_ids=["operator_readiness"],
    )
    input_versions = {"design_docs": "av_design_docs_1", "theme_capture": "av_theme_capture_1"}
    monkeypatch.setattr("factory_app.workflows._shared.export_inputs.export_input_versions",
                        AsyncMock(return_value=input_versions))

    artifact_version = asyncio.run(
        generate_and_download_module._register_app_bundle_artifact_version(
            app_id="app_123",
            user_id="user_123",
            workflow_name="AppGenerator",
            chat_id="chat_123",
            bundle_name="GeneratedApp",
            zip_path=zip_path,
            context_variables=context,
            runtime_revision={"status": "pinned", "revision": "f" * 40},
        )
    )

    assert artifact_version.id == "av_bundle_1"
    assert fake_artifact_store.calls[0]["commit_metadata"]["metadata"]["runtime_revision"] == {
        "status": "pinned", "revision": "f" * 40,
    }
    assert fake_artifact_store.calls[0]["build_family"] == "app_bundle"
    assert fake_artifact_store.calls[0]["build_key"] == "app_bundle"
    assert fake_artifact_store.calls[0]["parent_build_record_id"] == "av_parent_1"
    assert fake_artifact_store.calls[0]["canonical_inputs_version"] == {
        **input_versions,
        "workflow_bundle": "av_new_workflow",
    }
    assert fake_artifact_store.calls[0]["lifecycle_status"].value == "draft"
    assert fake_artifact_store.calls[0]["validation_status"].value == "passed"
    metadata = fake_artifact_store.calls[0]["commit_metadata"]["metadata"]
    assert metadata["build_id"] == "build_1"
    assert metadata["build_registry_id"] == "appreg_1"
    assert metadata["app_bundle_acceptance"]["status"] == "passed"
    assert metadata["validation_evidence"]["failed"] == []
    saved_pack = metadata["capability_packs"][0]
    assert "pack_source_path" not in saved_pack
    assert saved_pack["version"] and saved_pack["digest"]
    # A revision is saved as a draft for review: only its acceptance records one.
    assert "acceptance" not in metadata
    context.data["app_build_plan"]["capability_packs"][0]["capabilities"][0]["capability_id"] = "changed"
    assert metadata["capability_packs"][0]["capabilities"][0]["capability_id"] == "operator_readiness.profile.select"
    assert context.data["artifact_version_id"] == "av_bundle_1"


def test_a_recorded_build_pins_its_workspace_pack_rows_to_the_identity_acceptance_verified(
    monkeypatch, tmp_path: Path,
) -> None:
    """The workspace registry vouches at a version only; the saved rows carry the digest acceptance verified.

    A refinement verifies the saved rows again, so a pack edited in place after
    this build was recorded no longer verifies, while a shipped catalog row is
    recorded as selected. Without an identity from acceptance the build is not
    recorded at all.
    """
    import shutil

    from factory_app.workflows._shared.pack_selection import available_pack_rows
    from factory_app.workflows.AppGenerator.tools import (
        resolve_managed_capability_templates as resolver,
    )
    from tests.test_factory_pack_selection import _enable_managed

    _enable_managed(tmp_path / "workspace", monkeypatch)

    fake_artifact_store = _FakeArtifactStore()
    artifacts_mod = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: fake_artifact_store)
    monkeypatch.setattr(
        artifacts_mod, "resolve_latest_artifact_version_refs", lambda **kwargs: asyncio.sleep(0, result={}),
    )
    workspace = tmp_path / "workspace" / "registered-context"
    # Use a current, fully typed module source for Factory review. The archived
    # community example has an old module schema and remains untouched.
    source = Path(__file__).resolve().parents[1] / "factory_app/build_context/content"
    shutil.copytree(source, workspace / "content", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    offerings = available_pack_rows({}, pack_ids={"content", "mozaikspay"})
    row = dict(offerings["content"])
    row.pop("digest")  # Registry/version input; acceptance must provide the recorded pin.
    catalog_row = dict(offerings["mozaikspay"])
    identities = [
        resolver.pack_identity(entry)
        for entry in resolver.verified_selected_pack_sources(
            [row, catalog_row], context_variables={"build_context_root": str(workspace)},
        )
    ]
    zip_path = tmp_path / "GeneratedApp.zip"
    zip_path.write_bytes(b"fake bundle bytes")

    def register(acceptance_result):
        context = _Context({
            "app_id": "app_123",
            "build_id": "build_1",
            "build_registry_id": "appreg_1",
            "build_context_root": str(workspace),
            "app_build_plan": {"capability_packs": [dict(row), dict(catalog_row)]},
            "app_bundle_acceptance_status": "passed",
            "app_bundle_acceptance_result": acceptance_result,
        }, reviewed_pack_ids=["content", "mozaikspay"])
        return asyncio.run(
            generate_and_download_module._register_app_bundle_artifact_version(
                app_id="app_123", user_id="user_123", workflow_name="AppGenerator", chat_id="chat_123",
                bundle_name="GeneratedApp", zip_path=zip_path, context_variables=context,
            )
        )

    register({"status": "passed", "resolved_capability_packs": identities})
    saved_row, saved_catalog = fake_artifact_store.calls[0]["commit_metadata"]["metadata"]["capability_packs"]
    fresh = resolver.verify_pack_integrity(workspace / "content", "content")
    assert saved_row == {**{key: value for key, value in row.items() if key != "pack_source_path"},
                         "digest": fresh["digest"]}
    assert saved_catalog == {key: value for key, value in catalog_row.items() if key != "pack_source_path"}
    assert resolver.verified_selected_pack_sources([saved_row], context_variables={"build_context_root": str(workspace)})

    # Edited in place at the same version, the pack no longer verifies against what the build recorded.
    contract = workspace / "content" / "contract.yaml"
    contract.write_bytes(contract.read_bytes() + b"\n# edited in place\n")
    with pytest.raises(resolver.PackIntegrityError, match="selected digest does not match freshly verified source"):
        resolver.verified_selected_pack_sources([saved_row], context_variables={"build_context_root": str(workspace)})

    recorded = len(fake_artifact_store.calls)
    with pytest.raises(resolver.PackIntegrityError, match="acceptance recorded no verified identity"):
        register({"status": "passed"})
    assert len(fake_artifact_store.calls) == recorded


def test_register_app_bundle_artifact_version_marks_failed_acceptance(monkeypatch, tmp_path: Path) -> None:
    fake_artifact_store = _FakeArtifactStore()
    artifacts_mod = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: fake_artifact_store)
    monkeypatch.setattr(
        artifacts_mod,
        "resolve_latest_artifact_version_refs",
        lambda **kwargs: asyncio.sleep(0, result={}),
    )

    zip_path = tmp_path / "GeneratedApp.zip"
    zip_path.write_bytes(b"fake bundle bytes")
    context = _Context(
        {
            "app_bundle_acceptance_status": "failed",
            "app_bundle_acceptance_result": {
                "status": "failed",
                "validation_evidence": {"completed": [], "failed": ["module_wiring"]},
            },
            "app_bundle_validation_evidence": {"completed": [], "failed": ["module_wiring"]},
        }
    )

    asyncio.run(
        generate_and_download_module._register_app_bundle_artifact_version(
            app_id="app_123",
            user_id="user_123",
            workflow_name="AppGenerator",
            chat_id="chat_123",
            bundle_name="GeneratedApp",
            zip_path=zip_path,
            context_variables=context,
        )
    )

    assert fake_artifact_store.calls[0]["validation_status"].value == "failed"
    metadata = fake_artifact_store.calls[0]["commit_metadata"]["metadata"]
    assert metadata["validation_evidence"]["failed"] == ["module_wiring"]


@pytest.mark.parametrize("parent_lookup", ["no_parent", "lookup_failed"])
def test_a_first_build_is_saved_as_a_draft_without_acceptance_evidence(monkeypatch, tmp_path: Path, parent_lookup) -> None:
    """Generation is not acceptance: a parentless build is saved DRAFT for review, carrying no acceptance evidence.

    That holds whatever its validation said, and for a revision run whose
    parent could not be read. Only an authorized acceptance (Studio's accept)
    makes it current and writes the evidence.
    """

    class _UnreadableContext(_Context):
        def get(self, key, default=None):
            if key in {"artifact_version_id", "build_mode"}:
                raise RuntimeError("context unavailable")
            return super().get(key, default)

    fake_artifact_store = _FakeArtifactStore()
    artifacts_mod = importlib.import_module("mozaiksai.core.artifacts")
    monkeypatch.setattr(artifacts_mod, "get_artifact_store", lambda: fake_artifact_store)
    monkeypatch.setattr(
        artifacts_mod, "resolve_latest_artifact_version_refs", lambda **kwargs: asyncio.sleep(0, result={}),
    )
    zip_path = tmp_path / "GeneratedApp.zip"
    zip_path.write_bytes(b"fake bundle bytes")
    context_type = _Context if parent_lookup == "no_parent" else _UnreadableContext
    asyncio.run(
        generate_and_download_module._register_app_bundle_artifact_version(
            app_id="app_123", user_id="user_123", workflow_name="AppGenerator", chat_id="chat_123",
            bundle_name="GeneratedApp", zip_path=zip_path,
            context_variables=context_type({"app_bundle_acceptance_status": "passed"}),
        )
    )

    (call,) = [call for call in fake_artifact_store.calls if call["build_family"] == "app_bundle"]
    assert call["parent_build_record_id"] is None and call["lifecycle_status"].value == "draft"
    assert "acceptance" not in call["commit_metadata"]["metadata"]


@pytest.mark.asyncio
async def test_rebuild_with_missing_original_app_record_cannot_register_a_parentless_draft(tmp_path):
    store = _FakeArtifactStore()
    context = _Context({
        "build_mode": "revision", "workflow_sequence": "full_rebuild", "artifact_version_id": "av_workflow",
        "refinement_request_meta": {"build_family": "app_bundle"},
    })
    with pytest.raises(ValueError, match="revision_baseline_binding_missing"):
        await generate_and_download_module._register_app_bundle_artifact_version(
            app_id="app_123", user_id="user_123", workflow_name="AppGenerator", chat_id="chat_123",
            bundle_name="GeneratedApp", zip_path=tmp_path / "GeneratedApp.zip",
            context_variables=context, artifact_store=store,
        )
    assert store.calls == []


def test_generate_and_download_blocks_failed_acceptance_before_writing(monkeypatch) -> None:
    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("finalization continued after failed acceptance")

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(generate_and_download_module, "_inject_agent_context_env", noop)
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    monkeypatch.setattr(AppRegistryService, "update_build_status", fail_if_called)
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", fail_if_called)

    context = _Context(
        {
            "chat_id": "chat_123",
            "app_id": "app_123",
            "generated_files": {
                "config/secrets.yaml": "secrets:\n  - name: BAD\n    value: raw-secret\n",
            },
        }
    )

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            {},
            "Bundle ready.",
            context_variables=context,
        )
    )

    assert result["status"] == "error"
    assert result["app_bundle_acceptance_status"] == "failed"
    assert context.data["app_bundle_acceptance_status"] == "failed"
    assert result["bundle_errors"]


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_generate_and_download_uses_canonical_build_root_and_propagates_registration_failure(
    monkeypatch,
    tmp_path: Path,
    line_ending: str,
) -> None:
    async def noop(*_args, **_kwargs):
        return None

    async def passed_acceptance(**_kwargs):
        return {
            "passed": True,
            "status": "passed",
            "bundle_scan": {"errors": []},
            "validation_evidence": {"completed": ["bundle_scan"], "failed": []},
        }

    async def registration_failure(**_kwargs):
        raise RuntimeError("artifact registration failed")

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "_inject_agent_context_env", noop)
    monkeypatch.setattr(generate_and_download_module, "run_app_bundle_acceptance_gate", passed_acceptance)
    # This case isolates persistence after admission; gate behavior is tested separately below.
    monkeypatch.setattr(generate_and_download_module, "resolve_export_gate", lambda *args, **kwargs: {"allow_export": True})
    monkeypatch.setattr(
        generate_and_download_module,
        "_register_app_bundle_artifact_version",
        registration_failure,
    )

    context = _Context(
        {
            "chat_id": "chat_123",
            "app_id": "app-123",
            "build_id": "build-123",
            "generated_files": {
                "app.json": '{"app_id":"app-123"}',
                "README.md": line_ending.join(["First line", "Second line", ""]),
            },
        }
    )

    with pytest.raises(RuntimeError, match="artifact registration failed"):
        asyncio.run(
            generate_and_download_module.generate_and_download(
                {},
                "Bundle ready.",
                context_variables=context,
            )
        )

    expected_app_dir = tmp_path / "generated" / "apps" / "app-123" / "build-123" / "app"
    assert (expected_app_dir / "app.json").exists()
    expected_bytes = line_ending.join(["First line", "Second line", ""]).encode("utf-8")
    assert (expected_app_dir / "README.md").read_bytes() == expected_bytes
    assert not (tmp_path / "generated_apps").exists()


@pytest.mark.parametrize("export_result", [{"success": True}, {"success": False}, None, "exception"])
def test_requested_github_export_failure_does_not_report_ready(monkeypatch, tmp_path, export_result):
    module = generate_and_download_module
    monkeypatch.setattr(module, "resolve_current_build_artifact", AsyncMock(return_value=(None, {}, type("Artifact", (), {"id": None})())))
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    for name in ("_inject_agent_context_env", "_register_app_bundle_artifact_version"):
        monkeypatch.setattr(module, name, AsyncMock(return_value=None))
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    monkeypatch.setattr(AppRegistryService, "update_build_status", AsyncMock(return_value={"success": True}))
    async def accepted_snapshot(*, files, context_variables, **_kwargs):
        from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

        context_variables.set("generated_files", files)
        context_variables.set("app_build_plan", {"build_tasks": []})
        accepted = {
            "passed": True, "status": "passed", "bundle_scan": {"errors": []},
            "validation_evidence": {"completed": ["bundle_scan"], "failed": []},
            "snapshot_digest": artifact_snapshot_digest(context_variables, files),
        }
        context_variables.set("app_bundle_acceptance_result", accepted)
        context_variables.set("app_bundle_acceptance_status", "passed")
        context_variables.set("app_validation_status", "passed")
        context_variables.set("integration_tests_passed", True)
        return accepted

    monkeypatch.setattr(module, "run_app_bundle_acceptance_gate", accepted_snapshot)
    monkeypatch.setattr(module, "use_ui_tool", AsyncMock(return_value={
        "status": "completed", "action": "export_to_github",
    }))
    monkeypatch.setattr(module, "export_app_code_to_github", AsyncMock(
        return_value=export_result,
        side_effect=TimeoutError("export timed out") if export_result == "exception" else None,
    ))
    context = _Context({
        "chat_id": "chat", "app_id": "app", "build_id": "build", "user_id": "owner",
        "generated_files": {"app.json": '{"app_id":"app"}'},
    })
    result = asyncio.run(module.generate_and_download({}, "Bundle ready.", context_variables=context))
    succeeded = export_result == {"success": True}
    assert result["status"] == ("success" if succeeded else "error")
    assert result["outcome"] == ("ready" if succeeded else "blocked")
    assert Path(result["bundle_zip"]).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("build_status", [None, "pending", "skipped", "failed"])
async def test_download_rejects_unverified_build_before_writing_or_registering(monkeypatch, tmp_path, build_status):
    module = generate_and_download_module
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(module, "_inject_agent_context_env", AsyncMock())
    registration = AsyncMock()
    monkeypatch.setattr(module, "_register_app_bundle_artifact_version", registration)

    async def contract_checks_pass(*, files, context_variables, **kwargs):
        from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

        result = {"passed": True, "status": "passed", "snapshot_digest": artifact_snapshot_digest(context_variables, files)}
        context_variables.set("app_bundle_acceptance_result", result)
        context_variables.set("app_bundle_acceptance_status", "passed")
        # Re-running contract checks cannot stand in for the missing build.
        context_variables.set("integration_tests_passed", True)
        return result

    monkeypatch.setattr(module, "run_app_bundle_acceptance_gate", contract_checks_pass)
    context = _Context({
        "chat_id": "chat", "app_id": "app", "build_id": "build",
        "generated_files": {"app.json": '{"app_id":"app"}'},
        "app_build_plan": {"build_tasks": []}, "app_validation_status": build_status,
    })
    result = await module.generate_and_download({}, "Draft", context_variables=context)
    assert result["status"] == "error"
    assert result["outcome"] == "blocked"
    assert result["export_gate"]["allow_export"] is False
    registration.assert_not_awaited()
    assert not (tmp_path / "generated").exists()


@pytest.mark.parametrize("agent,outcome", [
    ("AppSchemaAgent", "repair_schema"), ("ConfigMiddlewareAgent", "repair_integration"),
    ("ModelAgent", "repair_models"), ("ServiceAgent", "repair_service"),
    ("ControllerAgent", "repair_controller"), ("FrontendStubAgent", "repair_frontend"),
    ("DatabaseAgent", "repair_database"), ("UnapprovedAgent", "blocked"),
])
def test_export_failure_uses_the_selected_canonical_repair_lane(agent, outcome):
    result = generate_and_download_module._export_repair_outcome({
        "bundle_repair": {"status": "needs_revision", "target_agent": agent},
    })

    assert result == outcome


def test_export_failure_routes_evidenced_task_recovery_before_artifact_repair():
    result = generate_and_download_module._export_repair_outcome({
        "task_recovery_request": {"root_task_ids": ["failed_service"]},
        "bundle_repair": {"status": "needs_revision", "target_agent": "ServiceAgent"},
    })

    assert result == "repair_tasks"


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_handoff", [False, True])
async def test_packaging_publishes_registered_review_path_under_real_context_authority(monkeypatch, tmp_path, reject_handoff):
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    module = generate_and_download_module
    monkeypatch.setattr(module, "resolve_current_build_artifact", AsyncMock(return_value=(None, {}, type("Artifact", (), {"id": None})())))
    monkeypatch.setattr(module, "resolve_export_gate", lambda *args, **kwargs: {"allow_export": True})
    root = Path(__file__).resolve().parents[1]
    definitions = yaml.safe_load((root / "factory_app/workflows/AppGenerator/context_variables.yaml").read_text(encoding="utf-8"))["definitions"]
    if reject_handoff:
        definitions.pop("bundle_path")
    policy = build_context_authority_policy(workflow_name="AppGenerator", definitions=definitions)
    context = ContextVariablesBridge(factory_context({
        "chat_id": "chat", "app_id": "host", "build_id": "build", "user_id": "owner",
        "generated_files": {"app.json": '{"app_id":"target"}'},
    }), authority_policy=policy)
    context._bind_run(("AppGenerator", "host", "chat"), policy)
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    for name in ("_inject_agent_context_env", "_register_app_bundle_artifact_version"):
        monkeypatch.setattr(module, name, AsyncMock(return_value=None))
    update = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(AppRegistryService, "update_build_status", update)
    monkeypatch.setattr(module, "run_app_bundle_acceptance_gate", AsyncMock(return_value={
        "passed": True, "status": "passed", "bundle_scan": {"errors": []},
        "validation_evidence": {"completed": ["bundle_scan"], "failed": []},
    }))
    ui = AsyncMock(return_value={"status": "completed", "action": "continue"})
    monkeypatch.setattr(module, "use_ui_tool", ui)
    tool = _wrap_tool_with_context(module.generate_and_download, context)
    if reject_handoff:
        with pytest.raises(ContextAuthorityError, match="key=bundle_path"):
            await tool({}, "Bundle ready.")
        ui.assert_not_awaited()
        return
    result = await tool({}, "Bundle ready.")
    assert result["status"] == "success"
    staged = update.call_args.kwargs["current_build_run"]["bundle_path"]
    assert context.get("bundle_path") == staged == result["bundle_dir"]
    assert context.get("lifecycle_state") == "review"
    assert context.consume_authorized_context_updates(
        policy=policy, run_identity=("AppGenerator", "host", "chat"),
    )["set"]["bundle_path"] == staged


def _pinned_download(monkeypatch, tmp_path, generated_files, *, workbench=None, **context_values):
    """Run generate_and_download through registration; return written files and the registration call."""
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    module = generate_and_download_module
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(module, "_inject_agent_context_env", AsyncMock(return_value=None))
    monkeypatch.setattr(module, "resolve_current_build_artifact", AsyncMock(return_value=(None, {}, type("Artifact", (), {"id": None})())))
    registration = AsyncMock(return_value=None)
    monkeypatch.setattr(module, "_register_app_bundle_artifact_version", registration)
    monkeypatch.setattr(AppRegistryService, "update_build_status", AsyncMock(return_value={"success": True}))
    accepted_files: list[dict[str, str]] = []

    async def accept(*, files, context_variables, **_kwargs):
        from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

        accepted_files.append(dict(files))
        context_variables.set("app_build_plan", {"build_tasks": []})
        accepted = {"passed": True, "status": "passed", "snapshot_digest": artifact_snapshot_digest(context_variables, files)}
        context_variables.set("app_bundle_acceptance_result", accepted)
        context_variables.set("app_bundle_acceptance_status", "passed")
        context_variables.set("app_validation_status", "passed")
        context_variables.set("integration_tests_passed", True)
        return accepted

    monkeypatch.setattr(module, "run_app_bundle_acceptance_gate", accept)
    monkeypatch.setattr(module, "use_ui_tool", workbench or AsyncMock(return_value={"status": "cancelled"}))
    context = _Context({
        "chat_id": "chat", "app_id": "app", "build_id": "build", "user_id": "owner",
        "generated_files": generated_files, **context_values,
    })
    assert asyncio.run(module.generate_and_download({}, "Bundle ready.", context_variables=context))["status"] == "cancelled"
    app_dir = tmp_path / "generated" / "apps" / "app" / "build" / "app"
    written = {path.relative_to(app_dir).as_posix(): path.read_text(encoding="utf-8")
               for path in app_dir.rglob("*") if path.is_file()}
    # Acceptance ran on exactly the bytes that were written, pin included.
    assert accepted_files[-1] == written
    return written, registration.await_args.kwargs


def test_download_pins_the_exact_runtime_before_acceptance(monkeypatch, tmp_path):
    from mozaiksai.source_revision import runtime_requirement

    # The image check itself is covered below; this test is about the pin.
    monkeypatch.delenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", raising=False)

    written, registered = _pinned_download(monkeypatch, tmp_path, {
        "app.json": '{"app_id":"app"}', "modules/notes/backend/service.py": "import httpx\n",
    }, build_timestamp="2026-12-15T00:00:00Z")
    assert written["requirements.txt"] == f"{runtime_requirement('f' * 40)}\nhttpx\n"
    provenance = yaml.safe_load(written["provenance.yaml"])
    assert provenance["runtime"] == {"revision": "f" * 40, "source": "pinned"}
    assert provenance["created_with"]["build_id"] == "build"
    assert provenance["created_with"]["timestamp"] == "2026-12-15T00:00:00+00:00"
    assert registered["runtime_revision"] == {"status": "pinned", "revision": "f" * 40}


def test_refused_runtime_still_builds_without_a_pin(monkeypatch, tmp_path):
    from mozaiksai import source_revision
    from mozaiksai.core.runtime.app.provenance import (
        AppProvenanceRuntime,
        build_default_app_provenance,
        dump_app_provenance_yaml,
        set_app_provenance_runtime,
    )

    def dirty():
        raise source_revision.RuntimeRevisionRefused("RUNTIME_REVISION_DIRTY", "uncommitted packaged changes: x.py")

    monkeypatch.setattr(source_revision, "_resolve_process_revision", dirty)
    # A revision run carries its baseline's provenance, pin included.
    baseline = set_app_provenance_runtime(
        dump_app_provenance_yaml(build_default_app_provenance(app_kind="generated", created_mode="factory")),
        AppProvenanceRuntime(revision="e" * 40, source="pinned"),
    )
    written, registered = _pinned_download(monkeypatch, tmp_path, {
        "app.json": '{"app_id":"app"}', "provenance.yaml": baseline,
        "requirements.txt": "mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/" + "e" * 40 + ".zip\nhttpx\n",
    })
    # Anyone opening the folder reads why it installs no Mozaiks; the detail stays out.
    assert written["requirements.txt"] == (
        "# Mozaiks runtime not pinned: RUNTIME_REVISION_DIRTY. This folder installs no Mozaiks runtime and "
        "cannot run as is; the app's Launch page in Studio says why.\nhttpx\n"
    )
    assert "runtime" not in yaml.safe_load(written["provenance.yaml"])
    assert registered["runtime_revision"] == {
        "status": "refused", "code": "RUNTIME_REVISION_DIRTY", "detail": "uncommitted packaged changes: x.py",
    }


@pytest.mark.parametrize("image", ["other_commit", "no_label", "not_configured"])
def test_runtime_the_app_test_image_did_not_run_is_never_pinned(monkeypatch, tmp_path, image):
    from mozaiksai import source_revision

    # Acceptance checks the app only inside the configured app test image, so
    # the pin must be the commit that image records.
    seen: list[str | None] = []

    def image_revision(image_id):
        seen.append(image_id)
        return {"other_commit": "e" * 40, "no_label": None, "not_configured": None}[image]

    configured = "sha256:" + "c" * 64
    if image == "not_configured":
        monkeypatch.delenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", raising=False)
    else:
        monkeypatch.setenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", configured)
    monkeypatch.setattr(source_revision, "image_runtime_revision", image_revision)
    written, registered = _pinned_download(monkeypatch, tmp_path, {
        "app.json": '{"app_id":"app"}', "modules/notes/backend/service.py": "import httpx\n",
    })
    # With no app test image nothing was checked in one, and the refusal says so.
    reason = "no_test_image" if image == "not_configured" else None
    assert seen == [None if image == "not_configured" else configured]
    refusal = source_revision.RuntimeRevisionRefused("RUNTIME_REVISION_MISMATCH", reason=reason)
    assert written["requirements.txt"].splitlines() == [source_revision.unpinned_runtime_comment(refusal), "httpx"]
    assert "provenance.yaml" not in written  # a refused pin creates no runtime record
    assert registered["runtime_revision"]["status"] == "refused"
    assert registered["runtime_revision"]["code"] == "RUNTIME_REVISION_MISMATCH"
    assert registered["runtime_revision"].get("reason") == reason
    notice = generate_and_download_module.runtime_revision_notice(registered["runtime_revision"])
    assert notice is not None and notice["message"] == refusal.message
    assert ("checked in an app test image" in notice["message"]) is False


def test_pin_record_names_the_app_test_image_whose_label_matched(monkeypatch, tmp_path):
    configured = "sha256:" + "c" * 64
    monkeypatch.setenv("MOZAIKS_APP_RUNTIME_IMAGE_ID", configured)
    _, registered = _pinned_download(monkeypatch, tmp_path, {"app.json": '{"app_id":"app"}'})
    assert registered["runtime_revision"] == {
        "status": "pinned", "revision": "f" * 40, "validator_image_id": configured,
    }


@pytest.mark.parametrize("pinned", [True, False])
def test_refused_runtime_is_said_in_the_workbench_not_first_at_download(monkeypatch, tmp_path, pinned):
    from mozaiksai import source_revision

    if not pinned:
        def unknown():
            raise source_revision.RuntimeRevisionRefused(
                "RUNTIME_REVISION_UNKNOWN", "no Git checkout", reason="no_revision_record",
            )

        monkeypatch.setattr(source_revision, "_resolve_process_revision", unknown)
    workbench = AsyncMock(return_value={"status": "cancelled"})
    _pinned_download(monkeypatch, tmp_path, {"app.json": '{"app_id":"app"}'}, workbench=workbench)
    shown = workbench.await_args.kwargs["payload"]
    if pinned:
        assert "runtime_revision" not in shown and shown["agent_message"] == "Bundle ready."
        return
    message = source_revision.RUNTIME_REFUSAL_REASONS["no_revision_record"][1]
    assert shown["runtime_revision"] == {"status": "refused", "code": "RUNTIME_REVISION_UNKNOWN", "message": message}
    assert shown["agent_message"] == shown["description"] == (
        f"Your app was built, but it cannot be downloaded yet. {message}"
    )
    assert "no Git checkout" not in str(shown["runtime_revision"])


def test_rebuild_keeps_the_extras_of_a_runtime_line_and_drops_an_old_refusal(monkeypatch, tmp_path):
    from mozaiksai.source_revision import runtime_requirement

    written, _ = _pinned_download(monkeypatch, tmp_path, {
        "app.json": '{"app_id":"app"}',
        "requirements.txt": (
            "# Mozaiks runtime not pinned: RUNTIME_REVISION_DIRTY. This folder installs no Mozaiks runtime.\n"
            "mozaiks[gemini,azure]==0.2.0\nhttpx\n"
        ),
    })
    assert written["requirements.txt"] == f"{runtime_requirement('f' * 40, ['azure', 'gemini'])}\nhttpx\n"


@pytest.mark.parametrize("stale", ["mozaiks==0.2.0", "mozaiks @ https://example.invalid/mozaiks.zip"])
def test_existing_requirements_keep_their_lines_with_the_computed_runtime(monkeypatch, tmp_path, stale):
    from mozaiksai.source_revision import runtime_requirement

    written, _ = _pinned_download(monkeypatch, tmp_path, {
        "app.json": '{"app_id":"app"}', "requirements.txt": f"httpx>=0.27\n{stale}\nPyYAML\n",
    })
    assert written["requirements.txt"] == f"{runtime_requirement('f' * 40)}\nhttpx>=0.27\nPyYAML\n"
