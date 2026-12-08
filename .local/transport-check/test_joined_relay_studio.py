"""Drive real Studio-created model workers to the first unqualified fixture boundary."""
import hashlib
import importlib
import json
import os
import socket
import subprocess
import sys
import traceback
from zipfile import ZipFile
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import ValidationError
from ag2.events.input_events import ModelRequest
from ag2.events.types import ModelMessage, ModelResponse

from joined_relay_transport import InlinePermit, PreRevisionPermit, RelayRefusal, inline_permits, install_relay, pre_revision_permit
from luna_reservation import CAMPAIGN_CEILING, MODEL, OUTPUT, PRIOR_RESERVATION
from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs
from mozaiksai.core.workflow import llm_config
from mozaiksai.core.workflow.agents import factory
from trusted_dispatch import Worker
import test_reading_list_build_handoff as reading
from test_luna_reading_design_save import persistence  # noqa: F401
# Pytest discovers fixtures on the collected module, not on a helper module
# whose test function is invoked directly.
from tests.test_runtime_owner_scoping_http import http_runtime  # noqa: F401

URL = "http://fixture.invalid/v1"
CAMPAIGN = "reading-list-studio"
BINDING = {**reading.BINDING, "refinement_model":"openai"}
OWNER = Worker("workflow", "ValueEngine", "ValueInterviewAgent", reading.studio.HOST, reading.studio.USER,
               "reading-value", BINDING["build_id"], BINDING["target_app_id"])
CLASSIFIER = Worker("auxiliary", "AppReview", "ChangeClassifier", OWNER.app, OWNER.user,
                    "reading-review", OWNER.build, OWNER.target)
GRAPH = replace(CLASSIFIER, agent="DependencyGraphAgent")
SCOPE = replace(CLASSIFIER, agent="ScopeProposer")
EVIDENCE = reading.EVIDENCE
PROFILE = {"api_type":"openai","model":MODEL,"base_url":URL,"api_key":"synthetic-only",
           "max_completion_tokens":OUTPUT,"max_retries":0,"use_responses_api":False,"reasoning_effort":"none"}


def plan_bundle():
    candidate = reading.book_bundle()
    candidate["backend_markdown"] += "\nA book creation event starts ReadingPlan; the internal receiver stores its result on the same private book."
    candidate["database_markdown"] += "\nThe plan is stored on the same owner-scoped book."
    surface = candidate["surface_map"]["surfaces"][0]
    surface.update(owned_mutations=["create_book"], events_emitted=[reading.PLAN_EVENT])
    candidate["surface_map"]["surfaces"].append({
        "surface_id": "reading_plan", "label": "Reading plan", "surface_kind": "workflow", "owner": "app",
        "primary_entities": [], "owned_pages": [], "workflow_triggers": [reading.PLAN_EVENT],
    })
    collection = candidate["data_contract"]["surfaces"][0]["collections"][0]
    fields = collection["fields"]
    for field_name in ("book_id", "title", "reading_plan"):
        if not any(field["name"] == field_name for field in fields):
            fields.append({"name": field_name, "type": "string", "required": field_name != "reading_plan",
                           "nullable": field_name == "reading_plan", "default": None, "enum": None})
    candidate["access_policy"]["roles"][0].update(
        role_id="reader", label="Reader", description="Signed-in readers managing only their own books.")
    candidate["access_policy"]["grants"][0].update(
        role_id="reader")
    return candidate


