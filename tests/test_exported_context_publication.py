from __future__ import annotations

import hashlib
import json
import zipfile

import pytest

from factory_app.workflows._shared.context_graph.export_context import (
    app_bundle_context_sources,
    publish_workflow_bundle_context,
)
from factory_app.workflows.AppGenerator.tools.generate_and_download import (
    _register_greenfield_app_context_for_bundle,
)
from mozaiksai.control_plane.app_context import (
    get_current_app_context_graph,
    get_current_source_context_bundle,
)
from mozaiksai.core.app_context.indexer import index_file_map, merge_app_context_indexes
from mozaiksai.core.app_context.models import GraphEdgeType, GraphNodeType
from mozaiksai.core.app_context.store import get_app_context_version
from mozaiksai.core.artifacts.models import BuildRecord, BuildRecordStatus
from tests import test_workflow_bundle_context_topology as archive_fixture
from tests.test_greenfield_app_context_registration import _MemoryBuildRecordStore


@pytest.fixture
def exports(tmp_path):
    workflow, path = archive_fixture.workflow_record.__wrapped__(tmp_path)
    workflow.lifecycle_status = BuildRecordStatus.SUPERSEDED
    workflow.commit_metadata.author_user_id = "owner"
    workflow.commit_metadata.source_workflow = workflow.source_workflow
    workflow.commit_metadata.source_chat_id = workflow.source_chat_id
    workflow.commit_metadata.metadata.update(build_registry_id="registry", target_app_id=workflow.app_id,
                                            build_id="prior-build", phase="genesis")
    registry = workflow.commit_metadata.metadata["workflow_registry"]
    registry["workflows"][1]["inputs"] = [{"name": "review_source", "workflow": "Draft",
        "source": {"kind": "context", "context_key": "draft_text"}}]
    content = json.dumps(registry, sort_keys=True, indent=2) + "\n"
    with zipfile.ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    files["extended_orchestration/extension_registry.json"] = content.encode()
    files["Review/orchestrator.yaml"] = b"""workflow_name: Review
triggers:
  - type: event
    event: domain.orders.created
    capability_id: review-order
"""
    with zipfile.ZipFile(path, "w") as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
    workflow.commit_metadata.metadata["workflow_registry_sha256"] = hashlib.sha256(content.encode()).hexdigest()
    archive_fixture.refresh_manifest(workflow, path)

    app_path = tmp_path / "Demo.zip"
    with zipfile.ZipFile(app_path, "w") as archive:
        archive.writestr("Demo/app.json", '{"appId":"target-app","name":"Demo"}')
        archive.writestr("Demo/ui/pages/Home.jsx", "export default function Home(){return <p>Demo</p>}")
        archive.writestr("Demo/modules/orders/contracts/reactions.yaml", """reactions:
  - event_type: domain.orders.created
    target:
      kind: capability
      capability_id: review-order
""")
    raw = app_path.read_bytes()
    app = BuildRecord(id="app-build-2", app_id=workflow.app_id, build_family="app_bundle", build_key="app_bundle",
        version_number=2, lineage_root_id="app-build-1", canonical_inputs_version={"workflow_bundle": workflow.id},
        source_workflow="AppGenerator", source_chat_id="app-chat", commit_metadata={"author_user_id": "owner",
            "source_workflow": "AppGenerator", "source_chat_id": "app-chat", "metadata": {
                "artifact_path": str(app_path), "bundle_name": "Demo", "build_registry_id": "registry",
                "target_app_id": workflow.app_id, "build_id": "new-build", "phase": "refinement"}},
        files_manifest=[{"path": "Demo/Demo.zip", "sha256": hashlib.sha256(raw).hexdigest(),
                         "size_bytes": len(raw), "content_type": "application/zip"}])
    store = _MemoryBuildRecordStore()
    store.versions.update({app.id: app, workflow.id: workflow})
    return app, workflow, store


