"""The real concept tool, signed Studio requests and an isolated Mongo database."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.ValueEngine.tools import manifest
from factory_app.workflows.ValueEngine.tools.hook_buildable_menu_context import (
    inject_buildable_menu_context,
)
from factory_app.workflows.ValueEngine.validation import validate_plan
from mozaiksai.core.artifacts import BuildRecordStore, summary_artifacts
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.workflow.context.projection import inject_build_context_projections
from tests.test_studio_app_registry_ownership_mongo import (
    _concept_target,
    registry_host,  # noqa: F401
)

ROOT = Path(__file__).resolve().parents[1] / "factory_app/workflows/ValueEngine"
PLAN = {
    "audience": "Five people who lose track of time.",
    "assumption": "A timer helps them start focused work.",
    "experiment": "Try one 15-minute timer tomorrow and count completed sessions.",
    "success_criteria": "Four finish their session.",
    "reconsideration_criteria": "Three abandon the timer.",
}


def test_basic_plan_is_required_in_the_active_output_without_public_search():
    contract = yaml.safe_load((ROOT / "structured_outputs.yaml").read_text(encoding="utf-8"))
    agents = yaml.safe_load((ROOT / "agents.yaml").read_text(encoding="utf-8"))["agents"]
    output = contract["models"][contract["registry"]["GapAnalysisAgent"]]
    assert output["fields"]["validation_plan"]["type"] == "ValidationPlan"
    assert set(contract["models"]["ValidationPlan"]["fields"]) == set(PLAN)
    assert not any(agent.get(tool) for agent in agents for tool in ("web_search", "duck_search", "web_fetch"))
    validate_plan(PLAN)
    for field in PLAN:
        with pytest.raises(ValueError):
            validate_plan({**PLAN, field: " "})
    with pytest.raises(ValueError):
        validate_plan({**PLAN, "observation": "The model declares success."})


@pytest.mark.parametrize("placeholder", ["", "{{TEST_GUIDANCE}}"])
def test_optional_interview_projection_is_scoped_and_replaces_prior_guidance(tmp_path, monkeypatch, placeholder):
    middleware = yaml.safe_load((ROOT / "middleware.yaml").read_text(encoding="utf-8"))
    assert {"agent": "ValueInterviewAgent", "function": f"{inject_build_context_projections.__module__}.inject_build_context_projections"} in middleware["prompt_middleware"]
    directory = tmp_path / "build_context" / "ExtraGuidance"
    directory.mkdir(parents=True)
    monkeypatch.setenv("MOZAIKS_BUILD_CONTEXT_PATH", str(directory.parent))
    agent = SimpleNamespace(name="ValueInterviewAgent", _system_message="Original instructions. " + placeholder,
                            context_variables={"workflow_name": "ValueEngine"})
    inject_build_context_projections(agent, [])
    assert agent._system_message == "Original instructions. " + placeholder
    (directory / "context.yaml").write_text(yaml.safe_dump({
        "context_id": "ExtraGuidance", "applies_to_workflows": ["ValueEngine"],
        "assets": [{"path": "catalog.yaml", "kind": "catalog", "projections": [{
            "id": "guidance", "records": "patterns", "recipients": ["ValueInterviewAgent"],
            "render": "summary", "marker": "TEST_GUIDANCE", "heading": "Study guidance",
        }]}],
    }), encoding="utf-8")
    for rule in ("Use a short interview.", "Use a short interview.", "Try a timed task."):
        (directory / "catalog.yaml").write_text(yaml.safe_dump({"global_rules": [rule]}), encoding="utf-8")
        inject_buildable_menu_context(agent, [])
        inject_build_context_projections(agent, [])
        assert rule in agent._system_message
        assert agent._system_message.count("[STUDY GUIDANCE]") == 1
        assert agent._system_message.count("[BUILDABLE MENU]") == 1
        assert "Original instructions." in agent._system_message
    assert "Use a short interview." not in agent._system_message
    other = SimpleNamespace(name=agent.name, _system_message="Other", context_variables={"workflow_name": "DesignDocs"})
    inject_build_context_projections(other, [])
    assert other._system_message == "Other"


async def test_basic_observations_are_owned_review_bound_and_never_approve(registry_host, monkeypatch):  # noqa: F811
    from mozaiksai.hosts import studio

    host = registry_host
    db = host.collection.database
    record, binding = await _concept_target(host)
    versions = BuildRecordStore()
    monkeypatch.setattr(versions, "_coll", AsyncMock(side_effect=lambda name: db[name]))
    monkeypatch.setattr(summary_artifacts, "get_artifact_store", lambda: versions)
    monkeypatch.setattr(studio, "get_artifact_store", lambda: versions)
    monkeypatch.setattr(studio.app.state, "loaded_app_id", "factory-host", raising=False)
    monkeypatch.setattr(manifest, "AppRegistryService", lambda: host.service)
    monkeypatch.setattr(BuilderArtifactStore, "_collection", AsyncMock(side_effect=lambda name: db[name]))
    sessions = db["ChatSessions"]
    monkeypatch.setattr(host.service.repo, "_pm", SimpleNamespace(_coll=AsyncMock(return_value=sessions)), raising=False)
    await sessions.insert_one({
        "_id": "review-chat", "user_id": "alice", "app_id": "factory-host", "status": 0,
        "workflow_name": "ValueEngine", "run_build_binding": binding.model_dump(),
    })
    context = {
        "app_id": "factory-host", "user_id": "alice", "chat_id": "review-chat", "workflow_name": "ValueEngine",
        "run_build_binding": binding.model_dump(), "structured_output": {
            "app_name": "FocusSprint", "concept_overview": "A focus timer.", "core_features": ["Time a session"],
            "validation_plan": PLAN,
        },
    }
    headers = host.headers("alice")
    docs = f"/api/studio/apps/{record['app_id']}/documents"
    calls = []
    note = {
        "id": "save-once", "observation": "Four finished.", "chat_id": "review-chat",
        "build_registry_id": binding.build_registry_id, "target_app_id": record["app_id"],
    }

    async def review(tool, payload, **kwargs):
        calls.append(payload)
        ready.set()
        await reviewing.wait()
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    ready, reviewing = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(manifest, "use_ui_tool", review)
    task = asyncio.create_task(manifest.save_value_manifest(context))
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        draft = calls[0]
        assert draft["blueprint"]["validation_plan"] == PLAN
        assert draft["build_registry_id"] == binding.build_registry_id
        assert draft["chat_id"] == "review-chat"
        assert context["value_manifest"]["validation_plan"] == PLAN
        note["review_id"] = draft["review_id"]
        path = f"{docs}/{draft['artifact_version_id']}/observations"
        response = await host.http.get(path, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["observations"] == []
        assert (await host.http.get(path, headers=host.headers("bob"))).status_code == 404
        assert (await host.http.post(path, headers=host.headers("bob"), json=note)).status_code == 404
        assert (await host.http.get(path.replace(record["app_id"], "another"), headers=headers)).status_code == 404
        for field in ("review_id", "chat_id", "build_registry_id", "target_app_id"):
            response = await host.http.post(path, headers=headers, json={**note, field: "wrong"})
            assert response.status_code == 409
        for invalid in ({"approved": True}, {"observation": " "}, {"observation": "x" * 4001}):
            assert (await host.http.post(path, headers=headers, json={**note, **invalid})).status_code == 422
        responses = await asyncio.gather(*(host.http.post(path, headers=headers, json=note) for _ in range(2)))
        assert [r.status_code for r in responses] == [200, 200]
        entries = responses[0].json()["observations"]
        assert entries == responses[1].json()["observations"] and len(entries) == 1
        assert entries[0]["artifact_version_id"] == draft["artifact_version_id"]
        assert entries[0]["observation"] == "Four finished."
        assert (await host.http.post(path, headers=headers, json={**note, "observation": "Changed."})).status_code == 409
        assert (await BuilderArtifactStore().get_concept(app_id=record["app_id"]))["status"] == "draft"
        assert context["value_manifest"]["approved_scope"] == []
        assert await db["ArtifactVersions"].count_documents({}) == 1
    finally:
        reviewing.set()
        result = await task
    assert result["outcome"] == "approved"
    approved = (await versions.list_build_records(app_id=record["app_id"], build_family="concept", limit=1))[0]
    assert approved.id != draft["artifact_version_id"]
    approved_path = f"{docs}/{approved.id}/observations"
    reopened = (await host.http.get(approved_path, headers=headers)).json()
    assert reopened["observations"] == entries
    assert reopened["concept"]["validation_plan"] == PLAN
    assert "observations" not in reopened["concept"]
    assert reopened["concept"]["approved_scope"] == ["Time a session"]
    assert (await host.http.post(path, headers=headers, json={**note, "id": "old-version"})).status_code == 409
    await sessions.update_one({"_id": "review-chat"}, {"$set": {"run_build_binding.build_id": "other-build"}})
    assert (await host.http.get(approved_path, headers=headers)).status_code == 404
    await sessions.update_one({"_id": "review-chat"}, {"$set": {"run_build_binding": binding.model_dump()}})
    assert (await manifest.save_value_manifest(context))["outcome"] == "approved"
    latest = (await versions.list_build_records(app_id=record["app_id"], build_family="concept", limit=1))[0]
    assert (await host.http.get(f"{docs}/{latest.id}/observations", headers=headers)).json()["observations"] == []
    historical = (await host.http.get(approved_path, headers=headers)).json()
    assert historical["observations"] == entries and not historical["can_record"]
    await db["ArtifactVersions"].update_one({"_id": approved.id}, {
        "$set": {"commit_metadata.metadata.summary_payload.validation_plan.audience": "Tampered"},
    })
    assert (await host.http.get(approved_path, headers=headers)).status_code == 404
