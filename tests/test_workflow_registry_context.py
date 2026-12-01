"""Reasoning and UI use bounded projections of the actual registry."""

import json
from pathlib import Path

from mozaiksai.core.workflow.pack.registry_context import project_registry_context
from mozaiksai.core.workflow.pack.schema import parse_global_pack_graph


def _factory():
    path = Path(__file__).resolve().parents[1] / "factory_app/workflows/extended_orchestration/extension_registry.json"
    return parse_global_pack_graph(json.loads(path.read_text(encoding="utf-8")))


def test_projection_keeps_declared_sequences_and_artifact_dependencies():
    result = project_registry_context(_factory(), sequence_ids=["design_revision", "design_patch"], build_family="design_docs")
    routes = {row["id"]: row for row in result["sequences"]}
    assert routes["design_patch"]["steps"] == [{"position": 0, "workflows": ["DesignDocs"]}]
    assert [step["workflows"][0] for step in routes["design_revision"]["steps"]] == [
        "DesignDocs", "SubscriptionContractDesigner", "AgentGenerator", "AppGenerator", "AppMediaGenerator",
    ]
    assert result["artifact_dependencies"]["workflow_bundle"] == ["design_docs", "subscription_contract"]
    assert result["available"] and not result["truncated"]


def test_projection_does_not_invent_missing_routes_or_registry():
    assert project_registry_context(None, sequence_ids=["invented"])["available"] is False
    result = project_registry_context(_factory(), sequence_ids=["invented"])
    assert result["sequences"] == [{"id": "invented", "available": False}]


def test_projection_bounds_context_and_omits_ui_props():
    graph = _factory()
    result = project_registry_context(graph, sequence_ids=[f"missing_{i}" for i in range(30)] + ["build"])
    assert len(result["sequences"]) == 16
    assert result["truncated"] is True
    assert "props" not in json.dumps(result)
    assert project_registry_context(graph, sequence_ids=["build"])["sequences"][0]["steps"][0] == {
        "position": 0, "transition": "app_type_selector",
    }