@pytest.mark.asyncio
@pytest.mark.parametrize("lifecycle", [BuildRecordStatus.SUPERSEDED, BuildRecordStatus.STALE])
async def test_actual_app_save_registration_persists_and_reads_exact_historical_workflow_topology(exports, lifecycle):
    app, workflow, store = exports
    workflow.lifecycle_status = lifecycle
    registered = await _register_greenfield_app_context_for_bundle(app_bundle_artifact=app, artifact_store=store,
        files_manifest=[entry.model_dump() for entry in app.files_manifest], workflow_name="AppGenerator",
        chat_id="app-chat", context_variables=None, raise_on_contract_error=True)
    refs = registered.context_version.artifact_refs
    assert {(ref.artifact_kind, ref.artifact_version_id) for ref in refs} >= {
        ("app_bundle", app.id), ("workflow_bundle", workflow.id)}
    assert {ref.metadata["artifact_version_id"] for ref in registered.context_version.source_refs} == {app.id, workflow.id}
    loaded = await get_current_app_context_graph(app_id=app.app_id, artifact_store=store)
    assert loaded.graph is not None
    graph = loaded.graph
    assert {node.label for node in graph.nodes if node.node_type == GraphNodeType.WORKFLOW} == {"Draft", "Review"}
    dependencies = [edge for edge in graph.edges if edge.metadata.get("relationship") == "workflow_dependency"]
    assert len(dependencies) == 1 and dependencies[0].artifact_version_id == workflow.id
    assert dependencies[0].metadata["input_bindings"] == [{"name": "review_source", "kind": "context", "context_key": "draft_text"}]
    assert any(edge.metadata.get("relationship") == "workflow_sequence_member" and edge.artifact_version_id == workflow.id
               for edge in graph.edges)
    files = {node.metadata["path"]: node for node in graph.nodes if node.node_type == GraphNodeType.FILE}
    assert files["app.json"].artifact_version_id == app.id
    assert files["workflows/extended_orchestration/extension_registry.json"].artifact_version_id == workflow.id
    reaction = files["modules/orders/contracts/reactions.yaml"]
    target = files["workflows/Review/orchestrator.yaml"]
    reference = next(edge for edge in graph.edges if edge.edge_type == GraphEdgeType.REFERENCES
                     and edge.source_node_id == reaction.node_id and edge.target_node_id == target.node_id)
    assert reference.artifact_version_id == app.id and reference.source_ref_id == reaction.source_ref_id
    assert target.artifact_version_id == workflow.id and target.source_ref_id != reaction.source_ref_id
    assert not any(edge.edge_type == GraphEdgeType.CONTAINS and edge.source_node_id == f"artifact:{app.id}"
                   and edge.target_node_id == target.node_id for edge in graph.edges)
    corpus = await get_current_source_context_bundle(app_id=app.app_id, artifact_store=store)
    assert corpus.bundle is not None
    assert {ref.metadata["artifact_version_id"] for ref in corpus.bundle.source_refs} == {app.id, workflow.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "foreign_app", "owner", "registry", "target", "digest"])
async def test_unknown_or_foreign_workflow_pin_never_publishes_current_graph(exports, damage):
    app, workflow, store = exports
    if damage == "missing":
        app.canonical_inputs_version["workflow_bundle"] = "not-saved"
    elif damage == "foreign_app":
        workflow.app_id = "another-app"
    elif damage == "owner":
        workflow.commit_metadata.author_user_id = "another-owner"
    elif damage in {"registry", "target"}:
        workflow.commit_metadata.metadata[{"registry": "build_registry_id", "target": "target_app_id"}[damage]] = "other"
    else:
        workflow.files_manifest[0].sha256 = "a" * 64
    with pytest.raises(ValueError):
        await _register_greenfield_app_context_for_bundle(app_bundle_artifact=app, artifact_store=store,
            files_manifest=[], workflow_name="AppGenerator", chat_id="app-chat", context_variables=None)
    assert store.create_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["app", "workflow"])
@pytest.mark.parametrize("field,value", [("build_id", None), ("build_id", 42), ("build_id", "bad/build"),
                                         ("phase", None), ("phase", 42), ("phase", "unknown")])
async def test_both_export_sources_require_complete_typed_build_bindings(exports, source, field, value):
    app, workflow, store = exports
    record = app if source == "app" else workflow
    if value is None:
        record.commit_metadata.metadata.pop(field)
    else:
        record.commit_metadata.metadata[field] = value
    with pytest.raises(ValueError):
        await app_bundle_context_sources(app, store)
    assert store.create_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("source_workflow", "OtherProducer"), ("source_chat_id", None),
                                        ("commit_workflow", "OtherProducer"), ("commit_chat", "other-chat")])