async def review_and_submit(draft, store, monkeypatch, inline_manifest, *, native=None):
    from mozaiksai.core.session.build_binding import RunBuildBinding
    from mozaiksai.core.transport.simple_transport import SimpleTransport

    review = importlib.import_module("factory_app.workflows.AppReview.tools.review_context")
    present = importlib.import_module("factory_app.workflows.AppReview.tools.present_review_summary")
    submit = importlib.import_module("factory_app.workflows.AppReview.tools.submit_revision_request")
    binding = RunBuildBinding.model_validate(reading.BINDING)
    from factory_app.app.modules.app_registry.backend.service import AppRegistryService

    class RegistryRepository:
        def __init__(self):
            self.record = {
                "build_registry_id": binding.build_registry_id,
                "app_id": binding.target_app_id, "chat_app_id": reading.studio.HOST,
                "owner_user_id": reading.studio.USER, "lifecycle_state": "review",
                "current_build_run": {"build_id": binding.build_id, "phase": binding.phase,
                                      "artifact_version_id": draft.id},
            }
            self.writes = []

        async def get_by_build_registry_id(self, *, owner_user_id, build_registry_id):
            if (owner_user_id, build_registry_id) == (self.record["owner_user_id"], binding.build_registry_id):
                return {**self.record, "current_build_run": dict(self.record["current_build_run"])}
            return None

        async def update_lifecycle_state(self, *, owner_user_id, build_registry_id, lifecycle_state,
                                         expected_build_id, expected_artifact_version_id,
                                         current_build_run, artifact_version_id, **kwargs):
            current = await self.get_by_build_registry_id(owner_user_id=owner_user_id,
                                                         build_registry_id=build_registry_id)
            if current is None:
                return None
            run = current["current_build_run"]
            if (expected_build_id is not None and expected_build_id != run["build_id"]
                    or expected_artifact_version_id is not None
                    and expected_artifact_version_id != run.get("artifact_version_id")):
                return None
            updated = dict(current_build_run or run)
            if artifact_version_id:
                updated["artifact_version_id"] = artifact_version_id
            self.record.update(lifecycle_state=lifecycle_state, current_build_run=updated)
            self.writes.append((lifecycle_state, updated["build_id"]))
            return await self.get_by_build_registry_id(owner_user_id=owner_user_id,
                                                       build_registry_id=build_registry_id)

    if native is None:
        repo = RegistryRepository()
        registry = AppRegistryService(repo=repo)
    else:
        store = store.backend
        registry = AppRegistryService()
        initialized = await registry.update_build_status(
            owner_user_id=reading.studio.USER, build_registry_id=binding.build_registry_id,
            status="review", artifact_version_id=draft.id,
            bundle_path=draft.commit_metadata.metadata.get("workspace_dir"),
            current_build_run={"build_id": binding.build_id, "phase": binding.phase,
                               "artifact_version_id": draft.id},
        )
        assert initialized["success"]
    summary_event = AsyncMock()
    revision_event = AsyncMock()
    edit = "Move the Reading List page heading above the add-book form."
    with monkeypatch.context() as scoped:
        scoped.setattr(review, "get_artifact_store", lambda: store)
        scoped.setattr(present, "emit_ui_surface", summary_event)
        scoped.setattr(submit.AG2PersistenceManager, "latest_workflow_user_input", AsyncMock(return_value=edit))
        scoped.setattr(SimpleTransport, "get_instance",
                       AsyncMock(return_value=SimpleNamespace(send_event_to_ui=revision_event)))
        context = await review.load_registered_review_context(
            binding=binding, app_id=reading.studio.HOST, user_id=reading.studio.USER, registry=registry,
        )
        context.update(run_build_binding=reading.BINDING, chat_id="reading-review",
                       app_id=reading.studio.HOST, user_id=reading.studio.USER)
        assert (await present.present_review_summary(context))["presented"]
        payload = summary_event.await_args.args[1]
        assert payload["artifact_version_id"] == draft.id
        assert not payload["can_promote"]
        result = await submit.submit_revision_request(edit, context_variables=context)
        assert result["success"] and result["event_emitted"]
        event = revision_event.await_args.args[0]
        assert event["kind"] == "chat.revision_requested"
        assert event["artifact_version_id"] == draft.id
        assert event["refinement_request"] == edit
        from mozaiksai.hosts import studio
        from mozaiksai.core.runtime.composition import platform_hooks

        principal = reading.studio.UserPrincipal(
            user_id=reading.studio.USER, app_id=reading.studio.HOST, provider="test",
            roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Fixture Owner",
        )
        scoped.setitem(studio.app.dependency_overrides, studio.require_studio_user, lambda: principal)
        scoped.setattr(studio, "_get_app_registry_service", lambda: registry)
        scoped.setattr(studio, "get_artifact_store", lambda: store)
        scoped.setattr(platform_hooks, "get_platform_hooks", lambda: SimpleNamespace(
            call_chat_prereqs=AsyncMock(return_value=(True, None))
        ))
        scoped.setattr(studio, "select_studio_model", AsyncMock(return_value=None))
        harness = studio.get_orchestration_control_harness()
        from mozaiksai.control_plane.config import ControlPlaneConfig, load_control_plane_config_yaml

        config = load_control_plane_config_yaml(Path("factory_app/app"))
        for capability in ("classifier", "scope", "coding"):
            profile_id = config[capability]["llm_profile"]
            config["llm_profiles"][profile_id]["llm_config"] = {
                **PROFILE, "retry_count": 0, "schema_validation_retries": 0,
            }
        bounded_policy = ControlPlaneConfig.model_validate(config)
        scoped.setattr(harness._refinement_resolver._classifier, "_config_loader", lambda: bounded_policy)
        scope_proposer = harness._scope_proposer
        scoped.setattr(scope_proposer, "_artifact_store", store)
        scoped.setattr(scope_proposer, "_config_loader", lambda: bounded_policy)
        scoped.setattr(scope_proposer._dependency_graph_agent, "_artifact_store", store)
        scoped.setattr(scope_proposer._dependency_graph_agent, "_config_loader", lambda: bounded_policy)
        scoped.setattr(harness._coding_worker, "_config_loader", lambda: bounded_policy)
        route = harness.route_refinement_request
        route_failure = []
        dispatched = set()

        async def observe_route(request):
            current = await review.load_registered_review_context(
                binding=binding, app_id=principal.app_id, user_id=principal.user_id, registry=registry,
            )
            if (request.app_id, request.user_id, request.target_app_id, request.build_record_id) != (
                principal.app_id, principal.user_id, binding.target_app_id, current["artifact_version_id"]
            ) or not request.request_id or request.request_id in dispatched:
                raise RelayRefusal("unapproved_classifier_source")
            dispatched.add(request.request_id)
            permit = PreRevisionPermit(CLASSIFIER, draft.id, request.request_id)
            token = pre_revision_permit.set({CLASSIFIER.agent: permit})
            try:
                return await route(request)
            except Exception as exc:
                if isinstance(exc, ValidationError):
                    route_failure.extend((error["type"], error["loc"]) for error in exc.errors(
                        include_url=False, include_context=False, include_input=False
                    ))
                else:
                    route_failure.append(type(exc).__name__)
                raise
            finally:
                pre_revision_permit.reset(token)

        scoped.setattr(harness, "route_refinement_request", observe_route)
        coding_failure = []
        allocation = []
        revised = []
        execute = harness.execute_coding_request

        async def observe_execute(coding_request, **kwargs):
            allocated = coding_request.run_build_binding
            record = (await registry.get_app_record(owner_user_id=principal.user_id,
                                                     build_registry_id=binding.build_registry_id))["app"]
            current = record["current_build_run"]
            assert allocated.phase == "refinement" and allocated.build_id != binding.build_id
            assert current["build_id"] == allocated.build_id
            assert coding_request.build_record_id == draft.id
            assert coding_request.user_id == principal.user_id
            assert coding_request.context_seed["request_id"] in prepared
            assert set(coding_request.files) == {"ui/pages/books.yaml"}
            allocation.append("allocated_and_source_bound")
            from mozaiksai.control_plane.implementations.structured_coding_provider import _ProviderCodingPlan
            page = "ui/pages/books.yaml"
            original = coding_request.files[page]
            source_archive = Path(draft.commit_metadata.metadata["artifact_path"])
            source_digest = hashlib.sha256(source_archive.read_bytes()).digest()
            start = original.index("- id: books-heading\n")
            middle = original.index("- id: books-list\n")
            end = original.index("- id: add-book\n")
            replacement = original[middle:end] + original[start:middle]
            authored = _ProviderCodingPlan.model_validate({
                "summary": "Move the heading immediately above the form.",
                "owned_paths": [page],
                "updated_files": [{"path": page, "replacements": [
                    {"old_text": original[start:end], "new_text": replacement}]}],
                "validation_strategy": "skip", "validation_commands": [],
                "start_preview": False, "needs_human_review": True, "rationale": "Fixture layout-only edit.",
            })
            revision_workers = [Worker("auxiliary", "AppRefinement", agent, principal.app_id, principal.user_id,
                                       None, allocated.build_id, binding.target_app_id)
                                for agent in ("DependencyGraphAgent", "CodingWorker")]
            permits = {item.agent: InlinePermit(item, allocated.model_dump(mode="python"), draft.id,
                                                coding_request.context_seed["request_id"])
                       for item in revision_workers}
            assert not inline_manifest.exists()
            pending = inline_manifest.with_suffix(".tmp")
            pending.write_text(json.dumps({"workers": [asdict(item) for item in revision_workers],
                                           "coding_reply": authored.model_dump_json()}))
            pending.replace(inline_manifest)
            token = inline_permits.set(permits)
            try:
                result = await execute(coding_request, **kwargs)
                reason = next((code for code in (
                    "unapproved_model_profile", "unapproved_transport", "Missing bounded dispatch identity",
                ) if code in (result.error or "")), "unclassified")
                allocation.append((result.status, bool(result.metadata.get("build_record_id")), reason))
                if result.metadata.get("build_record_id"):
                    from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
                    child = await store.get_build_record(app_id=binding.target_app_id,
                                                         build_record_id=result.metadata["build_record_id"])
                    assert child.id != draft.id and child.parent_build_record_id == draft.id
                    before, _ = await read_artifact_bundle(draft)
                    after, _ = await read_artifact_bundle(child)
                    assert before.keys() == after.keys()
                    assert {path for path in before if before[path] != after[path]} == {page}
                    assert after[page] == original[:start] + replacement + original[end:]
                    assert before[page] == original
                    assert child.canonical_inputs_version == draft.canonical_inputs_version
                    assert hashlib.sha256(source_archive.read_bytes()).digest() == source_digest
                    from mozaiksai.core.validation.generated_app import (
                        GeneratedAppValidationRequest, validate_generated_app_bundle,
                    )
                    assert validate_generated_app_bundle(GeneratedAppValidationRequest(files=after)).passed
                    from mozaiksai.core.validation.compilation_inputs import resolve_app_compilation_inputs

                    compilation = await resolve_app_compilation_inputs(
                        app_id=binding.target_app_id, build_record_id=child.id,
                        owner_user_id=principal.user_id, build_registry_id=binding.build_registry_id,
                        artifact_store=store,
                    )
                    assert compilation is not None
                    revised.append(child)
                    allocation.append("persisted_scoped_child")
                return result
            except Exception as exc:
                allocation.append((type(exc).__name__, [
                    (Path(frame.filename).name, frame.name, frame.lineno)
                    for frame in traceback.extract_tb(exc.__traceback__)[-5:]
                ]))
                raise
            finally:
                inline_permits.reset(token)

        scoped.setattr(harness, "execute_coding_request", observe_execute)
        scoped.setattr(harness._coding_worker, "_artifact_store", store)
        scoped.setattr(harness._coding_worker._structured_provider, "_config_loader", lambda: bounded_policy)
        scoped.setattr(harness._coding_worker._dependency_graph_agent, "_artifact_store", store)
        scoped.setattr(harness._coding_worker._dependency_graph_agent, "_config_loader", lambda: bounded_policy)
        prepare = harness.prepare_coding_request

        prepared = set()

        async def observe_prepare(coding_request, **kwargs):
            from mozaiksai.control_plane.implementations.refinement_router import RefinementRequest

            request = RefinementRequest.model_validate(coding_request.context_seed["refinement_request"])
            current = await review.load_registered_review_context(
                binding=binding, app_id=principal.app_id, user_id=principal.user_id, registry=registry,
            )
            if (request.request_id not in dispatched or request.request_id in prepared
                    or request.build_record_id != current["artifact_version_id"]
                    or (coding_request.app_id, coding_request.user_id, coding_request.target_app_id) != (
                        principal.app_id, principal.user_id, binding.target_app_id)):
                raise RelayRefusal("unapproved_scope_source")
            prepared.add(request.request_id)
            stages = {worker.agent: PreRevisionPermit(worker, draft.id, request.request_id)
                      for worker in (GRAPH, SCOPE)}
            token = pre_revision_permit.set(stages)
            try:
                return await prepare(coding_request, **kwargs)
            except Exception as exc:
                coding_failure.append(("prepare", type(exc).__name__, [
                    (Path(frame.filename).name, frame.name, frame.lineno)
                    for frame in traceback.extract_tb(exc.__traceback__)[-5:]
                ]))
                if isinstance(exc, ValidationError):
                    coding_failure.append((exc.title, [(item["type"], item["loc"]) for item in exc.errors(
                        include_url=False, include_context=False, include_input=False,
                    )]))
                if isinstance(exc, RelayRefusal):
                    coding_failure.append(next((code for code in (
                        "unapproved_model_profile", "unapproved_transport", "unbound_or_unapproved_model_destination",
                    ) if str(exc) == code), "unclassified_relay"))
                raise

            finally:
                pre_revision_permit.reset(token)

        scoped.setattr(harness, "prepare_coding_request", observe_prepare)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=studio.app), base_url="http://fixture") as client:
            trigger = {
                "build_registry_id": binding.build_registry_id, "trigger_source": "refinement",
                "trigger_payload": {"refinement_request": result["refinement_request"], "coding_request": {"validation_strategy": "skip"}},
            }
            foreign = reading.studio.UserPrincipal(user_id="foreign-fixture-reader", app_id=reading.studio.HOST,
                provider="test", roles=[], scopes=["access_as_user"], raw_claims={}, email=None, name="Fixture Reader")
            scoped.setitem(studio.app.dependency_overrides, studio.require_studio_user, lambda: foreign)
            denied = await client.post("/api/workflows/trigger", json=trigger)
            assert denied.status_code == 404
            assert not dispatched
            scoped.setitem(studio.app.dependency_overrides, studio.require_studio_user, lambda: principal)
            response = await client.post("/api/workflows/trigger", json=trigger)
            assert len(revised) == 1
            saved = revised[0]
            from mozaiksai.core.artifacts.models import resolve_canonical_bundle_entry

            def version_receipt(version):
                return {"artifactId": version.id, "appId": version.app_id,
                        "buildRegistryId": binding.build_registry_id,
                        "parentArtifactId": version.parent_build_record_id,
                        "sha256": resolve_canonical_bundle_entry(version).sha256,
                        "inputs": dict(version.canonical_inputs_version)}

            pair = {"parent": version_receipt(draft), "child": version_receipt(saved)}
            assert pair["child"]["parentArtifactId"] == pair["parent"]["artifactId"]
            assert pair["parent"]["sha256"] != pair["child"]["sha256"]
            if native is not None:
                run_root, _, _, _, _ = native
                registered = (await registry.get_app_record(owner_user_id=principal.user_id,
                                                            build_registry_id=binding.build_registry_id))["app"]
                assert registered["current_build_run"]["artifact_version_id"] == saved.id
                for version, expected in ((draft, pair["parent"]), (saved, pair["child"])):
                    reread = await store.get_build_record(app_id=binding.target_app_id, build_record_id=version.id)
                    assert version_receipt(reread) == expected
                pair_path = run_root / "reading-artifact-pair.json"
            else:
                pair_path = inline_manifest.with_name("reading-artifact-pair.json")
            def private_file(path, flags):
                return os.open(path, flags | os.O_NOFOLLOW, 0o600)

            with open(pair_path, "x", opener=private_file) as stream:
                json.dump(pair, stream)
            accept = await client.post(f"/api/studio/build/artifacts/{saved.id}/accept",
                                       params={"build_registry_id": binding.build_registry_id})
            assert accept.status_code == 409
            assert "validat" in accept.json()["detail"].lower()
            assert (await store.get_build_record(app_id=binding.target_app_id,
                                                build_record_id=saved.id)).lifecycle_status == "draft"
        response_data = response.json()
        detail = response_data.get("detail")
        decision = response_data.get("harness_decision") or {}
        stage_result = (decision.get("decision_type"), len(decision.get("selected_paths") or []),
                        bool(response_data.get("revision_id")))
        known = {
            "Selected imported Genesis source has no accepted owner review": "owner_review_required",
            "Selected refinement artifact not found": "artifact_not_found",
            "Invalid refinement_request": "invalid_request",
            "Refinement classification unavailable": "classification_unavailable",
            "Coding worker unavailable": "coding_preparation_or_execution_unavailable",
            "Surface refinement unavailable": "surface_refinement_unavailable",
        }
        return payload["revision_blockers"], response.status_code, known.get(detail if isinstance(detail, str) else None, "other"), route_failure, coding_failure, stage_result, allocation


