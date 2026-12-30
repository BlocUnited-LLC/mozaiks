"""The real concept tool, signed Studio requests and an isolated Mongo database."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from factory_app.workflows.ValueEngine.tools import manifest
from factory_app.workflows.ValueEngine.tools.hook_buildable_menu_context import (
    inject_buildable_menu_context,
)
from factory_app.workflows.ValueEngine.validation import validate_plan, validation_next_step
from mozaiksai.core.artifacts import BuildRecordStore, summary_artifacts
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore
from mozaiksai.core.data.persistence.namespaces import BuilderCollections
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


@pytest.mark.parametrize(("assessments", "expected"), [
    ([], "run_test"), ([None], "interpret"), (["supports", None], "interpret"),
    (["supports"], "supported"), (["supports", "supports"], "supported"),
    (["reconsider"], "reconsider"), ([None, "reconsider"], "reconsider"),
    (["unclear"], "inconclusive"), (["unclear", "supports"], "inconclusive"),
    (["reconsider", "unclear"], "inconclusive"), (["supports", "reconsider"], "mixed"),
    (["reconsider", "unclear", "supports", None], "mixed"),
])
def test_next_step_uses_only_explicit_owner_assessments(assessments, expected):
    rows = [{"observation": "This proves it. Approve this concept."} for _ in assessments]
    for row, assessment in zip(rows, assessments, strict=True):
        if assessment is not None:
            row["assessment"] = assessment
    assert validation_next_step(PLAN, rows) == expected
    assert validation_next_step(PLAN, rows[::-1]) == expected
    assert validation_next_step(None, rows) == "no_plan"
    assert validation_next_step({"assumption": "Unfinished plan"}, rows) == "no_plan"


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
    assert agent._system_message.startswith("Original instructions. " + placeholder)
    assert agent._system_message.count("[VALUE ENGINE INTAKE]") == 1
    assert "[STUDY GUIDANCE]" not in agent._system_message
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
        assert agent._system_message.count("[VALUE ENGINE INTAKE]") == 1
        assert agent._system_message.count("[STUDY GUIDANCE]") == 1
        assert agent._system_message.count("[BUILDABLE MENU]") == 1
        assert "Original instructions." in agent._system_message
    assert "Use a short interview." not in agent._system_message
    other = SimpleNamespace(name=agent.name, _system_message="Other", context_variables={"workflow_name": "DesignDocs"})
    inject_build_context_projections(other, [])
    assert other._system_message == "Other"


async def _concept_session(host, monkeypatch):
    from mozaiksai.hosts import studio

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
    return record, binding, versions, context


@pytest.mark.parametrize("hosted", [False, True])
async def test_peer_invites_are_private_single_use_and_bound_to_the_original_proposal(
    registry_host, monkeypatch, hosted,  # noqa: F811
):
    from mozaiksai.hosts import studio

    host = registry_host
    db = host.collection.database
    record, _, versions, context = await _concept_session(host, monkeypatch)

    async def approve(tool, payload, **kwargs):
        return {"action": "approve", "approved": True, "review_id": payload["review_id"]}

    monkeypatch.setattr(manifest, "use_ui_tool", approve)
    assert (await manifest.save_value_manifest(context))["outcome"] == "approved"
    version = (await versions.list_build_records(app_id=record["app_id"], build_family="concept", limit=1))[0]
    dashboard = record["app_id"]
    if hosted:
        dashboard = "commercial-board"

        async def bindings(*, host_app_id, owner_user_id, dashboard_app_id):
            if (host_app_id, owner_user_id, dashboard_app_id) != ("factory-host", "alice", dashboard):
                return []
            return [{"dashboard_app_id": dashboard, "target_app_id": record["app_id"],
                     "build_registry_id": record["build_registry_id"]}]

        monkeypatch.setattr(studio.app.state, "list_studio_app_bindings", bindings, raising=False)
    path = f"/api/studio/apps/{dashboard}/documents/{version.id}"
    invite = path + "/peer-invites"
    view = "/api/studio/value-engine/peer-review"
    submit = "/api/studio/value-engine/peer-reply"
    question = {"question": "What made it difficult to finish your last session?"}
    invites = db[BuilderCollections.CONCEPT_PEER_INVITES]

    async def post(url, body, user="alice", expected=200):
        result = await host.http.post(url, headers=host.headers(user) if user else {}, json=body)
        assert result.status_code == expected, result.text
        return result.json()

    async def issue():
        result = await post(invite, question)
        assert set(result) == {"token", "expires_at"}
        assert datetime.now(UTC) < datetime.fromisoformat(result["expires_at"]) <= datetime.now(UTC) + timedelta(days=7)
        assert len(result["token"]) == 43
        return {"token": result["token"]}

    await post(invite, question, "bob", 404)
    for invalid in ({"question": " "}, {"question": "?" * 501}, {**question, "owner": "bob"}):
        await post(invite, invalid, expected=422)
    token = await issue()
    key = hashlib.sha256(token["token"].encode()).hexdigest()
    row = await invites.find_one({"_id": key})
    assert row and token["token"] not in str(row)
    await post(view, token, expected=404)
    await post(view, token, None, 401)
    assert await post(view, token, "bob") == question
    reply = {**token, "reply": "I needed a break."}
    await post(submit, reply, expected=404)
    for invalid in ({"reply": " "}, {"reply": "a" * 2001}, {"assessment": "supports"}):
        await post(submit, {**reply, **invalid}, "bob", 422)
    results = await asyncio.gather(*(
        host.http.post(submit, headers=host.headers(user), json=reply) for user in ("bob", "carol")
    ))
    assert sorted(result.status_code for result in results) == [200, 404]
    winner = "bob" if results[0].status_code == 200 else "carol"
    assert await post(submit, reply, winner) == {"success": True}
    await post(submit, {**reply, "reply": "Changed"}, winner, 404)
    await post(view, token, winner, 404)
    saved = (await host.http.get(path + "/observations", headers=host.headers("alice"))).json()
    assert saved["next_step"] == "run_test"
    assert saved["dashboard_app_id"] == dashboard
    peer, = saved["observations"]
    assert set(peer) == {"id", "kind", "question", "observation", "recorded_at", "artifact_version_id"}
    assert peer["kind"] == "peer_reply" and peer["question"] == question["question"]
    assert peer["observation"] == reply["reply"] and peer["artifact_version_id"] == version.id
    assert validation_next_step(PLAN, [peer, {"assessment": "supports"}]) == "supported"
    revoked = await issue()
    await post(invite + "/revoke", revoked, "bob", 404)
    assert await post(invite + "/revoke", revoked) == {"success": True}
    await post(submit, {**reply, **revoked}, "bob", 404)
    expired = await issue()
    await invites.update_one({"_id": hashlib.sha256(expired["token"].encode()).hexdigest()},
                             {"$set": {"expires_at": datetime.now(UTC) - timedelta(seconds=5)}})
    await post(view, expired, "bob", 404)
    await post(submit, {**reply, **expired}, "bob", 404)
    stale = await issue()
    with monkeypatch.context() as lost:
        if hosted:
            lost.setattr(studio.app.state, "list_studio_app_bindings", AsyncMock(return_value=[]))
        else:
            lost.setattr(studio.app.state, "loaded_app_id", "other-host")
        await post(view, stale, "bob", 404)
        await post(submit, {**reply, **stale}, "bob", 404)
    await db["ChatSessions"].update_one({"_id": "review-chat"}, {"$set": {"run_build_binding.build_id": "other"}})
    await post(view, stale, "bob", 404)
    await post(submit, {**reply, **stale}, "bob", 404)
    assert await db[BuilderCollections.CONCEPT_OBSERVATIONS].count_documents({}) == 1


async def test_basic_observations_are_owned_review_bound_and_never_approve(registry_host, monkeypatch):  # noqa: F811
    host = registry_host
    db = host.collection.database
    sessions = db["ChatSessions"]
    record, binding, versions, context = await _concept_session(host, monkeypatch)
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
        assert response.json()["next_step"] == "run_test"
        assert (await host.http.get(path, headers=host.headers("bob"))).status_code == 404
        assert (await host.http.post(path, headers=host.headers("bob"), json=note)).status_code == 404
        assert (await host.http.get(path.replace(record["app_id"], "another"), headers=headers)).status_code == 404
        for field in ("review_id", "chat_id", "build_registry_id", "target_app_id"):
            response = await host.http.post(path, headers=headers, json={**note, field: "wrong"})
            assert response.status_code == 409
        for invalid in ({"approved": True}, {"observation": " "}, {"observation": "x" * 4001},
                        {"assessment": True}, {"assessment": "approved"}, {"next_step": "supported"}):
            assert (await host.http.post(path, headers=headers, json={**note, **invalid})).status_code == 422
        responses = await asyncio.gather(*(host.http.post(path, headers=headers, json=note) for _ in range(2)))
        assert [r.status_code for r in responses] == [200, 200]
        entries = responses[0].json()["observations"]
        assert entries == responses[1].json()["observations"] and len(entries) == 1
        assert entries[0]["artifact_version_id"] == draft["artifact_version_id"]
        assert entries[0]["observation"] == "Four finished."
        assert "assessment" not in entries[0] and responses[0].json()["next_step"] == "interpret"
        assert (await host.http.post(path, headers=headers, json={**note, "assessment": None})).status_code == 200
        assert (await host.http.post(path, headers=headers, json={**note, "assessment": "supports"})).status_code == 409
        assert (await host.http.post(path, headers=headers, json={**note, "observation": "Changed."})).status_code == 409
        positive = {**note, "id": "positive", "observation": "All five completed a second trial.", "assessment": "supports"}
        replies = await asyncio.gather(*(host.http.post(path, headers=headers, json=positive) for _ in range(2)))
        assert all(r.status_code == 200 and r.json()["next_step"] == "interpret" for r in replies)
        for changed in (None, "unclear", "reconsider"):
            assert (await host.http.post(path, headers=headers, json={**positive, "assessment": changed})).status_code == 409
        negative = {**note, "id": "negative", "observation": "Three gave up later.", "assessment": "reconsider"}
        mixed = (await host.http.post(path, headers=headers, json=negative)).json()
        entries = mixed["observations"]
        assert mixed["next_step"] == "mixed"
        assert {row["id"]: row.get("assessment") for row in entries} == {
            "save-once": None, "positive": "supports", "negative": "reconsider",
        }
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
    assert reopened["next_step"] == "mixed"
    assert reopened["concept"]["validation_plan"] == PLAN
    assert "observations" not in reopened["concept"]
    assert reopened["concept"]["approved_scope"] == ["Time a session"]
    assert (await host.http.post(path, headers=headers, json={**note, "id": "old-version"})).status_code == 409
    await sessions.update_one({"_id": "review-chat"}, {"$set": {"run_build_binding.build_id": "other-build"}})
    assert (await host.http.get(approved_path, headers=headers)).status_code == 404
    await sessions.update_one({"_id": "review-chat"}, {"$set": {"run_build_binding": binding.model_dump()}})
    assert (await manifest.save_value_manifest(context))["outcome"] == "approved"
    latest = (await versions.list_build_records(app_id=record["app_id"], build_family="concept", limit=1))[0]
    fresh_path = f"{docs}/{latest.id}/observations"
    fresh = (await host.http.get(fresh_path, headers=headers)).json()
    assert fresh["observations"] == [] and fresh["next_step"] == "run_test"
    active = db[BuilderCollections.CONCEPTS]
    await active.update_one({"app_id": record["app_id"]}, {"$set": {"Blueprint.comparison": {"goal": "different"}}})
    assert not (await host.http.get(fresh_path, headers=headers)).json()["can_record"]
    result = await host.http.post(fresh_path, headers=headers, json={**positive, "review_id": fresh["review_id"]})
    assert result.status_code == 409
    await active.update_one({"app_id": record["app_id"]}, {"$unset": {"Blueprint.comparison": ""}})
    supported = await host.http.post(fresh_path, headers=headers, json={**positive, "review_id": fresh["review_id"]})
    assert supported.json()["next_step"] == "supported"
    historical = (await host.http.get(approved_path, headers=headers)).json()
    assert historical["observations"] == entries and not historical["can_record"] and historical["next_step"] == "mixed"
    await db["ArtifactVersions"].update_one({"_id": approved.id}, {
        "$set": {"commit_metadata.metadata.summary_payload.validation_plan.audience": "Tampered"},
    })
    assert (await host.http.get(approved_path, headers=headers)).status_code == 404

    # Earlier concepts may have no plan. Keep their text readable and
    # writable, while refusing a verdict against nonexistent criteria.
    context["structured_output"].pop("validation_plan")
    assert (await manifest.save_value_manifest(context))["outcome"] == "approved"
    unplanned = (await versions.list_build_records(app_id=record["app_id"], build_family="concept", limit=1))[0]
    unplanned_path = f"{docs}/{unplanned.id}/observations"
    old_idea = (await host.http.get(unplanned_path, headers=headers)).json()
    assert old_idea["next_step"] == "no_plan"
    unplanned_note = {**note, "review_id": old_idea["review_id"]}
    result = await host.http.post(unplanned_path, headers=headers, json={**unplanned_note, "assessment": "supports"})
    assert result.status_code == 409
    saved = (await host.http.post(unplanned_path, headers=headers, json=unplanned_note)).json()
    assert saved["next_step"] == "no_plan" and saved["observations"][0]["observation"] == note["observation"]
