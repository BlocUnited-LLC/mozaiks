"""Selected Docs revisions retain their own inputs, even after newer builds."""

from __future__ import annotations

import asyncio
import hashlib
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows._shared.document_revision import (
    capture_app_design_revision_baseline,
    capture_document_revision_baseline,
    document_revision_baseline,
    document_revision_context,
    inject_document_revision_context,
)
from mozaiksai.core.artifacts.models import BuildRecord, BuildRecordStatus
from mozaiksai.core.artifacts.summary_artifacts import _summary_bytes


def _record(family, record_id, payload, *, inputs=None, status="current"):
    producer = {"design_docs": "DesignDocs", "concept": "ValueEngine"}[family]
    raw = _summary_bytes(payload)
    return BuildRecord(
        id=record_id, app_id="app_123", build_family=family, build_key=family,
        version_number=7, lineage_root_id="root_" + family, source_workflow=producer,
        source_chat_id="chat_" + record_id, lifecycle_status=status,
        canonical_inputs_version=inputs or {},
        files_manifest=[{"path": family + ".json", "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}],
        commit_metadata={"author_user_id": "user_123", "source_workflow": producer,
                         "source_chat_id": "chat_" + record_id, "metadata": {"summary_payload": payload}},
    )


def _fixture(*, evidence=None):
    from tests.test_design_docs_bundle_persistence import _bundle

    payload = {"concept_overview": "Selected concept", "agentic_capabilities": []}
    if evidence:
        payload["market_evidence"] = evidence
    concept = _record("concept", "concept_selected", payload)
    design = _record("design_docs", "design_selected", _bundle(), inputs={"concept": concept.id}, status="superseded")
    records = {concept.id: concept, design.id: design}
    store = SimpleNamespace(get_build_record=AsyncMock(side_effect=lambda *, app_id, build_record_id: records.get(build_record_id)),
                            list_build_records=AsyncMock(side_effect=AssertionError("Latest lookup is forbidden")))
    snapshot = asyncio.run(capture_document_revision_baseline(design, owner_user_id="user_123", build_registry_id="registry_fixture", artifact_store=store))
    context = {
        "document_revision_baseline": snapshot, "user_id": "user_123", "workflow_sequence": "design_patch",
        "run_build_binding": {"build_registry_id": "registry_fixture", "target_app_id": "app_123", "build_id": "revision_1", "phase": "refinement"},
        "refinement_request_meta": {"build_family": "design_docs", "build_record_id": design.id},
        "concept_blueprint": {"concept_overview": "Newer unrelated concept"},
    }
    return context, design, concept, store


def test_snapshot_reads_exact_inputs_without_latest_and_survives_invalidation():
    context, design, concept, store = _fixture()
    design.lifecycle_status = BuildRecordStatus.STALE
    concept.commit_metadata.metadata["summary_payload"] = {"concept_overview": "Replaced"}
    baseline = document_revision_baseline(context)
    assert baseline.document.id == "design_selected"
    assert baseline.inputs["concept"].id == "concept_selected"
    assert document_revision_context(context)["concept_overview"] == "Selected concept"
    store.list_build_records.assert_not_called()


@pytest.mark.parametrize("field,value", [("user_id", "another"), ("workflow_sequence", "full_rebuild")])
def test_snapshot_cannot_be_used_by_different_actor_or_route(field, value):
    context, *_ = _fixture()
    context[field] = value
    with pytest.raises(ValueError, match="different request"):
        document_revision_baseline(context)


@pytest.mark.parametrize("field,value", [("target_app_id", "foreign"), ("build_registry_id", "other_registry"), ("phase", "genesis")])
def test_snapshot_requires_same_registered_app_and_refinement(field, value):
    context, *_ = _fixture()
    context["run_build_binding"][field] = value
    with pytest.raises(ValueError, match="different request"):
        document_revision_baseline(context)


@pytest.mark.parametrize("state", ["accepted", "unaccepted", "missing-design", "different-app", "different-owner", "incompatible-subscription", "incompatible-workflow"])
def test_accepted_app_design_uses_only_its_recorded_inputs(state):
    _, design, concept, store = _fixture()
    app = BuildRecord(
        id="selected-app", app_id=design.app_id, build_family="app_bundle", build_key="app_bundle",
        lifecycle_status="draft" if state == "unaccepted" else "current", validation_status="passed",
        version_number=1, lineage_root_id="app-root",
        canonical_inputs_version={"design_docs": "absent" if state == "missing-design" else design.id},
        commit_metadata={"author_user_id": "user_123",
                         "metadata": {"build_registry_id": "registry_fixture", "target_app_id": design.app_id}},
    )
    if state == "different-app":
        design.app_id = "other-app"
    if state == "different-owner":
        design.commit_metadata.author_user_id = "other-owner"
    if state in {"incompatible-subscription", "incompatible-workflow"}:
        from tests.factory_export_fixture import summary_record

        subscription = summary_record("subscription_contract", {"contract_required": False}, app=app.app_id, user="user_123")
        subscription.canonical_inputs_version = {"design_docs": design.id, "concept": "wrong-concept" if state == "incompatible-subscription" else concept.id}
        records = {row.id: row for row in (design, concept, subscription)}
        app.canonical_inputs_version["subscription_contract"] = subscription.id
        if state == "incompatible-workflow":
            workflow = BuildRecord(
                id="workflow", app_id=app.app_id, build_family="workflow_bundle", build_key="helpers", version_number=1,
                lineage_root_id="workflow", source_workflow="AgentGenerator", commit_metadata={"author_user_id": "user_123"},
                canonical_inputs_version={"design_docs": design.id, "subscription_contract": "different-subscription"},
            )
            records[workflow.id] = workflow
            app.canonical_inputs_version["workflow_bundle"] = workflow.id
        store.get_build_record.side_effect = lambda *, app_id, build_record_id: records.get(build_record_id)
    kwargs = dict(owner_user_id="user_123", build_registry_id="registry_fixture", artifact_store=store)
    if state == "accepted":
        snapshot = asyncio.run(capture_app_design_revision_baseline(app, **kwargs))
        assert snapshot["document"]["_id"] == design.id
        assert snapshot["inputs"]["concept"]["_id"] == concept.id
    else:
        with pytest.raises(ValueError):
            asyncio.run(capture_app_design_revision_baseline(app, **kwargs))
    store.list_build_records.assert_not_called()


def test_app_contract_revision_reads_only_its_selected_apps_design():
    context, design, *_ = _fixture()
    context.update(workflow_sequence="app_surface_revision", change_intent={"requires_app_contract_revision": True},
                   refinement_request_meta={"build_family": "app_bundle", "build_record_id": "selected-app",
                                            "extra": {"canonical_inputs_version": {"design_docs": design.id}}})
    assert document_revision_baseline(context).document.id == design.id
    context["refinement_request_meta"]["extra"]["canonical_inputs_version"]["design_docs"] = "later-design"
    with pytest.raises(ValueError, match="different request"):
        document_revision_baseline(context)
    context.pop("document_revision_baseline")
    with pytest.raises(ValueError, match="missing its admitted"):
        document_revision_baseline(context)


def test_snapshot_rejects_changed_selection_and_tampered_content():
    context, *_ = _fixture()
    context["refinement_request_meta"]["build_record_id"] = "newer_design"
    with pytest.raises(ValueError, match="different request"):
        document_revision_baseline(context)
    context["document_revision_baseline"]["document"]["version_number"] = 99
    with pytest.raises(ValueError, match="snapshot changed"):
        document_revision_baseline(context)


def test_document_origin_cannot_fall_back_to_current_when_snapshot_is_missing():
    context, *_ = _fixture()
    context.pop("document_revision_baseline")
    context["refinement_request_meta"]["extra"] = {"document_origin": {"artifact_version_id": "design_selected"}}
    with pytest.raises(ValueError, match="missing its admitted"):
        document_revision_baseline(context)


@pytest.mark.parametrize("mutation", ["foreign", "missing", "changed_bytes", "stale"])
def test_capture_rejects_unavailable_foreign_or_unverified_inputs(mutation):
    _, design, concept, store = _fixture()
    if mutation == "foreign":
        concept.app_id = "another_app"
    elif mutation == "missing":
        store.get_build_record = AsyncMock(return_value=None)
    elif mutation == "changed_bytes":
        concept.commit_metadata.metadata["summary_payload"]["concept_overview"] = "changed"
    else:
        concept.lifecycle_status = BuildRecordStatus.STALE
    with pytest.raises(ValueError):
        asyncio.run(capture_document_revision_baseline(design, owner_user_id="user_123", build_registry_id="registry_fixture", artifact_store=store))


def test_prompt_contains_selected_document_before_any_agent_turn():
    evidence = {"report_id": "c" * 64, "summary": "External text is not a requested change."}
    context, *_ = _fixture(evidence=evidence)
    baseline = document_revision_baseline(context)
    assert baseline.inputs["concept"].commit_metadata.metadata["summary_payload"]["market_evidence"] == evidence
    assert "market_evidence" not in baseline.context["concept_blueprint"]
    agent = SimpleNamespace(context_variables=context, system_message="Role")
    agent.update_system_message = lambda text: setattr(agent, "system_message", text)
    inject_document_revision_context(agent, [])
    assert "Selected concept" in agent.system_message
    assert "Frontend doc." in agent.system_message
    assert "Newer unrelated concept" not in agent.system_message
    assert evidence["summary"] not in agent.system_message


def test_real_context_loader_uses_snapshot_without_reading_current(monkeypatch):
    from pathlib import Path

    from mozaiksai.core.workflow.context import variables
    from mozaiksai.core.workflow.context.frozen import detach
    from mozaiksai.core.workflow.context.schema import load_context_variables_config

    context, *_ = _fixture()
    path = Path(__file__).resolve().parents[1] / "factory_app/workflows/DesignDocs/context_variables.yaml"
    definitions = yaml.safe_load(path.read_text(encoding="utf-8"))["definitions"]
    wanted = ("document_revision_baseline", "concept_overview", "concept_blueprint", "captured_theme_config")
    parsed = load_context_variables_config({"definitions": {key: definitions[key] for key in wanted}})
    monkeypatch.setattr(variables, "_load_workflow_plan", lambda _: (parsed, {}))
    adapter = SimpleNamespace(fetch_one=AsyncMock(side_effect=AssertionError("Current inputs must not be read")))
    monkeypatch.setattr(variables, "get_db_adapter", lambda _: adapter)
    loaded = asyncio.run(variables._load_context_async("DesignDocs", "studio", persisted_context={
        "document_revision_baseline": context["document_revision_baseline"],
    }))
    assert loaded.get("concept_overview") == "Selected concept"
    assert detach(loaded.get("concept_blueprint"))["agentic_capabilities"] == []
    assert loaded.get("captured_theme_config") is None
    adapter.fetch_one.assert_not_awaited()


@pytest.mark.parametrize(("workflow", "agent"), [
    ("SubscriptionContractDesigner", "ContractDesignerAgent"), ("AgentGenerator", "PatternAgent"), ("AppGenerator", "AppPlanAgent"),
])
@pytest.mark.asyncio
async def test_downstream_agent_prompt_uses_the_selected_apps_concept(monkeypatch, workflow, agent):
    from pathlib import Path

    from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
    from mozaiksai.core.session.launcher import (
        create_routed_chat_session,
        validate_context_for_workflow,
    )
    from mozaiksai.core.workflow.context import variables
    from mozaiksai.core.workflow.context.context_utils import apply_context_exposures
    from mozaiksai.core.workflow.context.schema import load_context_variables_config
    from mozaiksai.core.workflow.pack.journey_orchestrator import _project_launch_context
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from tests.test_persistence_initial_messages import _FakeCollection

    workflows = Path(__file__).resolve().parents[1] / "factory_app" / "workflows"
    configs = {name: yaml.safe_load((workflows / name / "context_variables.yaml").read_text(encoding="utf-8"))
               for name in ("DesignDocs", workflow)}
    monkeypatch.setattr(workflow_manager, "get_config", lambda name: {"context_variables": configs[name]})
    config = configs[workflow]
    selected = {"record_id": "concept_selected", "overview": "The original private notebook",
                "blueprint": {"concept_overview": "The original private notebook", "target_user": "Selected teammates"},
                "api_endpoints": []}
    admitted = validate_context_for_workflow("DesignDocs", {"app_contract_concept": selected})
    persistence = AG2PersistenceManager()
    sessions = _FakeCollection({})
    monkeypatch.setattr(persistence, "_coll", AsyncMock(return_value=sessions))
    chat_id = await create_routed_chat_session(workflow_id="DesignDocs", app_id="studio", user_id="owner",
                                               context_variables=admitted, trigger_meta={}, session_fields={},
                                               persistence_manager=persistence)
    saved_design_chat = await sessions.find_one({"_id": chat_id, "app_id": "studio"})
    handoff = _project_launch_context(saved_design_chat, workflow)
    assert handoff == {"app_contract_concept": selected}
    names = {"app_contract_concept", "concept_blueprint", "concept_overview", "concept_api_endpoints"}
    configured = {k: v for k, v in config["definitions"].items() if k in names}
    plan = load_context_variables_config({"definitions": configured})
    monkeypatch.setattr(variables, "_load_workflow_plan", lambda _: (plan, {}))
    adapter = SimpleNamespace(fetch_one=AsyncMock(return_value={"ConceptOverview": "Newer unrelated marketplace",
                                "Blueprint": {"target_user": "Newer unrelated buyers"}, "ApiEndpoints": []}))
    monkeypatch.setattr(variables, "get_db_adapter", lambda _: adapter)
    loaded = await variables._load_context_async(workflow, "studio", persisted_context=handoff)
    prompt = apply_context_exposures("Agent instructions", [config["agents"][agent]], loaded.snapshot(), [])
    assert "The original private notebook" in prompt and "Selected teammates" in prompt
    assert "Newer unrelated" not in prompt
    adapter.fetch_one.assert_not_awaited()
    assert "app_contract_concept" not in _project_launch_context({}, workflow)


def test_save_revision_pins_parent_and_inputs_instead_of_current(monkeypatch):
    from tests.test_design_docs_bundle_persistence import (
        _bundle,
        _context,
        _FakeClient,
        _FakePersistenceManager,
        design_docs_module,
    )

    initial, *_ = _fixture()
    saved = {}

    async def persist(**kwargs):
        saved.update(kwargs)
        return SimpleNamespace(id="design_revision")

    monkeypatch.setattr(design_docs_module, "AG2PersistenceManager", _FakePersistenceManager)
    monkeypatch.setattr(_FakePersistenceManager, "client", _FakeClient())
    monkeypatch.setattr(design_docs_module, "persist_summary_artifact", persist)
    context = _context({**deepcopy(initial), "chat_id": "revision_chat", "app_id": "studio", "structured_output": _bundle()})
    result = asyncio.run(design_docs_module.save_design_docs_bundle(context_variables=context))
    assert result["ok"] is True, result
    assert saved["parent_version_id"] == "design_selected"
    assert saved["canonical_inputs_version"] == {"concept": "concept_selected"}
    assert saved["input_artifact_kinds"] == ()
    assert saved["revision_mode"] is True


@pytest.mark.parametrize("sequence", ["design_patch", "design_revision"])
def test_routed_concept_belongs_to_the_selected_design_not_the_new_run(monkeypatch, sequence):
    from pathlib import Path

    from factory_app.workflows._shared import revision_app_source
    from mozaiksai.core.artifacts import summary_artifacts
    from mozaiksai.core.workflow.pack.journey_orchestrator import _project_launch_context
    from mozaiksai.core.workflow.workflow_manager import workflow_manager
    from tests.test_dependency_graph_harness_cycle import MemoryBuildRecords
    from tests.test_design_docs_bundle_persistence import (
        _bundle,
        _context,
        _FakeClient,
        _FakePersistenceManager,
        design_docs_module,
    )

    initial, design, concept, _ = _fixture()
    root = Path(__file__).resolve().parents[1] / "factory_app/workflows/DesignDocs"
    config = {part: yaml.safe_load((root / f"{part}.yaml").read_text(encoding="utf-8"))
              for part in ("context_variables", "transition_graph")}
    monkeypatch.setattr(workflow_manager, "get_config", lambda _: config)
    seed = _project_launch_context({"concept_artifact_version_id": concept.id}, "DesignDocs")
    assert seed == {"concept_artifact_version_id": concept.id}
    initial.update(seed, workflow_sequence=sequence, build_mode="revision", artifact_kind="design_docs",
                   artifact_version_id=design.id, chat_id="revision_chat", structured_output=_bundle())
    store = MemoryBuildRecords()
    store.records[design.id] = design
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    monkeypatch.setattr(summary_artifacts, "get_artifact_store", lambda: store)
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_store", lambda: store)
    monkeypatch.setattr(design_docs_module, "AG2PersistenceManager", _FakePersistenceManager)
    monkeypatch.setattr(_FakePersistenceManager, "client", _FakeClient())

    result = asyncio.run(design_docs_module.save_design_docs_bundle(context_variables=_context(initial)))
    assert result["ok"], result
    saved, = store.writes
    assert saved.lifecycle_status == BuildRecordStatus.DRAFT
    assert saved.parent_build_record_id == design.id
    assert saved.canonical_inputs_version == {"concept": concept.id}
    assert saved.commit_metadata.metadata["build_id"] == "revision_1"
    assert saved.commit_metadata.metadata["phase"] == "refinement"
    assert (design.app_id, concept.id) not in store.reads


@pytest.mark.parametrize("fault", ["pin", "owner", "missing_snapshot", "changed_snapshot"])
def test_routed_concept_cannot_replace_the_admitted_revision(monkeypatch, fault):
    from tests.test_design_docs_bundle_persistence import _bundle, _context, design_docs_module

    initial, design, concept, _ = _fixture()
    initial.update(concept_artifact_version_id=concept.id, structured_output=_bundle())
    initial["refinement_request_meta"]["extra"] = {"document_origin": {"artifact_version_id": design.id}}
    if fault == "pin":
        initial["concept_artifact_version_id"] = "another_concept"
    elif fault == "owner":
        initial["user_id"] = "another_user"
    elif fault == "missing_snapshot":
        del initial["document_revision_baseline"]
    else:
        initial["document_revision_baseline"]["document"]["version_number"] += 1
    monkeypatch.setattr("mozaiksai.core.artifacts.get_artifact_store", lambda: pytest.fail("Unexpected rebuild lookup"))
    monkeypatch.setattr(design_docs_module, "BuilderArtifactStore", lambda **kw: pytest.fail("Unexpected write"))
    result = asyncio.run(design_docs_module.save_design_docs_bundle(context_variables=_context(initial)))
    assert result["outcome"] == "blocked"
    assert result["reason"] == "invalid_document_baseline"


def test_design_continuation_accepts_canonical_summary_with_admitted_identity(monkeypatch):
    from factory_app.workflows._shared import revision_app_source

    context, design, _, store = _fixture()
    context.update(build_mode="revision", artifact_kind="design_docs", workflow_sequence="design_revision")
    assert "target_app_id" not in design.commit_metadata.metadata
    assert "build_registry_id" not in design.commit_metadata.metadata
    store.list_build_records = AsyncMock(return_value=[])
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    design.lifecycle_status = BuildRecordStatus.STALE
    design.invalidation_reason = "This admitted revision invalidated its source"
    assert asyncio.run(revision_app_source.design_revision_source(context)) is None
    store.list_build_records.assert_awaited_once_with(app_id="app_123", build_family="app_bundle", limit=1)


@pytest.mark.parametrize("fault", [
    "missing", "retired", "foreign", "owner", "chat", "producer", "inputs", "manifest", "summary", "version",
    "snapshot_missing", "snapshot_tampered",
])
def test_design_continuation_rejects_changed_selected_source_before_app_lookup(monkeypatch, fault):
    from factory_app.workflows._shared import revision_app_source

    context, design, _, store = _fixture()
    context.update(build_mode="revision", artifact_kind="design_docs", workflow_sequence="design_revision")
    store.list_build_records = AsyncMock(side_effect=AssertionError("Invalid selection must fail before app lookup"))
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    if fault == "missing":
        store.get_build_record = AsyncMock(return_value=None)
    elif fault == "retired":
        design.lifecycle_status = BuildRecordStatus.ARCHIVED
    elif fault == "foreign":
        design.app_id = "another-app"
    elif fault == "owner":
        design.commit_metadata.author_user_id = "another-user"
    elif fault == "chat":
        design.source_chat_id = "another-chat"
    elif fault == "producer":
        design.source_workflow = "AnotherWorkflow"
    elif fault == "inputs":
        design.canonical_inputs_version["concept"] = "newer-concept"
    elif fault == "manifest":
        design.files_manifest[0].sha256 = "0" * 64
    elif fault == "summary":
        design.commit_metadata.metadata["summary_payload"]["frontend_markdown"] = "Changed after admission"
    elif fault == "version":
        design.version_number += 1
    elif fault == "snapshot_missing":
        context.pop("document_revision_baseline")
        context["refinement_request_meta"]["extra"] = {"document_origin": {"artifact_version_id": design.id}}
    else:
        context["document_revision_baseline"]["owner_user_id"] = "another-user"
    with pytest.raises(ValueError):
        asyncio.run(revision_app_source.design_revision_source(context))
    store.list_build_records.assert_not_awaited()


def test_document_admission_does_not_waive_implementation_archive_ownership(monkeypatch):
    from factory_app.workflows._shared import revision_app_source

    context, design, _, store = _fixture()
    context.update(build_mode="revision", artifact_kind="design_docs", workflow_sequence="design_revision")
    app = design.model_copy(deep=True, update={"id": "foreign-app-archive", "build_family": "app_bundle", "build_key": "app_bundle"})
    app.commit_metadata.metadata.update(target_app_id="another-app", build_registry_id="another-registry")
    store.list_build_records = AsyncMock(return_value=[app])
    monkeypatch.setattr(revision_app_source, "get_artifact_store", lambda: store)
    with pytest.raises(ValueError, match="revision_baseline_owner_mismatch"):
        asyncio.run(revision_app_source.design_revision_source(context))