@pytest.mark.asyncio
async def run_joined_relay_studio_fixture(tmp_path, monkeypatch, persistence, request):
    manifest, journal = tmp_path/"manifest.json", tmp_path/"ledger.jsonl"
    native = None
    handoff = os.getenv("MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF")
    if handoff:
        native = await reading.prepare_disposable_studio(monkeypatch, Path(handoff))

        async def existing_native_setup(*_):
            return native

        monkeypatch.setattr(reading, "prepare_disposable_studio", existing_native_setup)
        module = sys.modules[__name__]
        native_owner = replace(OWNER, app=reading.studio.HOST, user=reading.studio.USER,
                               build=reading.BINDING["build_id"], target=reading.studio.TARGET)
        monkeypatch.setattr(module, "BINDING", {**reading.BINDING, "refinement_model": "openai"})
        monkeypatch.setattr(module, "OWNER", native_owner)
        for identity in ("CLASSIFIER", "GRAPH", "SCOPE"):
            worker = getattr(module, identity)
            monkeypatch.setattr(module, identity, replace(worker, app=native_owner.app, user=native_owner.user,
                                                         build=native_owner.build, target=native_owner.target))
    concept = reading.blueprint(True)
    concept["agentic_capabilities"] = ["Assemble a reading plan for a private book."]
    def fixture_call(workflow, agent, schema, data):
        if schema is not None:
            models, _ = load_workflow_structured_outputs(workflow)
            data = models[schema].model_validate(data).model_dump_json()
        return {"agent": agent, "schema": schema, "content": data}

    theme = reading.saved_theme()
    calls = [
        fixture_call("ValueEngine", "ValueInterviewAgent", "ValueInterviewResult",
                     {"outcome": "needs_input", "agent_message": "What should readers be able to do?"}),
        fixture_call("ValueEngine", "ValueInterviewAgent", "ValueInterviewResult",
                     {"outcome": "ready", "agent_message": "Readers can save private books and plan when to read them."}),
        fixture_call("ValueEngine", "ResearchAgent", None, EVIDENCE),
        fixture_call("ValueEngine", "GapAnalysisAgent", "ConceptBlueprint", concept),
        fixture_call("ThemeCapture", "ThemeInterviewAgent", "ThemeInterviewResult",
                     {"outcome": "ready", "agent_message": theme["agent_message"]}),
        fixture_call("ThemeCapture", "ThemeAnalysisAgent", None,
                     json.dumps({key: theme[key] for key in ("theme", "fonts", "colors", "shadows", "primitives", "ui")})),
        fixture_call("ThemeCapture", "ThemeConfigAssemblerAgent", "CapturedThemeConfig", theme),
        fixture_call("DesignDocs", "DesignDocsAgent", "DesignDocsBundle", reading.book_bundle()),
        fixture_call("DesignDocs", "DesignDocsAgent", "DesignDocsBundle", plan_bundle()),
        fixture_call("SubscriptionContractDesigner", "ContractDesignerAgent", "SubscriptionContractOutput",
                     reading.subscription_tests._no_contract_output()),
        fixture_call("AgentGenerator", "InterviewAgent", "WorkflowInterviewResult",
                     {"outcome": "ready", "agent_message": "The reviewed reading plan uses private books and saves a private plan."}),
    ]
    workers = [
        {**asdict(OWNER), "agent": call["agent"], "workflow": workflow, "chat": chat}
        for call, (workflow, chat) in zip(calls,
            [("ValueEngine", OWNER.chat)] * 4 + [("ThemeCapture", reading.studio.SOURCE_CHAT)] * 3
            + [("DesignDocs", "reading-design"), ("DesignDocs", "reading-design-plan"),
               ("SubscriptionContractDesigner", "reading-subscription"), ("AgentGenerator", "reading-workflow")], strict=True)
    ]
    from mozaiksai.control_plane.implementations.change_classifier import ChangeClassifierResult

    classifier_reply = ChangeClassifierResult(
        change_class="patch", rationale="Fixture layout-only edit.", confidence=1, signals=[],
    )
    calls.append({"agent": CLASSIFIER.agent, "schema": "ChangeClassifierResult",
                  "content": classifier_reply.model_dump_json()})
    workers.append(asdict(CLASSIFIER))
    from mozaiksai.control_plane.context_graph.assessment import DependencyGraphAssessment
    from mozaiksai.control_plane.contracts import ScopeProposal

    calls.extend([
        {"agent": GRAPH.agent, "schema": "DependencyGraphAssessment", "optional": True,
         "content": DependencyGraphAssessment(recommended_paths=[], test_paths=[]).model_dump_json()},
        {"agent": SCOPE.agent, "schema": "ScopeProposal",
         "content": ScopeProposal(resolution="scoped_files", selected_paths=["ui/pages/books.yaml"],
                                  rationale="Fixture layout edit.", confidence=1,
                                  clarification_question=None, signals=[]).model_dump_json()},
    ])
    workers.extend([asdict(GRAPH), asdict(SCOPE)])
    calls.extend([
        {"agent": "DependencyGraphAgent", "schema": "DependencyGraphAssessment", "optional": True,
         "inline": True, "content": DependencyGraphAssessment(recommended_paths=[], test_paths=[]).model_dump_json()},
        {"agent": "CodingWorker", "schema": "StructuredCodingEdits", "inline": True},
    ])
    # One request per declared fixture turn. SDK and structured-output retries are zero.
    request_limit = len(calls)
    manifest.write_text(json.dumps({"campaign":CAMPAIGN,"workers":workers,"fixture_calls":calls,"request_limit":request_limit,"inline":True}))
    studio, relay = socket.socketpair()
    studio.settimeout(12)
    child = subprocess.Popen(
        [sys.executable,"-B",str(Path(__file__).with_name("relay_qualification.py")),
         str(relay.fileno()),str(manifest),str(journal)],pass_fds=(relay.fileno(),),
        env={"PATH":os.defpath,"PYTHONPATH":os.environ["PYTHONPATH"],"PYTHON_DOTENV_DISABLED":"1",
             "PYTHONDONTWRITEBYTECODE":"1"},stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
    )
    relay.close()
    receipts = []
    error = None
    review_receipts = []
    seeded_parent = {}
    monkeypatch.setenv("MOZAIKS_CHECK_READING_LIST_PREVIEW_ADMISSION", "1")
    app_writer = importlib.import_module("factory_app.workflows.AppGenerator.tools.generate_and_download")
    register = app_writer._register_app_bundle_artifact_version

    async def register_in_fixture(**kwargs):
        from mozaiksai.core.semantics.archive import read_archive_manifest
        from mozaiksai.core.runtime.app.paths import app_bundle_workspace_path

        archive = kwargs["zip_path"]
        read_archive_manifest(archive.read_bytes())
        root = tmp_path / "review-workspace"
        with ZipFile(archive) as saved:
            for member in saved.namelist():
                relative = member.removeprefix(kwargs["bundle_name"] + "/")
                file = root / app_bundle_workspace_path(relative)
                assert file.is_relative_to(root)
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(saved.read(member))
        draft = await register(**{**kwargs, "app_dir": root / "app"})
        if native is not None:
            from reading_list_runner import seed_registered_preview

            run_root, persist, mongo_uri, _, _ = native
            # Seed the exact parent while it is still a registered draft.
            # Normal inline revision may mark it stale after saving the child.
            saved = await seed_registered_preview(
                mongo_uri=mongo_uri, host_app_id=reading.studio.HOST, owner_user_id=reading.studio.USER,
                target_app_id=reading.studio.TARGET, build_registry_id=reading.BINDING["build_registry_id"],
                draft_id=draft.id, persist=persist, store=kwargs["artifact_store"].backend,
            )
            seeded_parent.update(saved)
            handoff_file = run_root / "reading-list-workbench.json"
            fd = os.open(handoff_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(saved, stream)
        review_receipts.append(await review_and_submit(draft, kwargs["artifact_store"], monkeypatch, manifest.with_name("inline-dispatch.json"), native=native))
        return draft

    monkeypatch.setattr(app_writer, "_register_app_bundle_artifact_version", register_in_fixture)
    try:
        with studio.makefile("rwb") as connection:
            async def forward(request):
                return await relay_transport.handle_async_request(request)

            async with httpx.AsyncClient(transport=httpx.MockTransport(forward),trust_env=False) as client:
                with patch.object(llm_config,"_load_raw_config_list",AsyncMock(return_value=[PROFILE])):
                    with install_relay(connection,campaign=CAMPAIGN,endpoint=URL,client=client,receipt=receipts,combine_design_fixture_turn=True) as relay_transport:
                        async def agents_for(workflow, chat):
                            agents = await factory.create_agents(workflow, context_variables={
                                "app_id":OWNER.app, "user_id":OWNER.user, "chat_id":chat, "run_build_binding":BINDING,
                            })
                            for agent in agents.values():
                                bridge = agent._mozaiks_context_bridge
                                bridge._bind_run((workflow,OWNER.app,chat),bridge._authority_policy)
                            return agents

                        async def joined_reply(workflow, agent_name, input_text, data, schema_name=None):
                            chat = OWNER.chat if workflow == "ValueEngine" else reading.studio.SOURCE_CHAT
                            agents = await agents_for(workflow,chat)
                            if agent_name == "ResearchAgent":
                                interview = agents["ValueInterviewAgent"]
                                opening = ModelRequest.ensure_request(["Start the Reading List interview."])
                                first = await interview.resume(opening)
                                out = await first.content(retries=0)
                                assert out.outcome == "needs_input"
                                brief = ModelRequest.ensure_request(["Private Reading List with owner-only books and a short plan. " + EVIDENCE])
                                continued = await interview.resume(opening,ModelResponse(ModelMessage(out.model_dump_json())),brief)
                                ready = await continued.content(retries=0)
                                assert ready.outcome == "ready"
                                return (await agents[agent_name].resume(opening,ModelResponse(ModelMessage(out.model_dump_json())),brief)).body
                            if agent_name == "GapAnalysisAgent":
                                result = await agents[agent_name].ask(input_text)
                                return (await result.content(retries=0)).model_dump(mode="json")
                            if workflow == "ThemeCapture":
                                interview = await agents["ThemeInterviewAgent"].ask(input_text)
                                direction = await interview.content(retries=0)
                                assert direction.outcome == "ready"
                                analysis = await agents["ThemeAnalysisAgent"].ask(direction.agent_message)
                                assembled = await agents[agent_name].ask(analysis.body)
                                return (await assembled.content(retries=0)).model_dump(mode="json")
                            raise AssertionError("Attempted to bypass an unqualified stage")

                        async def design_reply(concept, bundle):
                            assert EVIDENCE in json.dumps(concept)
                            chat = "reading-design-plan" if any(
                                surface["surface_id"] == "reading_plan"
                                for surface in bundle["surface_map"]["surfaces"]
                            ) else "reading-design"
                            assert bundle == (plan_bundle() if chat == "reading-design-plan" else reading.book_bundle())
                            agents = await agents_for("DesignDocs", chat)
                            result = await agents["DesignDocsAgent"].ask(json.dumps({"concept_blueprint": concept}))
                            return (await result.content(retries=0)).model_dump(mode="json")

                        monkeypatch.setattr(reading, "reply", joined_reply)
                        monkeypatch.setattr(reading, "get_typed_candidate", design_reply)
                        subscription = importlib.import_module(
                            "factory_app.workflows.SubscriptionContractDesigner.tools.save_subscription_contract"
                        )
                        save_contract = subscription.save_subscription_contract

                        async def relay_contract(context):
                            agents = await agents_for("SubscriptionContractDesigner", "reading-subscription")
                            result = await agents["ContractDesignerAgent"].ask("Assess the reviewed Reading List design for a subscription contract.")
                            context.set("structured_output", (await result.content(retries=0)).model_dump(mode="json"))
                            fixture_store = importlib.import_module("mozaiksai.core.artifacts").get_artifact_store
                            # The worker loads an isolated module alias. Bind its existing
                            # validator to the same disposable repository as the fixture.
                            validator = save_contract.__globals__["subscription_design_context"]
                            with patch.dict(validator.__globals__, {"get_artifact_store": fixture_store}):
                                saved = await save_contract(context)
                            assert saved["success"], saved.get("review_status")
                            agents = await agents_for("AgentGenerator", "reading-workflow")
                            interview = await agents["InterviewAgent"].ask(
                                "Use the approved Reading List design to assess the reading-plan workflow."
                            )
                            assert (await interview.content(retries=0)).outcome == "ready"
                            return saved

                        monkeypatch.setattr(subscription, "save_subscription_contract", relay_contract)
                        try:
                            await reading.test_reading_list_reaches_reviewed_design(
                                monkeypatch, persistence, tmp_path, True, request,
                                seeded_parent=seeded_parent if native is not None else None,
                            )
                        except Exception as failure:
                            error = failure
    finally:
        studio.close()
        try:
            _, stderr = child.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=6)
            pytest.fail("Isolated relay did not terminate")
    assert child.returncode==0, f"Relay child failed ({bool(stderr)})"
    assert receipts, f"No request reached the relay ({type(error).__name__})"
    diagnostic = (repr(receipts[7:]), type(error).__name__, [(Path(frame.filename).name, frame.lineno) for frame in traceback.extract_tb(error.__traceback__)[-4:]] if error else [])
    if error is not None:
        raise error.with_traceback(error.__traceback__)
    assert len(review_receipts) == 1
    blockers, status, code, classifier_errors, coding_errors, stage_result, allocation = review_receipts[0]
    assert not blockers and not classifier_errors and not coding_errors
    assert (status, stage_result) == (200, ("auto_patch", 1, False))
    assert allocation == ["allocated_and_source_bound", ("planned", True, "unclassified"), "persisted_scoped_child"]
    assert [(item["agent"], item["status"]) for item in receipts] == [(call["agent"], 200) for call in calls]
    rows = [json.loads(row) for row in journal.read_text().splitlines()]
    attempts = [row for row in rows if row["phase"] == "attempt"]
    assert len(attempts) == len(calls)
    assert [row.get("inline_revision") for row in attempts[:-2]] == [None] * (len(calls) - 2)
    inline_revision = attempts[-1]["inline_revision"]
    assert inline_revision.startswith("build_") and inline_revision != OWNER.build
    assert attempts[-2]["inline_revision"] == inline_revision
    assert all(row["carried_nusd"] == PRIOR_RESERVATION for row in attempts)
    assert attempts[-1]["held_nusd"] < CAMPAIGN_CEILING - PRIOR_RESERVATION


