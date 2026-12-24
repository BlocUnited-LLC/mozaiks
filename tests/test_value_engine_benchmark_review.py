"""One owner review chooses a benchmark. A later measurement is a separate fact."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from jsonschema import Draft7Validator
from pydantic import ValidationError

from factory_app.workflows._shared.benchmarks import BenchmarkSpec
from factory_app.workflows.ValueEngine.tools import manifest
from mozaiksai.core.data.persistence.artifact_store import BuilderArtifactStore, concept_build_input
from mozaiksai.hosts import studio_value_engine as studio
from tests import test_value_engine_concept_review as fixtures
from tests.test_value_opportunity_review import COMPARISON

approved_name_writer = fixtures.approved_name_writer
review = fixtures.review
factory_manager = fixtures.factory_manager
SPEC = BenchmarkSpec(
    task="Open a caller's account", fixture="Two similar customer names", metric="actions", max_value=4,
)
APPROVED = SPEC.model_dump(mode="json", exclude_none=True)
MEASUREMENT = {"protocol_id": SPEC.fingerprint, "value": 3, "correct": True}


def test_only_approve_can_submit_the_strict_benchmark_contract():
    config, _ = fixtures._workflow_contracts()
    tools = config["tools"]["tools"]
    tool = next(tool for tool in tools if tool["function"] == "save_value_manifest")
    for action in tool["ui_contract"]["actions_schema"]:
        check = Draft7Validator(action["payload_schema"])
        payload = {"action": action["id"], "approved": action["approved"], "review_id": "id", "rationale": "Update"}
        check.validate(payload)
        if action["id"] != "approve":
            assert not check.is_valid({**payload, "benchmark": APPROVED})
            continue
        check.validate({**payload, "benchmark": APPROVED})
        for journey in ("@unique-search", "@unique-edit", "@unique-create", "customers-search"):
            benchmark = {**APPROVED, "journey_id": journey, "fixture": "mozaiks.record-pair.v1"}
            check.validate({**payload, "benchmark": benchmark})
            assert BenchmarkSpec.model_validate(benchmark).journey_id == journey
            assert not check.is_valid({**payload, "benchmark": {**benchmark, "metric": "seconds"}})
        assert not check.is_valid({**payload, "benchmark": {**APPROVED, "source": "factory"}})


@pytest.mark.parametrize("selected", [False, True])
async def test_selected_report_can_suggest_but_only_owner_attaches_a_target(review, selected, factory_manager):
    assert not factory_manager.reload_workflow("ValueEngine").get("error")
    suggestion = {**APPROVED, "max_value": 10}
    review.context.update(
        opportunity_review=COMPARISON, opportunity_outcome="ready",
        market_evidence={"report_id": "a" * 64, "summary": "A possible alternative", "benchmark_suggestion": suggestion},
    )
    if selected:
        review.respond(invalid={"benchmark": APPROVED})
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "approved"
    blueprint = review.emitted[0][1]["blueprint"]
    assert blueprint["market_evidence"]["benchmark_suggestion"] == suggestion
    assert "benchmark" not in blueprint
    draft, approved = [entry.kwargs["summary_payload"] for entry in review.persist.await_args_list]
    assert "benchmark" not in draft
    assert review.context["value_manifest"] == approved
    assert review.store.finish_concept_review.await_args.kwargs["benchmark"] == (APPROVED if selected else None)
    assert approved.get("benchmark") == (APPROVED if selected else None)
    assert "benchmark" not in concept_build_input(approved)
    assert "market_evidence" not in concept_build_input(approved)


@pytest.mark.parametrize("action,spec", [
    ("cancel", APPROVED), ("request_changes", APPROVED),
    ("approve", {**APPROVED, "max_value": True}), ("approve", {**APPROVED, "approved": True}),
    ("approve", {**APPROVED, "journey_id": "customers-search"}),
])
async def test_rejected_benchmarks_never_reach_review_commit(review, action, spec):
    review.respond(action=action, approved=action == "approve", invalid={"benchmark": spec})
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "blocked"
    review.store.finish_concept_review.assert_not_awaited()
    review.name_writer.assert_not_awaited()


async def test_model_cannot_set_a_target(review):
    review.context["structured_output"]["benchmark"] = APPROVED
    assert (await manifest.save_value_manifest(review.context))["outcome"] == "blocked"
    review.store.save_concept.assert_not_awaited()


async def test_store_commits_benchmark_in_the_same_owner_bound_update_and_clears_it_on_redraft(monkeypatch):
    collection = SimpleNamespace(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)), find_one=AsyncMock())
    store = BuilderArtifactStore()
    monkeypatch.setattr(store, "_collection", AsyncMock(return_value=collection))
    monkeypatch.setattr(store, "_ensure_indexes", AsyncMock())
    assert await store.finish_concept_review(
        app_id="app", review_id="review", status="approved", reviewed_by="owner", feedback="", benchmark=APPROVED,
    )
    query, update = collection.update_one.await_args.args
    assert query == {"app_id": "app", "review_id": "review", "review_owner_user_id": "owner", "status": "draft"}
    assert update["$set"]["status"] == "approved" and update["$set"]["benchmark"] == APPROVED
    collection.find_one.return_value = {"Blueprint": {}, **update["$set"]}
    doc = await store.get_concept(app_id="app")
    assert manifest._concept_record_to_manifest(doc, "app")["benchmark"] == APPROVED
    await store.save_concept(app_id="app", concept_record={"Blueprint": {"benchmark": APPROVED}})
    fields = collection.update_one.await_args.args[1]["$set"]
    assert fields["benchmark"] is None and "benchmark" not in fields["Blueprint"]


def _observation(**changes):
    return studio.RecordObservation.model_validate({
        "id": "observation", "review_id": "review", "chat_id": "chat", "target_app_id": "app",
        "build_registry_id": "registry", "observation": "Found the right customer.",
        "measurement": MEASUREMENT, **changes,
    })


def _concept():
    return studio.ValueEngineConcept(
        dashboard_app_id="app", host_app_id="studio", target_app_id="app", build_registry_id="registry",
        build_id="build", owner_user_id="owner", chat_id="chat", review_id="review", artifact_version_id="v1",
        concept={"status": "approved", "benchmark": APPROVED}, can_record=True,
    )


async def test_studio_only_accepts_measurements_against_the_identical_approved_snapshot(monkeypatch):
    current = {
        "review_id": "review", "review_owner_user_id": "owner", "status": "approved",
        "Blueprint": {"benchmark": APPROVED},
    }
    store = SimpleNamespace(get_concept=AsyncMock(return_value=current), list_concept_observations=AsyncMock(return_value=[]))
    monkeypatch.setattr(studio, "BuilderArtifactStore", lambda: store)
    summary = {
        "app_id": "app", "build_registry_id": "registry", "build_id": "build",
        "review_id": "review", "status": "approved", "benchmark": APPROVED,
    }
    raw = json.dumps(summary, sort_keys=True, separators=(",", ":")).encode()
    origin = {"source_chat_id": "chat", "source_workflow": "ValueEngine"}
    version = SimpleNamespace(
        id="v1", build_family="concept", build_key="concept", lifecycle_status="current", validation_status="skipped",
        files_manifest=[SimpleNamespace(path="concept.json", size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())],
        commit_metadata=SimpleNamespace(author_user_id="owner", metadata={"summary_payload": summary}, **origin), **origin,
    )
    args = dict(
        record={"owner_user_id": "owner", "chat_app_id": "studio"}, version=version, dashboard_app_id="app",
        source={"workflow_name": "ValueEngine", "status": 1},
        binding=SimpleNamespace(target_app_id="app", build_registry_id="registry", build_id="build"),
    )
    result = await studio.authorized_concept(**args)
    assert result.can_record and result.benchmark_protocol_id == SPEC.fingerprint
    current["Blueprint"] = {"benchmark": {**APPROVED, "max_value": 8}}
    assert not (await studio.authorized_concept(**args)).can_record
    summary["benchmark"] = current["Blueprint"]["benchmark"]
    with pytest.raises(HTTPException) as changed:
        await studio.authorized_concept(**args)
    assert changed.value.status_code == 404


@pytest.mark.parametrize("correct,value,expected", [(True, 4, "met"), (False, 2, "missed"), (True, 5, "missed")])
async def test_manual_measurement_is_scored_by_server_and_kept_separate_from_assessment(monkeypatch, correct, value, expected):
    store = SimpleNamespace(record_concept_observation=AsyncMock(return_value=True), list_concept_observations=AsyncMock(return_value=[]))
    monkeypatch.setattr(studio, "BuilderArtifactStore", lambda: store)
    concept = _concept()
    assert concept.model_dump()["benchmark_protocol_id"] == SPEC.fingerprint
    await concept.record(_observation(measurement={**MEASUREMENT, "correct": correct, "value": value}))
    kwargs = store.record_concept_observation.await_args.kwargs
    assert kwargs["scope"] == concept.evidence_scope() and kwargs["assessment"] is None
    assert kwargs["benchmark_result"] == {
        "source": "owner", "protocol_id": SPEC.fingerprint, "metric": "actions", "max_value": 4,
        "correct": correct, "value": value, "target": expected,
    }


@pytest.mark.parametrize("forged", [
    {"source": "factory"}, {"target": "met"}, {"value": False}, {"correct": "true"}, {"value": -1},
])
def test_measurement_cannot_claim_provenance_or_send_an_invalid_number(forged):
    with pytest.raises(ValidationError):
        _observation(measurement={**MEASUREMENT, **forged})


async def test_stale_unapproved_or_unknown_protocol_cannot_record_measurement(monkeypatch):
    store = AsyncMock()
    monkeypatch.setattr(studio, "BuilderArtifactStore", lambda: store)
    concept = _concept()
    for state in [
        {"status": "draft"}, {"status": "approved"},
        {"status": "approved", "benchmark": {**APPROVED, "max_value": 5}},
    ]:
        concept.concept = state
        with pytest.raises(HTTPException) as conflict:
            await concept.record(_observation())
        assert conflict.value.status_code == 409
    store.record_concept_observation.assert_not_awaited()


async def test_observation_retry_must_include_the_original_measurement(monkeypatch):
    collection = SimpleNamespace(create_index=AsyncMock(), update_one=AsyncMock(), find_one=AsyncMock())
    store = BuilderArtifactStore()
    monkeypatch.setattr(store, "_collection", AsyncMock(return_value=collection))
    args = dict(scope=_concept().evidence_scope(), observation_id="saved", observation="Lookup", artifact_version_id="v1")
    result = {**MEASUREMENT, "source": "owner", "target": "met"}
    await store.record_concept_observation(**args, benchmark_result=result)
    assert collection.update_one.await_args.args[1]["$setOnInsert"]["benchmark_result"] == result
    assert collection.find_one.await_args.args[0]["benchmark_result"] == result
    await store.record_concept_observation(**args)
    assert collection.find_one.await_args.args[0]["benchmark_result"] is None
    with pytest.raises(ValueError):
        await store.record_concept_observation(**args, kind="peer_reply", question="What changed?", benchmark_result=result)
