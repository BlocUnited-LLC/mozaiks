from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mozaiksai.core.app_context.context_graph import build_context_graph_from_file_map
from mozaiksai.core.app_context.indexer import index_file_map
from mozaiksai.core.app_context.models import GraphEdgeType, GraphNodeType

REGISTRY_PATH = "workflows/extended_orchestration/extension_registry.json"
FACTORY_REGISTRY_PATH = f"factory_app/{REGISTRY_PATH}"
INDEXED_AT = datetime(2026, 11, 30, tzinfo=UTC)


def registry():
    return {
        "version": 3,
        "workflows": [
            {"id": "Draft"},
            {"id": "Review", "dependencies": [{"id": "Draft", "scope": "user", "gating": "required"}]},
            {"id": "Assets", "dependencies": [{"id": "Draft", "gating": "optional"}]},
        ],
        "artifact_dependency_graph": {"design_docs": [], "app_bundle": ["design_docs"]},
        "transitions": [{
            "id": "choose", "transition_type": "user_choice",
            "ui": {"component": "ReviewChoice"},
            "options": [{"id": "continue", "route_to": "Review"}],
        }],
        "workflow_sequences": [{"id": "build", "steps": [
            {"workflows": ["Draft"]},
            {"workflows": ["Review", "Assets"]},
            {"transition": "choose"},
            {"transition": "choose"},
        ]}],
    }


def build(document, *, extra_files=None, path=REGISTRY_PATH):
    return build_context_graph_from_file_map(
        app_id="app_1", artifact_version_id="build_1", artifact_kind="workflow_bundle",
        file_map={path: json.dumps(document), **(extra_files or {})}, indexed_at=INDEXED_AT,
    )


def node(graph, role, label):
    return next(item for item in graph.nodes if item.label == label and item.metadata.get("contract_role") == role)


def test_registry_projects_prerequisites_parallel_membership_and_family_dependencies():
    graph = build(registry(), extra_files={"workflows/Review/agents.yaml": "agents:\n  - name: Reviewer\n"})
    workflows = {item.label: item for item in graph.nodes if item.node_type == GraphNodeType.WORKFLOW}
    assert set(workflows) == {"Draft", "Review", "Assets"}
    assert workflows["Review"].metadata["workflow_id"] == "Review"
    assert any(edge.source_node_id == workflows["Review"].node_id
               and edge.edge_type == GraphEdgeType.DECLARES
               and next(item for item in graph.nodes if item.node_id == edge.target_node_id).label == "Reviewer"
               for edge in graph.edges)

    dependencies = [edge for edge in graph.edges if edge.metadata.get("relationship") == "workflow_dependency"]
    assert {(edge.source_node_id, edge.target_node_id, edge.metadata["gating"], edge.metadata["scope"])
            for edge in dependencies} == {
        (workflows["Review"].node_id, workflows["Draft"].node_id, "required", "user"),
        (workflows["Assets"].node_id, workflows["Draft"].node_id, "optional", "app"),
    }
    assert not any(edge.source_node_id == workflows["Assets"].node_id
                   and edge.target_node_id == workflows["Review"].node_id for edge in dependencies)

    sequence = node(graph, "workflow_sequence", "build")
    memberships = {edge.target_node_id: edge.metadata["step_indices"] for edge in graph.edges
                   if edge.source_node_id == sequence.node_id and edge.edge_type == GraphEdgeType.CONTAINS}
    assert memberships[workflows["Draft"].node_id] == [0]
    assert memberships[workflows["Review"].node_id] == memberships[workflows["Assets"].node_id] == [1]
    assert memberships[node(graph, "workflow_transition", "choose").node_id] == [2, 3]
    assert sequence.metadata["step_count"] == 4

    bundle = node(graph, "artifact_family", "app_bundle")
    docs = node(graph, "artifact_family", "design_docs")
    assert any(edge.source_node_id == bundle.node_id and edge.target_node_id == docs.node_id
               and edge.edge_type == GraphEdgeType.DEPENDS_ON
               and edge.metadata["relationship"] == "artifact_family_dependency" for edge in graph.edges)
    assert "artifact_version_id" not in bundle.metadata  # A family is not an observed build version.


def test_registry_projection_is_snapshot_backed_deterministic_and_preserves_canonical_ids():
    document = registry()
    document["workflows"] += [{"id": "draft"}, {"id": "Draft-Review"}, {"id": "Draft_Review"}]
    first, second = build(document), build(copy.deepcopy(document))
    workflows = [item for item in first.nodes if item.node_type == GraphNodeType.WORKFLOW]
    assert len({item.node_id for item in workflows}) == 6
    assert first.model_dump() == second.model_dump()
    registry_file = node(first, "workflow_registry", REGISTRY_PATH)
    assert registry_file.metadata["registry_projection_status"] == "ready"
    projected = [edge for edge in first.edges if "registry_checksum" in edge.metadata]
    assert projected
    assert all(edge.artifact_version_id == "build_1" and edge.source_ref_id for edge in projected)
    assert all(edge.metadata["registry_checksum"] == registry_file.checksum for edge in projected)
    assert not any(item.label == "extended_orchestration" for item in first.nodes)