def registration_failure(exc):
    """Return only a fixed phase, exception category, and fixture line number."""
    allowed_types = {"AssertionError", "ValueError", "RuntimeError", "TypeError", "AttributeError",
                     "KeyError", "ModuleNotFoundError", "RelayRefusal", "ValidationError", "FixtureLookupError"}
    category = type(exc).__name__
    category = category if category in allowed_types else "OtherError"
    for frame in reversed(traceback.extract_tb(exc.__traceback__)):
        name = Path(frame.filename).name
        if name == "test_joined_relay_studio.py":
            phase = {
                "review_and_submit": "review_and_child_readback",
                "observe_execute": "inline_child_save",
                "register_in_fixture": "parent_registration",
                "run_joined_relay_studio_fixture": "joined_receipts",
                "relay_contract": "subscription_save",
                "design_reply": "design_reply",
                "joined_reply": "model_fixture",
            }.get(frame.name, "joined_fixture")
        elif name == "test_reading_list_build_handoff.py":
            phase = "native_setup" if frame.name == "prepare_disposable_studio" else "native_artifact_fixture"
        elif name == "reading_list_runner.py":
            phase = "parent_preview_registration"
        elif name == "reading_list_chat.py":
            phase = "parent_chat_seed"
        elif name == "reading_list_mongo.py":
            phase = "private_plan_persistence"
        else:
            continue
        return phase, category, frame.lineno
    return "unknown", category, 0


