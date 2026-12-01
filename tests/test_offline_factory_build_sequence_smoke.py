from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows._shared.workflow_integration import (
    workflow_integration_metadata_from_artifact,
)
from factory_app.workflows.AppGenerator.tools import app_runtime_smoke, app_validation
from mozaiksai.core.artifacts import (
    ArtifactLifecycleStatus,
    ArtifactValidationStatus,
    ArtifactVersionDoc,
)
from tests.import_utils import import_module_directly

_pack_config = import_module_directly("mozaiksai.core.workflow.pack.config")

from tests._generated_acceptance_fixtures import stub_contained_generated_runtime


def _real_factory_lineage_smoke_enabled() -> bool:
    raw = str(os.getenv("RUN_REAL_FACTORY_ARTIFACT_LINEAGE_SMOKE") or "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _live_real_factory_lineage_smoke_enabled() -> bool:
    raw = str(os.getenv("RUN_LIVE_REAL_FACTORY_ARTIFACT_LINEAGE_SMOKE") or "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_subprocess_json_payload(stdout: str) -> dict[str, Any]:
    start = stdout.find("{")
    assert start >= 0, stdout
    return json.loads(stdout[start:])


class _MemoryArtifactStore:
    def __init__(self) -> None:
        self._versions: dict[tuple[str, str], list[ArtifactVersionDoc]] = {}
        self.create_calls: list[dict[str, Any]] = []
        self._counter = 0

    def seed(
        self,
        *,
        app_id: str,
        build_family: str,
        build_key: str | None = None,
    ) -> ArtifactVersionDoc:
        build_key = build_key or build_family
        self._counter += 1
        artifact = ArtifactVersionDoc(
            _id=f"av_{build_family}_{self._counter}",
            app_id=app_id,
            build_family=build_family,
            build_key=build_key,
            version_number=1,
            lineage_root_id=f"av_{build_family}_{self._counter}",
            lifecycle_status=ArtifactLifecycleStatus.CURRENT,
            validation_status=ArtifactValidationStatus.SKIPPED,
            commit_metadata={"metadata": {"summary_payload": {"seeded": build_family}}},
        )
        self._versions.setdefault((build_family, build_key), []).insert(0, artifact)
        return artifact

    async def list_build_records(
        self,
        *,
        app_id: str,
        build_family: str,
        build_key: str | None = None,
        lifecycle_status: ArtifactLifecycleStatus | None = None,
        limit: int = 1,
    ) -> list[ArtifactVersionDoc]:
        keys = [(build_family, build_key)] if build_key else [
            key for key in self._versions if key[0] == build_family
        ]
        versions: list[ArtifactVersionDoc] = []
        for key in keys:
            versions.extend(self._versions.get(key, []))
        versions = [item for item in versions if item.app_id == app_id]
        if lifecycle_status is not None:
            versions = [item for item in versions if item.lifecycle_status == lifecycle_status]
        return versions[:limit]

    async def create_build_record(self, **kwargs: Any) -> ArtifactVersionDoc:
        self.create_calls.append(dict(kwargs))
        self._counter += 1
        artifact = ArtifactVersionDoc(
            _id=f"av_{kwargs['build_family']}_{self._counter}",
            app_id=kwargs["app_id"],
            build_family=kwargs["build_family"],
            build_key=kwargs["build_key"],
            version_number=1,
            parent_build_record_id=kwargs.get("parent_build_record_id"),
            lineage_root_id=f"av_{kwargs['build_family']}_{self._counter}",
            canonical_inputs_version=dict(kwargs.get("canonical_inputs_version") or {}),
            lifecycle_status=kwargs["lifecycle_status"],
            validation_status=kwargs["validation_status"],
            files_manifest=kwargs.get("files_manifest", []),
            commit_metadata=kwargs["commit_metadata"],
        )
        self._versions.setdefault((artifact.build_family, artifact.build_key), []).insert(0, artifact)
        return artifact


def _factory_workflows_root() -> Path:
    return Path(__file__).resolve().parents[1] / "factory_app" / "workflows"


@pytest.fixture
def completed_validation_boundaries(monkeypatch):
    """Execution fixtures for lineage unit tests; admission and context writes stay real."""
    from scripts.smoke_factory_artifact_lineage import validate_app_bundle_from_request

    validator_globals = validate_app_bundle_from_request.__globals__
    smoke = stub_contained_generated_runtime(monkeypatch, validator_globals)
    build = AsyncMock(return_value=app_validation._base_result(strategy="docker", status="passed"))
    monkeypatch.setitem(validator_globals, "_run_sandbox_validation", build)
    return smoke, build


@pytest.mark.asyncio
async def test_offline_build_sequence_smoke_persists_agent_and_app_artifact_chain(monkeypatch, tmp_path) -> None:
    """Exercise the real archive writers, not duplicate lifecycle summaries."""

    graph = _pack_config.load_global_pack_graph(workflows_root=_factory_workflows_root())
    assert graph is not None

    build = next(sequence for sequence in graph.journeys if sequence.id == "build")
    workflow_steps = [step.workflows for step in build.steps if step.workflows]
    transition_steps = [step.transition for step in build.steps if step.transition]

    assert workflow_steps == [
        ["ValueEngine"],
        ["ThemeCapture"],
        ["DesignDocs"],
        ["SubscriptionContractDesigner"],
        ["AgentGenerator"],
        ["AppGenerator"],
        ["AppMediaGenerator"],
        ["SecurityReadiness"],
    ]
    # database_setup_selector is intentionally absent: it gated the build on a
    # question the build does not need answered.
    assert transition_steps == [
        "app_type_selector",
        "coding_journey_selector",
        "app_review",
    ]
    assert graph.artifact_dependency_graph["workflow_bundle"] == [
        "design_docs",
        "subscription_contract",
    ]
    assert "workflow_bundle" in graph.artifact_dependency_graph["app_bundle"]

    store = _MemoryArtifactStore()
    app_id = "offline-build-sequence-smoke"
    design_docs = store.seed(app_id=app_id, build_family="design_docs")
    subscription_contract = store.seed(app_id=app_id, build_family="subscription_contract")
    theme_capture = store.seed(app_id=app_id, build_family="theme_capture")

    artifacts = importlib.import_module("mozaiksai.core.artifacts")
    workflow_writer = importlib.import_module("factory_app.workflows.AgentGenerator.tools.generate_and_download")
    app_writer = importlib.import_module("factory_app.workflows.AppGenerator.tools.generate_and_download")
    monkeypatch.setattr(artifacts, "get_artifact_store", lambda: store)
    context = {
        "run_build_binding": {
            "build_registry_id": "registry_smoke", "target_app_id": app_id,
            "build_id": "build_smoke", "phase": "genesis",
        },
        "app_bundle_acceptance_status": "passed",
    }
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"archive fixture")
    reviewed_workflows = await workflow_writer._register_workflow_bundle_artifact_version(
        app_id=app_id,
        chat_id="chat_agentgenerator",
        user_id="user_1",
        workflow_name="AgentGenerator",
        bundle_name="workflow_bundle", zip_path=archive, context_variables=context,
        workflow_integration_metadata={"workflows": []},
    )
    context["workflow_integration_metadata"] = workflow_integration_metadata_from_artifact(reviewed_workflows)
    check = app_validation.validate_workflow_integration_contract({}, context)
    assert check["passed"] and check["metadata"]["source_artifact_version_id"] == reviewed_workflows.id
    context["app_bundle_acceptance_result"] = {"workflow_integration": check}
    await app_writer._register_app_bundle_artifact_version(
        app_id=app_id,
        chat_id="chat_appgenerator",
        user_id="user_1",
        workflow_name="AppGenerator",
        bundle_name="bundle", zip_path=archive, context_variables=context,
    )

    workflow_call = next(call for call in store.create_calls if call["build_family"] == "workflow_bundle")
    app_call = next(call for call in store.create_calls if call["build_family"] == "app_bundle")
    workflow_bundle = store._versions[("workflow_bundle", "workflow_bundle")][0]

    assert workflow_call["source_workflow"] == "AgentGenerator"
    assert workflow_call["canonical_inputs_version"] == {
        "design_docs": design_docs.id,
        "subscription_contract": subscription_contract.id,
    }

    app_inputs = app_call["canonical_inputs_version"]
    assert app_call["source_workflow"] == "AppGenerator"
    assert app_inputs["design_docs"] == design_docs.id
    assert app_inputs["subscription_contract"] == subscription_contract.id
    assert app_inputs["theme_capture"] == theme_capture.id
    assert app_inputs["workflow_bundle"] == workflow_bundle.id
    assert "brand" not in app_inputs
    # The first build is a draft for review: it becomes current only through an authorized acceptance.
    assert app_call["lifecycle_status"] == ArtifactLifecycleStatus.DRAFT
    assert "acceptance" not in app_call["commit_metadata"]["metadata"]
    assert app_call["validation_status"] == ArtifactValidationStatus.PASSED


@pytest.mark.asyncio
async def test_offline_factory_artifact_lineage_smoke_hydrates_workflow_metadata(completed_validation_boundaries) -> None:
    from scripts.smoke_factory_artifact_lineage import (
        run_offline_factory_artifact_lineage_smoke,
    )

    result = await run_offline_factory_artifact_lineage_smoke()

    assert result["success"] is True, result["validation_errors"]
    assert result["sequence"]["workflow_steps"] == [
        ["ValueEngine"],
        ["ThemeCapture"],
        ["DesignDocs"],
        ["SubscriptionContractDesigner"],
        ["AgentGenerator"],
        ["AppGenerator"],
        ["AppMediaGenerator"],
        ["SecurityReadiness"],
    ]
    assert result["artifact_lineage"]["workflow_bundle_inputs"] == {
        "design_docs": result["artifact_lineage"]["design_docs_id"],
        "subscription_contract": result["artifact_lineage"]["subscription_contract_id"],
    }
    assert result["artifact_lineage"]["app_bundle_inputs"]["design_docs"] == result["artifact_lineage"]["design_docs_id"]
    assert (
        result["artifact_lineage"]["app_bundle_inputs"]["subscription_contract"]
        == result["artifact_lineage"]["subscription_contract_id"]
    )
    assert result["artifact_lineage"]["app_bundle_inputs"]["theme_capture"] == result["artifact_lineage"]["theme_capture_id"]
    assert result["artifact_lineage"]["app_bundle_inputs"]["workflow_bundle"] == result["artifact_lineage"]["workflow_bundle_id"]
    assert result["artifact_lineage"]["app_bundle_lifecycle_status"] == "draft"
    lineage = result["artifact_lineage"]
    workflow_archive = Path(lineage["workflow_archive_path"])
    app_archive = Path(lineage["app_archive_path"])
    assert workflow_archive != app_archive
    assert workflow_archive.name == f"{workflow_archive.stem}.zip"
    assert lineage["workflow_archive_unchanged"] is True
    assert hashlib.sha256(workflow_archive.read_bytes()).hexdigest() == lineage["workflow_archive_sha256"]
    assert lineage["mounted_workflow_roots"] == ["TicketBatchTriageWorkflow"]
    with zipfile.ZipFile(workflow_archive) as source:
        assert "TicketBatchTriageWorkflow/orchestrator.yaml" in source.namelist()
        assert not any(path.startswith("bundle/") for path in source.namelist())
    with zipfile.ZipFile(app_archive) as source:
        assert "bundle/app.json" in source.namelist()
        module = yaml.safe_load(source.read("bundle/modules/support_tickets/module.yaml"))
        create = next(action for action in module["actions"] if action["id"] == "create_ticket")
        assert create["output_schema"]["properties"]["item"]["properties"]["ticket_id"] == {"type": "string"}
    assert result["artifact_lineage"]["approved_compilation_bound"] is True
    assert result["appgenerator_acceptance"]["app_plan_outcome"] == "ready"
    assert "app_bundle" not in result["artifact_lineage"]["current_refs"]
    assert result["hydration"]["status"] == "hydrated"
    assert result["hydration"]["source"] == "workflow_bundle_artifact"
    assert result["workflow_integration_metadata"]["source_artifact_version_id"] == result["artifact_lineage"]["workflow_bundle_id"]
    assert "workflow_integration" in result["appgenerator_acceptance"]["validation_evidence"]["completed"]
    assert result["appgenerator_acceptance"]["task_batch_status"] == "completed"
    assert result["appgenerator_acceptance"]["accepted_task_ids"] == [
        "support_contract", "support_models", "support_pages", "support_persistence", "support_services",
    ]
    assert result["appgenerator_acceptance"]["failed_tasks"] == {}
    assert result["export_gate"]["allow_export"] is True
    assert result["runtime_loader"]["workflow_reaction_loaded"] is True
    assert result["app_validation_result"]["validation_status"] == "passed"
    smoke, build = completed_validation_boundaries
    smoke.assert_awaited_once()
    build.assert_awaited_once()


@pytest.mark.asyncio
async def test_offline_factory_artifact_lineage_smoke_uses_hydrated_primary_workflow_metadata(completed_validation_boundaries) -> None:
    from scripts.smoke_factory_artifact_lineage import (
        run_offline_factory_artifact_lineage_smoke,
    )

    result = await run_offline_factory_artifact_lineage_smoke(
        workflow_integration_metadata={
            "contract_version": "1.0",
            "bundle_name": "EscalationAutomation",
            "source": "test_custom_workflow_metadata",
            "workflows": [
                {
                    "workflow_name": "EscalationWorkflow",
                    "capability_id": "support-escalation-workflow",
                    "startup_mode": "BackendOnly",
                    "trigger_events": [
                        {
                            "event_type": "domain.support_ticket.escalation_requested",
                            "capability_id": "support-escalation-workflow",
                            "description": "Routes escalated support tickets.",
                        }
                    ],
                }
            ],
        }
    )

    assert result["success"] is True, result["validation_errors"]
    assert result["workflow_integration_metadata"]["source"] == "test_custom_workflow_metadata"
    assert (
        result["appgenerator_acceptance"]["fixture_workflow_integration"]["workflow_name"]
        == "EscalationWorkflow"
    )
    assert (
        result["appgenerator_acceptance"]["fixture_workflow_integration"]["capability_id"]
        == "support-escalation-workflow"
    )
    assert "support-escalation-workflow" in result["runtime_loader"]["reaction_capability_ids"]
    assert result["artifact_lineage"]["mounted_workflow_roots"] == ["EscalationWorkflow"]
    assert result["app_validation_result"]["validation_status"] == "passed"
    smoke, build = completed_validation_boundaries
    smoke.assert_awaited_once()
    build.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_lineage_forwards_the_complete_actual_archive_without_synthetic_replacement(monkeypatch, tmp_path):
    from scripts import smoke_factory_artifact_lineage as lineage

    metadata = lineage._workflow_integration_metadata()
    metadata["workflows"].append({"workflow_name": "RoutingWorkflow", "capability_id": "routing-workflow",
        "startup_mode": "AgentDriven", "trigger_events": []})
    archive = lineage._write_fixture_workflow_archive(metadata, tmp_path)
    registry = {"version": 3, "workflows": [{"id": row["workflow_name"], "startup_mode": row["startup_mode"]}
                                            for row in metadata["workflows"]]}
    with zipfile.ZipFile(archive, "a") as source:
        source.writestr("extended_orchestration/extension_registry.json", json.dumps(registry))
    with zipfile.ZipFile(archive) as source:
        for path in source.namelist():
            target = tmp_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read(path))
    original = archive.read_bytes()
    live_result = {"success": True, "pack_name": archive.stem, "bundle_root": str(tmp_path)}
    generator = AsyncMock(return_value=live_result)
    consumer = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(lineage, "run_live_agentgenerator_pack_smoke", generator)
    monkeypatch.setattr(lineage, "_run_real_store_factory_artifact_lineage_smoke", consumer)
    monkeypatch.setattr(lineage, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(lineage, "_write_fixture_workflow_archive", lambda *_: pytest.fail("Live output cannot be synthesized."))

    result = await lineage.run_live_real_store_factory_artifact_lineage_smoke()

    assert result["success"] is True
    forwarded = consumer.await_args.kwargs
    assert forwarded["workflow_archive"] == archive
    assert forwarded["workflow_registry"] == registry
    assert {row["workflow_name"] for row in forwarded["workflow_integration_metadata"]["workflows"]} == {
        "TicketBatchTriageWorkflow", "RoutingWorkflow"}
    assert archive.read_bytes() == original
    generator.assert_awaited_once()


def test_live_lineage_rejects_missing_actual_archive_instead_of_generating_one(tmp_path):
    from scripts import smoke_factory_artifact_lineage as lineage

    with pytest.raises(FileNotFoundError):
        lineage._live_workflow_archive({"pack_name": "MissingPack", "bundle_root": str(tmp_path)})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_offline_lineage_cannot_register_app_when_plan_review_is_not_ready(monkeypatch):
    from factory_app.workflows.AppGenerator.tools import generate_and_download
    from scripts import smoke_factory_artifact_lineage as lineage

    register = AsyncMock()
    monkeypatch.setattr(generate_and_download, "_register_app_bundle_artifact_version", register)
    monkeypatch.setattr(lineage, "review_app_build_plan", lambda **_: {"outcome": "needs_revision"})
    with pytest.raises(RuntimeError, match="Lineage fixture plan review failed"):
        await lineage.run_offline_factory_artifact_lineage_smoke()
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_offline_lineage_cannot_export_or_register_app_when_runtime_validation_is_unavailable(monkeypatch):
    from factory_app.workflows.AppGenerator.tools import generate_and_download
    from scripts.smoke_factory_artifact_lineage import run_offline_factory_artifact_lineage_smoke

    monkeypatch.setattr(app_runtime_smoke, "resolve_smoke_mongo_uri", lambda: None)
    build = AsyncMock(side_effect=AssertionError("Incomplete acceptance must not reach a build."))
    register = AsyncMock(side_effect=AssertionError("Incomplete acceptance must not register an app artifact."))
    monkeypatch.setattr(app_validation, "_run_sandbox_validation", build)
    monkeypatch.setattr(generate_and_download, "_register_app_bundle_artifact_version", register)

    result = await run_offline_factory_artifact_lineage_smoke()

    assert result["success"] is False
    assert result["export_gate"]["allow_export"] is False
    assert result["app_validation_result"]["validation_status"] == "pending"
    acceptance = result["appgenerator_acceptance"]
    assert acceptance["status"] == "pending"
    assert acceptance["validation_evidence"]["failed"] == []
    assert acceptance["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]
    assert "workflow_integration" in acceptance["validation_evidence"]["completed"]
    assert "snapshot_digest" not in acceptance
    build.assert_not_awaited()
    register.assert_not_awaited()


@pytest.mark.skipif(
    not _real_factory_lineage_smoke_enabled(),
    reason="Set RUN_REAL_FACTORY_ARTIFACT_LINEAGE_SMOKE=1 to run the Mongo-backed lineage smoke.",
)
def test_real_store_factory_artifact_lineage_smoke_hydrates_workflow_metadata() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "scripts/smoke_factory_artifact_lineage.py", "--real-store"],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    result = _load_subprocess_json_payload(completed.stdout)

    assert result["success"] is True, result["validation_errors"]
    assert result["mode"] == "real_store"
    assert result["artifact_lineage"]["workflow_bundle_inputs"] == {
        "design_docs": result["artifact_lineage"]["design_docs_id"],
        "subscription_contract": result["artifact_lineage"]["subscription_contract_id"],
    }
    assert result["artifact_lineage"]["app_bundle_inputs"]["workflow_bundle"] == result["artifact_lineage"]["workflow_bundle_id"]
    assert result["artifact_lineage"]["app_bundle_lifecycle_status"] == "draft"
    assert "app_bundle" not in result["artifact_lineage"]["current_refs"]
    assert result["hydration"]["status"] == "hydrated"
    assert result["hydration"]["source"] == "workflow_bundle_artifact"
    assert result["workflow_integration_metadata"]["source_artifact_version_id"] == result["artifact_lineage"]["workflow_bundle_id"]
    assert "workflow_integration" in result["appgenerator_acceptance"]["validation_evidence"]["completed"]
    assert result["export_gate"]["allow_export"] is True
    assert result["runtime_loader"]["workflow_reaction_loaded"] is True


@pytest.mark.skipif(
    not _live_real_factory_lineage_smoke_enabled(),
    reason=(
        "Set RUN_LIVE_REAL_FACTORY_ARTIFACT_LINEAGE_SMOKE=1 to run the live "
        "AgentGenerator plus Mongo-backed lineage smoke."
    ),
)
def test_live_real_store_factory_artifact_lineage_smoke_hydrates_live_workflow_metadata() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [
            sys.executable,
            "scripts/smoke_factory_artifact_lineage.py",
            "--real-store",
            "--live-agentgenerator",
            "--timeout-seconds",
            "600",
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=False,
        timeout=900,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    result = _load_subprocess_json_payload(completed.stdout)

    assert result["success"] is True, result["validation_errors"]
    assert result["mode"] == "live_real_store"
    assert result["live_agentgenerator"]["success"] is True
    assert result["live_agentgenerator"]["semantic_drift"]["valid"] is True
    assert int((result["live_agentgenerator"]["task_run_trace"] or {}).get("max_overlap") or 0) >= 2
    assert result["artifact_lineage"]["app_bundle_inputs"]["workflow_bundle"] == result["artifact_lineage"]["workflow_bundle_id"]
    assert result["artifact_lineage"]["app_bundle_lifecycle_status"] == "draft"
    assert "app_bundle" not in result["artifact_lineage"]["current_refs"]
    assert result["hydration"]["status"] == "hydrated"
    assert result["hydration"]["source"] == "workflow_bundle_artifact"
    assert result["workflow_integration_metadata"]["source"] == "live_agentgenerator_pack_smoke"
    assert "workflow_integration" in result["appgenerator_acceptance"]["validation_evidence"]["completed"]
    assert result["export_gate"]["allow_export"] is True
    assert result["runtime_loader"]["workflow_reaction_loaded"] is True