def test_declared_input_bindings_enrich_the_existing_dependency_without_copying_output_values():
    document = registry()
    document["workflows"][1]["inputs"] = [{
        "name": "draft", "workflow": "Draft", "source": {
            "kind": "artifact", "context_key": "artifact_version_id",
            "artifact_family": "design_docs", "artifact_key": "design_docs",
        },
    }]
    graph = build(document)
    edges = [edge for edge in graph.edges if edge.metadata.get("relationship") == "workflow_dependency"]
    edge = next(edge for edge in edges if edge.metadata["gating"] == "required")
    assert edge.metadata["input_bindings"] == [{
        "name": "draft", "kind": "artifact", "context_key": "artifact_version_id",
        "artifact_family": "design_docs", "artifact_key": "design_docs",
    }]
    assert len(edges) == 2
    assert "value" not in edge.metadata["input_bindings"][0]


@pytest.mark.parametrize("mutation", [
    lambda document: document["workflows"][1].update(dependencies=["Missing"]),
    lambda document: document["workflow_sequences"][0]["steps"].append({"workflows": ["Missing"]}),
    lambda document: document["artifact_dependency_graph"].update(app_bundle=["missing_family"]),
    lambda document: document["workflows"].append({"id": "Draft"}),
])
def test_unknown_or_duplicate_registry_refs_produce_no_topology(mutation):
    document = registry()
    mutation(document)
    graph = build(document)
    registry_file = node(graph, "workflow_registry", REGISTRY_PATH)
    assert registry_file.metadata["registry_projection_status"] == "invalid"
    assert registry_file.metadata["parse_status"] == "failed"
    assert not any(item.node_type == GraphNodeType.WORKFLOW for item in graph.nodes)
    assert not any(edge.edge_type == GraphEdgeType.DEPENDS_ON for edge in graph.edges)


@pytest.mark.parametrize("content", ["{", "[]", '{"version":99}'])
def test_malformed_registry_is_visible_in_existing_index_health(content):
    indexed = index_file_map(app_id="app_1", artifact_version_id="build_1", file_map={REGISTRY_PATH: content})
    assert indexed.scan_health["parse_coverage"]["failed"] == 1
    assert "context_graph_source_parse_incomplete" in indexed.health_report["warnings"]
    assert not any(item.node_type == GraphNodeType.WORKFLOW for item in indexed.app_context_graph.nodes)


def test_overlay_requires_snapshot_default_and_uses_canonical_merge_semantics():
    overlay = {"version": 3, "extends": "mozaiks.default_workflow_registry",
               "workflows": [{"id": "Review", "remove": True}, {"id": "Campaign"}],
               "workflow_sequences": [{"id": "build", "remove": True}]}
    detached = build(overlay)
    registry_file = node(detached, "workflow_registry", REGISTRY_PATH)
    assert registry_file.metadata["registry_projection_status"] == "unresolved"
    assert registry_file.metadata["registry_projection_reason"] == "default_registry_not_in_snapshot"
    assert registry_file.metadata["parse_status"] == "partial"
    assert not any(item.node_type == GraphNodeType.WORKFLOW for item in detached.nodes)

    base = registry()
    base["transitions"] = []
    graph = build(overlay, extra_files={FACTORY_REGISTRY_PATH: json.dumps(base)})
    assert {item.label for item in graph.nodes if item.node_type == GraphNodeType.WORKFLOW} == {"Draft", "Assets", "Campaign"}
    assert not any(item.metadata.get("contract_role") == "workflow_sequence" for item in graph.nodes)
    campaign = next(item for item in graph.nodes if item.label == "Campaign")
    assert campaign.metadata["default_registry_source_path"] == FACTORY_REGISTRY_PATH
    assert campaign.metadata["default_registry_checksum"]


def test_factory_registry_dogfoods_workflow_and_artifact_topology():
    factory_path = Path(__file__).resolve().parents[1] / FACTORY_REGISTRY_PATH
    document = json.loads(factory_path.read_text(encoding="utf-8"))
    graph = build(document, path=FACTORY_REGISTRY_PATH)
    assert {item.label for item in graph.nodes if item.node_type == GraphNodeType.WORKFLOW} == {
        entry["id"] for entry in document["workflows"]
    }
    assert {item.label for item in graph.nodes if item.metadata.get("contract_role") == "workflow_sequence"} == {
        sequence["id"] for sequence in document["workflow_sequences"]
    }
    assert any(edge.metadata.get("relationship") == "workflow_dependency" for edge in graph.edges)
    assert any(edge.metadata.get("relationship") == "artifact_family_dependency" for edge in graph.edges)
    assert node(graph, "workflow_registry", FACTORY_REGISTRY_PATH).metadata["registry_projection_status"] == "ready"


def test_repeated_executing_transition_marks_registry_invalid():
    document = registry()
    document["transitions"] = [{
        "id": "choose", "transition_type": "chat_session", "route_to": "Review",
    }]
    graph = build(document)
    registry_file = node(graph, "workflow_registry", REGISTRY_PATH)
    assert registry_file.metadata["registry_projection_status"] == "invalid"
    assert registry_file.metadata["parse_status"] == "failed"
    assert not any(item.node_type == GraphNodeType.WORKFLOW for item in graph.nodes)