@pytest.mark.asyncio
async def test_joined_relay_studio_fixture_boundary(tmp_path, monkeypatch, persistence, request):
    try:
        await run_joined_relay_studio_fixture(tmp_path, monkeypatch, persistence, request)
    except Exception as exc:
        if not os.getenv("MOZAIKS_READING_LIST_DISPOSABLE_OWNER_HANDOFF"):
            raise
        phase, category, line = registration_failure(exc)
        cause = "unspecified"
        if phase == "parent_chat_seed" and category == "ValueError":
            candidate = str(exc).removeprefix("reading_parent_seed=")
            if candidate in {"missing_record", "wrong_owner", "wrong_app", "wrong_artifact_type",
                             "wrong_registered_status", "wrong_source_workflow", "missing_source_chat",
                             "stored_record_changed"}:
                cause = candidate
        raise RuntimeError(
            f"reading_registration_failure phase={phase} category={category} site={line} cause={cause}"
        ) from None


def test_registration_failure_limits_output_to_safe_metadata():
    try:
        raise AssertionError("fixture contents must not be included")
    except AssertionError as exc:
        phase, category, line = registration_failure(exc)
    assert (phase, category) == ("joined_fixture", "AssertionError") and line > 0


def test_classifier_permit_rejects_foreign_and_replayed_usage():
    permit = PreRevisionPermit(CLASSIFIER, "saved-draft", "server-dispatch")
    usage = SimpleNamespace(
        _execution_kind="auxiliary", _agent_name="ChangeClassifier",
        _context_variables={"app_id": CLASSIFIER.app, "user_id": CLASSIFIER.user},
    )
    assert permit.authorize(usage) == CLASSIFIER
    for attribute, value in [
        ("_agent_name", "ScopeProposer"),
        ("_context_variables", {"app_id": CLASSIFIER.app, "user_id": "foreign"}),
        ("_context_variables", {**usage._context_variables, "run_build_binding": reading.BINDING}),
    ]:
        foreign = SimpleNamespace(**{**vars(usage), attribute: value})
        with pytest.raises(RelayRefusal, match="unapproved_pre_revision_dispatch"):
            permit.authorize(foreign)
    permit.used = True
    with pytest.raises(RelayRefusal, match="unapproved_pre_revision_dispatch"):
        permit.authorize(usage)