async def test_app_export_requires_matching_generator_provenance(exports, field, value):
    app, _workflow, store = exports
    if field.startswith("commit_"):
        setattr(app.commit_metadata, {"commit_workflow": "source_workflow", "commit_chat": "source_chat_id"}[field], value)
    else:
        setattr(app, field, value)
    with pytest.raises(ValueError):
        await app_bundle_context_sources(app, store)
    assert store.create_calls == []


@pytest.mark.asyncio
async def test_workflow_export_is_named_partial_context_without_current_or_app_bundle_claim(exports):
    app, workflow, store = exports
    result = await publish_workflow_bundle_context(workflow, store)
    context = await get_app_context_version(app_id=app.app_id, artifact_version_id=result.app_context_artifact_version_id,
                                          artifact_store=store)
    assert context.mode.value == "hybrid" and context.context_version_id == f"workflow_context_{workflow.id}"
    assert "app_bundle" not in {ref.artifact_kind for ref in context.artifact_refs}
    assert not any(record.lifecycle_status == "current" for record in store.versions.values()
                   if record.build_family == "app_context_version")
    graph_record = store.versions[result.graph_artifact_version_id]
    graph = graph_record.commit_metadata.metadata["summary_payload"]
    assert any(edge["metadata"].get("relationship") == "workflow_sequence_member" for edge in graph["edges"])


def test_index_composition_rejects_foreign_app_and_path_collision():
    primary = index_file_map(app_id="app", artifact_version_id="app-1", file_map={"app.json": "{}"})
    foreign = index_file_map(app_id="other", artifact_version_id="workflow-1", file_map={"workflows/A/agents.yaml": "agents: []"})
    overlap = index_file_map(app_id="app", artifact_version_id="app-2", file_map={"app.json": "{}"})
    for index in (foreign, overlap):
        with pytest.raises(ValueError):
            merge_app_context_indexes(primary, [index])


def test_index_composition_preserves_legacy_directory_owner_and_contains_provenance():
    primary = index_file_map(app_id="app", artifact_version_id="app-1", file_map={
        "app.json": "{}", "modules/orders/module.yaml": "module_id: orders\nactions: []"})
    addition = index_file_map(app_id="app", artifact_version_id="workflow-1", artifact_kind="workflow_bundle",
        file_map={"workflows/Review/orchestrator.yaml": "workflow_name: Review"})
    graph = merge_app_context_indexes(primary, [addition]).app_context_graph
    owner = next(node for node in graph.nodes if node.node_type == GraphNodeType.WORKFLOW)
    assert owner.artifact_version_id == addition.artifact_version_id
    assert owner.source_ref_id == addition.source_ref.source_ref_id
    owned_edges = [edge for edge in graph.edges if edge.edge_type == GraphEdgeType.CONTAINS
                   and edge.source_node_id == owner.node_id]
    assert owned_edges
    assert all(edge.artifact_version_id == addition.artifact_version_id
               and edge.source_ref_id == addition.source_ref.source_ref_id for edge in owned_edges)


def test_index_composition_fails_when_combined_sources_exceed_canonical_scan_budget():
    first = index_file_map(app_id="app", artifact_version_id="one",
                          file_map={f"config/a{i}.json": "{}" for i in range(300)})
    second = index_file_map(app_id="app", artifact_version_id="two",
                           file_map={f"config/b{i}.json": "{}" for i in range(301)})
    with pytest.raises(ValueError, match="limits"):
        merge_app_context_indexes(first, [second])


@pytest.mark.asyncio
async def test_approved_empty_workflow_partition_keeps_pin_without_phantom_workflow_graph(exports):
    app, workflow, store = exports
    workflow.files_manifest = []
    workflow.commit_metadata.metadata.update(workflow_registry=None, workflow_registry_sha256=None,
        workflow_integration_metadata={"workflows": [], "primary_workflow": None},
        workflow_plan_review={"status": "approved"})
    index, refs = await app_bundle_context_sources(app, store)
    assert not any(node.node_type == GraphNodeType.WORKFLOW for node in index.app_context_graph.nodes)
    assert refs[0].artifact_version_id == workflow.id and refs[0].source_ref_id is None
    assert await publish_workflow_bundle_context(workflow, store) is None