def test_inline_permit_requires_exact_revision_and_worker():
    run = {**reading.BINDING, "phase": "refinement", "build_id": "allocated-fixture-revision"}
    worker = replace(CLASSIFIER, workflow="AppRefinement", agent="CodingWorker", chat=None, build=run["build_id"])
    permit = InlinePermit(worker, run, "saved-fixture-source", "server-dispatch")
    data = {"app_id": worker.app, "user_id": worker.user, "run_build_binding": run}
    usage = SimpleNamespace(_execution_kind="auxiliary", _agent_name=worker.agent, _context_variables=data)
    assert permit.authorize(usage) == worker
    for replacement in (
        {"_agent_name": "DependencyGraphAgent"},
        {"_context_variables": {**data, "run_build_binding": {**run, "build_id": "other-revision"}}},
        {"_context_variables": {**data, "chat_id": "unrelated-chat"}},
        {"_context_variables": {**data, "user_id": "foreign-reader"}},
    ):
        with pytest.raises(RelayRefusal, match="unapproved_inline_dispatch"):
            permit.authorize(SimpleNamespace(**{**vars(usage), **replacement}))
    permit.used = True
    with pytest.raises(RelayRefusal, match="unapproved_inline_dispatch"):
        permit.authorize(usage)


@pytest.mark.asyncio
async def test_explicit_and_saved_bounded_selection(monkeypatch):
    from ag2 import Agent

    captured = []

    def construct(*args, config, **kwargs):
        captured.append((config.model, config.base_url, config.max_completion_tokens, config.max_retries))
        return Agent(*args, config=config, **kwargs)

    monkeypatch.setattr(factory, "Agent", construct)
    with patch.object(llm_config, "_load_raw_config_list", AsyncMock(return_value=[PROFILE])):
        for selection in (
            {"context_variables": {"run_build_binding": BINDING}},
            {"workflow_model": f"openai:{MODEL}"},
        ):
            captured.clear()
            await factory.create_agents("ValueEngine", **selection)
            assert captured and set(captured) == {(MODEL, URL, OUTPUT, 0)}
    with patch.object(llm_config, "_load_raw_config_list", AsyncMock(return_value=[])):
        captured.clear()
        with pytest.raises(ValueError):
            await factory.create_agents("ValueEngine", workflow_model=f"openai:{MODEL}")
        assert not captured


def test_parent_seed_guard_keeps_ownership_type_and_lifecycle_checks():
    from reading_list_chat import validate_seed_parent

    binding = SimpleNamespace(target_app_id="fixture-app")
    values = dict(app_id="fixture-app", build_family="app_bundle", lifecycle_status="draft",
                  source_workflow="AppGenerator", source_chat_id="fixture-chat",
                  commit_metadata=SimpleNamespace(author_user_id="fixture-owner"))
    draft = SimpleNamespace(**values)
    # Separate objects with the same saved values represent the normal reread.
    validate_seed_parent(SimpleNamespace(**values), draft, binding, "fixture-owner")
    for field, value, code in (
        ("commit_metadata", SimpleNamespace(author_user_id="other"), "wrong_owner"),
        ("build_family", "workflow_bundle", "wrong_artifact_type"),
        ("lifecycle_status", "stale", "wrong_registered_status"),
    ):
        wrong = SimpleNamespace(**{**values, field: value})
        with pytest.raises(ValueError, match=f"reading_parent_seed={code}"):
            validate_seed_parent(wrong, wrong, binding, "fixture-owner")
    for stored, code in (
        (None, "missing_record"),
        (SimpleNamespace(**{**values, "lifecycle_status": "stale"}), "stored_record_changed"),
    ):
        with pytest.raises(ValueError, match=f"reading_parent_seed={code}"):
            validate_seed_parent(stored, draft, binding, "fixture-owner")
