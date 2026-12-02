"""Tests for generate_and_download reading from workflow_bundle_results (task batch output)."""

from __future__ import annotations

import asyncio
import copy
import zipfile
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml


def _load_generate_and_download_module():
    return import_module("factory_app.workflows.AgentGenerator.tools.generate_and_download")


generate_and_download_module = _load_generate_and_download_module()
workflow_quality_gate_module = import_module(
    "factory_app.workflows.AgentGenerator.tools.workflow_quality_gate"
)


class _Context:
    def __init__(self, initial=None) -> None:
        self.data = {
            "run_build_binding": {
                "build_registry_id": "registry_fixture", "target_app_id": "target-app",
                "build_id": "build-1", "phase": "genesis",
            },
            **dict(initial or {}),
        }

    def set(self, key, value) -> None:
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)


def _make_bundle_results(workflows: list[dict]) -> dict:
    """Build a workflow_bundle_results dict as the task batch executor would."""
    results = {}
    for _i, wf in enumerate(workflows):
        task_id = wf["workflow_name"].lower().replace(" ", "_")
        results[task_id] = {
            "workflow_name": wf["workflow_name"],
            "pattern_id": wf.get("pattern_id", 1),
            "pattern_name": wf.get("pattern_name", "Pipeline"),
            "agent_message": "Generated successfully.",
            "files": wf.get("files", []),
            "_task_id": task_id,
            "_worker_agent": "WorkflowBundleBuilderAgent",
        }
    results["_meta"] = {"batch_id": "workflow_generation_tasks", "task_count": len(workflows)}
    return results


def _registry_context(results: dict, pack_name: str, *, workflows_spec: list[dict] | None = None) -> dict:
    entries = [value for key, value in results.items() if not key.startswith("_")]
    specs = workflows_spec or [{"name": entry["workflow_name"], "depends_on": []} for entry in entries]
    by_name = {item["name"]: item for item in specs}
    return {
        "workflows_spec": specs,
        "workflow_registry": {
            "pack_name": pack_name, "version": 3, "artifact_dependency_graph": {},
            "workflows": [{
                "id": entry["workflow_name"],
                "startup_mode": yaml.safe_load(next(
                    item["content"] for item in entry["files"] if item["filename"] == "orchestrator.yaml"
                ))["workflow_startup_mode"],
                "dependencies": by_name[entry["workflow_name"]].get("depends_on") or [],
            } for entry in entries],
            "entrypoints": [], "workflow_sequences": [], "transitions": [],
        },
    }


def _minimal_workflow_files(
    workflow_name: str,
    *,
    startup_mode: str = "AgentDriven",
    triggers: list[dict] | None = None,
    include_task_batches: bool = False,
) -> list[dict[str, str]]:
    agents = ["PlannerAgent", "WorkerAgent", "ReviewerAgent"]
    context_definitions = {
        "tenant_id": {"type": "string", "source": {"type": "state", "default": None}},
        "app_id": {"type": "string", "source": {"type": "state", "default": None}},
        "user_id": {"type": "string", "source": {"type": "state", "default": None}},
    }
    if include_task_batches:
        context_definitions["review_tasks_results"] = {
            "type": "array",
            "source": {"type": "state", "default": []},
        }
        context_definitions["review_tasks_status"] = {
            "type": "object",
            "source": {"type": "state", "default": {}},
        }
    files = {
        "orchestrator.yaml": f"""
schema_version: mozaiks.orchestrator.v1
workflow_name: {workflow_name}
max_turns: 4
human_in_the_loop: false
workflow_startup_mode: {startup_mode}
orchestration_pattern: ag2_network
initial_agent: PlannerAgent
initial_message: Run the generated workflow.
triggers: {triggers or [{"type": "chat", "description": "Start the generated workflow."}]}
""",
        "agents.yaml": "\n".join(
            [
                "agents:",
                *[
                    f"  - name: {agent}\n    system_message: {agent} executes workflow work.\n"
                    "    structured_outputs_required: false"
                    for agent in agents
                ],
            ]
        )
        + "\n",
        "transition_graph.yaml": """
transition_rules:
  - source_agent: PlannerAgent
    target_agent: terminate
    transition_type: after_turn
""",
        "context_variables.yaml": (
            "definitions:\n"
            + "\n".join(
                f"  {name}:\n    type: {definition['type']}\n    source:\n"
                f"      type: {definition['source']['type']}\n"
                f"      default: {definition['source']['default']!r}"
                for name, definition in context_definitions.items()
            )
            + "\nagents:\n  PlannerAgent:\n    variables:\n      - tenant_id\n      - app_id\n      - user_id\n"
        ),
        "structured_outputs.yaml": """
models: {}
schema_version: mozaiks.structured_outputs.v1
registry:
  PlannerAgent: null
  WorkerAgent: null
  ReviewerAgent: null
""",
        "tools.yaml": "tools: []\nlifecycle_tools: []\n",
        "middleware.yaml": "prompt_middleware: []\n",
        "ui_config.yaml": "visual_agents: []\n",
    }
    if include_task_batches:
        files["extended_orchestration/task_batches.yaml"] = """
version: 1
conveyors:
  - id: review_tasks
    decomposition_agent: PlannerAgent
    execution_agents:
      - WorkerAgent
      - ReviewerAgent
    concurrency: 2
    require_owned_paths: false
"""
    return [
        {"filename": filename, "content": content}
        for filename, content in files.items()
    ]


def _priced_workflow_contract() -> dict:
    return {
        "contract_required": True,
        "selected_features_by_plan": {"free": [], "pro": ["workflow.premium_report"]},
        "subscription_config_file": {
            "schema_version": "mozaiks.subscriptions.v1",
            "label": "Report plans",
            "default_plan_id": "free",
            "plans": [
                {"plan_id": "free", "label": "Free", "capabilities": []},
                {"plan_id": "pro", "label": "Pro", "capabilities": ["feature.workflow.premium_report"]},
            ],
        },
        "workflow_contract_updates": [{
            "design_surface_id": "premium_report",
            "capability_id": "feature.workflow.premium_report",
            "workflow_name": None,
        }],
    }


def _module_pricing_contract() -> dict:
    return {
        "contract_required": True,
        "selected_features_by_plan": {"free": [], "pro": ["module.tasks.create_task"]},
        "subscription_config_file": {"plans": [
            {"plan_id": "free", "capabilities": []},
            {"plan_id": "pro", "capabilities": ["feature.module.tasks.create_task"]},
        ]},
        "module_contract_updates": [{
            "module_id": "tasks", "action_id": "create_task",
            "entitlement_gate": "feature.module.tasks.create_task",
        }],
        "workflow_contract_updates": [],
    }


def _priced_workflow_design() -> dict:
    return {
        "concept_blueprint": {"agentic_capabilities": ["Process premium reports"]},
        "design_surface_map": {"surfaces": [{
            "surface_id": "premium_report", "surface_kind": "workflow", "owner": "app",
        }]},
    }


@pytest.mark.parametrize("export_result", ["not_requested", {"success": True}, {"success": False}, None, "exception"])
def test_generate_and_download_writes_bundle_files_and_creates_zip(
    monkeypatch, tmp_path: Path, export_result,
) -> None:
    """generate_and_download writes WorkflowBundleBuilderOutput files to disk and zips them."""
    files = _minimal_workflow_files("ReviewWorkflow")
    tools_file = next(item for item in files if item["filename"] == "tools.yaml")
    tools_file["content"] = yaml.safe_dump({"tools": [{
        "agent": "PlannerAgent", "file": "tools/total.py", "function": "total", "tool_type": "Agent_Tool",
    }]})
    files.append({"filename": "tools/total.py", "content": (
        "async def total(values: list[int]) -> dict:\n    return {'total': sum(values)}\n"
    )})
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "ReviewWorkflow",
            "files": files,
        }
    ])

    context = _Context(
        {
            "chat_id": "chat-1",
            "app_id": "app-1",
            "workflow_name": "AgentGenerator",
            "user_id": "user-1",
            "pack_name": "ReviewWorkflow",
            "artifact_version_id": "av_1",
            "is_multi_workflow": False,
            "workflow_bundle_results": bundle_results,
            **_registry_context(bundle_results, "ReviewWorkflow"),
        }
    )

    # Redirect output to tmp_path
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))    monkeypatch.setattr(generate_and_download_module, "record_workflow_export", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "record_workflow_artifacts", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_api_url", lambda app_id: f"https://api.test/{app_id}")
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_websocket_url", lambda app_id: f"wss://ws.test/{app_id}")
    monkeypatch.setattr(
        generate_and_download_module,
        "_register_workflow_bundle_artifact_version",
        AsyncMock(return_value=type("AV", (), {"id": "av_1"})()),
    )
    monkeypatch.setattr(
        generate_and_download_module,
        "use_ui_tool",
        AsyncMock(return_value={
            "status": "completed", "data": {}, "agentContext": {},
            **({"action": "export_to_github"} if export_result != "not_requested" else {}),
        }),
    )
    monkeypatch.setattr(generate_and_download_module, "export_agent_workflow_to_github", AsyncMock(
        return_value=export_result,
        side_effect=TimeoutError("export timed out") if export_result == "exception" else None,
    ))

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Workflow bundle ready.",
            context_variables=context,
        )
    )

    succeeded = export_result in ("not_requested", {"success": True})
    assert result["status"] == ("success" if succeeded else "error")
    assert result["outcome"] == ("ready" if succeeded else "blocked")
    assert context.data["workflow_bundle_validation_status"] == "passed"
    download_payload = generate_and_download_module.use_ui_tool.call_args.kwargs["payload"]
    assert download_payload["artifact_version_id"] == "av_1"
    assert download_payload["build_registry_id"] == context.get("run_build_binding")["build_registry_id"]
    assert download_payload["app_id"] == "app-1"
    assert len(result["ui_files"]) == 1
    zip_entry = result["ui_files"][0]
    assert zip_entry["type"] == "zip"
    assert "ReviewWorkflow" in zip_entry["name"]

    zip_path = Path(zip_entry["path"])
    assert zip_path.exists()
    assert zip_path.parent == tmp_path / "generated" / "workflows" / "target-app" / "build-1"
    assert (zip_path.parent / "ReviewWorkflow" / "orchestrator.yaml").exists()
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert any("orchestrator.yaml" in n for n in names)
    assert any("agents.yaml" in n for n in names)

    from mozaiksai.core.workflow.workflow_manager import UnifiedWorkflowManager

    monkeypatch.setattr(UnifiedWorkflowManager, "_instance", None)
    manager = UnifiedWorkflowManager(workflows_base_path=str(zip_path.parent))
    info = manager.get_workflow_info("ReviewWorkflow")
    assert info["status"] == "loaded", info["error"]

    from mozaiksai.core.workflow.agents import tools as runtime_tools

    monkeypatch.setattr(runtime_tools, "workflow_manager", manager)
    loaded_tools = runtime_tools.load_agent_tool_functions("ReviewWorkflow")
    assert len(loaded_tools["PlannerAgent"]) == 1
    assert asyncio.run(loaded_tools["PlannerAgent"][0](values=[2, 3, 5])) == {"total": 10}


def test_module_pricing_contract_does_not_change_workflow_metadata(
    monkeypatch, tmp_path: Path,
) -> None:
    from factory_app.workflows.AppGenerator.tools.hook_workflow_integration_contract import (
        inject_workflow_integration_contract,
    )

    contract = _module_pricing_contract()
    results = _make_bundle_results([{
        "workflow_name": "PricedWorkflow", "files": _minimal_workflow_files("PricedWorkflow"),
    }])
    context = _Context({
        **_registry_context(results, "PricedWorkflow", workflows_spec=[{"name": "PricedWorkflow", "design_surface_id": "premium_report"}]),
        **_priced_workflow_design(),
        "chat_id": "chat-priced", "app_id": "app-priced", "user_id": "user-priced",
        "pack_name": "PricedWorkflow", "subscription_contract": contract,
        "workflows_spec": [{"name": "PricedWorkflow", "design_surface_id": "premium_report"}],
        "workflow_bundle_results": _make_bundle_results([{
            "workflow_name": "PricedWorkflow",
            "files": _minimal_workflow_files("PricedWorkflow"),
        }]),
    })
    registration = AsyncMock(return_value=type("BuildRecord", (), {"id": "av_priced"})())
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", registration)
    monkeypatch.setattr(generate_and_download_module, "record_workflow_export", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "record_workflow_artifacts", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_api_url", lambda app_id: "https://api.test")
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_websocket_url", lambda app_id: "wss://ws.test")
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", AsyncMock(return_value={
        "status": "completed", "data": {}, "agentContext": {},
    }))

    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
        agent_message="Done.", context_variables=context,
    ))

    assert result["status"] == "success"
    metadata = context.get("workflow_integration_metadata")
    assert metadata["workflows"] == [{
        "workflow_name": "PricedWorkflow",
        "capability_id": "priced-workflow",
        "startup_mode": "AgentDriven",
        "trigger_events": [],
        "launch_context_variables": {},
    }]
    assert metadata == {
        **registration.await_args.kwargs["workflow_integration_metadata"],
        "source_artifact_version_id": "av_priced",
    }
    assert context.get("generated_workflow_capability_id") == "priced-workflow"

    class AppPlanAgent:
        name = "AppPlanAgent"
        system_message = "Base prompt."
        context_variables = context

        def update_system_message(self, value):
            self.system_message = value

    agent = AppPlanAgent()
    inject_workflow_integration_contract(agent, [])
    assert "capability_id  : priced-workflow" in agent.system_message
    assert "workflow_name  : PricedWorkflow" in agent.system_message


def test_workflow_pricing_contract_blocks_export_before_ui(
    monkeypatch, tmp_path: Path,
) -> None:
    context = _Context({
        **_priced_workflow_design(),
        "chat_id": "chat-priced-blocked", "app_id": "app-priced-blocked", "user_id": "user-priced",
        "pack_name": "PricedWorkflow", "subscription_contract": _priced_workflow_contract(),
        "workflows_spec": [{"name": "PricedWorkflow", "design_surface_id": "premium_report"}],
        "workflow_bundle_results": _make_bundle_results([{
            "workflow_name": "PricedWorkflow",
            "files": _minimal_workflow_files("PricedWorkflow"),
        }]),
    })
    ui = AsyncMock()
    registration = AsyncMock()
    generated_root = tmp_path / "generated"
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(generated_root))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui)
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", registration)

    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
        agent_message="Done.", context_variables=context,
    ))

    assert result["status"] == "blocked"
    assert "Re-run SubscriptionContractDesigner" in "\n".join(result["validation_errors"])
    assert context.get("workflow_bundle_validation_status") == "failed"
    assert not generated_root.exists()
    ui.assert_not_awaited()
    registration.assert_not_awaited()


@pytest.mark.parametrize("filename", ["orchestrator.yaml", "structured_outputs.yaml"])
@pytest.mark.parametrize("mutation", ["missing", "null", "unknown", "whitespace"])
def test_workflow_quality_gate_rejects_invalid_document_versions_without_mutating_input(
    filename: str, mutation: str,
) -> None:
    entries = [{"workflow_name": "ReviewWorkflow", "files": _minimal_workflow_files("ReviewWorkflow")}]
    assert workflow_quality_gate_module.validate_workflow_bundle_structure(bundle_entries=entries)["valid"]
    selected = next(item for item in entries[0]["files"] if item["filename"] == filename)
    document = yaml.safe_load(selected["content"])
    if mutation == "missing":
        del document["schema_version"]
    elif mutation == "null":
        document["schema_version"] = None
    elif mutation == "unknown":
        document["schema_version"] = "mozaiks.unsupported.v99"
    else:
        document["schema_version"] = f" {document['schema_version']} "
    selected["content"] = yaml.safe_dump(document, sort_keys=False)
    before = copy.deepcopy(entries)

    report = workflow_quality_gate_module.validate_workflow_bundle_structure(bundle_entries=entries)

    assert report["valid"] is False
    assert len(report["errors"]) == 1
    assert filename in report["errors"][0]
    assert "schema_version" in report["errors"][0]
    assert entries == before


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("agents.yaml", "agents: [{name: PlannerAgent, system_message: Plan work.}]"),
        ("agents.yaml", "[]"),
        ("tools.yaml", "tools: [{name: invented_tool}]"),
        ("middleware.yaml", "prompt_middleware: [unknown_hook]"),
        ("ui_config.yaml", "visual_agents: PlannerAgent"),
        ("context_variables.yaml", "definitions: {ready: {type: invented}}"),
        ("a2a.yaml", "agents: [unknown_agent]"),
    ],
)
def test_workflow_quality_gate_rejects_runtime_invalid_documents(filename, content) -> None:
    files = [item for item in _minimal_workflow_files("ReviewWorkflow") if item["filename"] != filename]
    files.append({"filename": filename, "content": content})

    report = workflow_quality_gate_module.validate_workflow_bundle_structure(
        bundle_entries=[{"workflow_name": "ReviewWorkflow", "files": files}],
    )

    assert not report["valid"]
    assert any(filename in error for error in report["errors"])


def test_workflow_quality_gate_rejects_undeclared_context_references() -> None:
    files = _minimal_workflow_files("ReviewWorkflow")
    context_file = next(item for item in files if item["filename"] == "context_variables.yaml")
    payload = yaml.safe_load(context_file["content"])
    payload["agents"]["PlannerAgent"]["variables"].append("missing_state")
    context_file["content"] = yaml.safe_dump(payload)

    report = workflow_quality_gate_module.validate_workflow_bundle_structure(
        bundle_entries=[{"workflow_name": "ReviewWorkflow", "files": files}],
    )

    assert not report["valid"]
    assert any("missing_state" in error for error in report["errors"])


@pytest.mark.parametrize("filename", ["agents.json", "tools.yml", "agents.yaml.j2", "agents.yaml"])
def test_workflow_quality_gate_rejects_ambiguous_file_outputs(filename) -> None:
    files = _minimal_workflow_files("ReviewWorkflow")
    files.append({"filename": filename, "content": "{}"})

    report = workflow_quality_gate_module.validate_workflow_bundle_structure(
        bundle_entries=[{"workflow_name": "ReviewWorkflow", "files": files}],
    )

    assert not report["valid"]
    assert any(filename in error for error in report["errors"])


@pytest.mark.parametrize(
    "implementation",
    [None, "async def run(:", "return 1\n", "async def other():\n    return 1\n",
     "async def run():\n    raise NotImplementedError\n", "async def run():\n    pass\n",
     "async def run():\n    ...\n"],
)
def test_workflow_quality_gate_rejects_unfinished_tools(implementation) -> None:
    files = _minimal_workflow_files("ReviewWorkflow")
    tools = next(item for item in files if item["filename"] == "tools.yaml")
    tools["content"] = yaml.safe_dump({"tools": [{
        "agent": "PlannerAgent", "file": "tools/run.py", "function": "run", "tool_type": "Agent_Tool",
    }]})
    if implementation is not None:
        files.append({"filename": "tools/run.py", "content": implementation})

    report = workflow_quality_gate_module.validate_workflow_bundle_structure(
        bundle_entries=[{"workflow_name": "ReviewWorkflow", "files": files}],
    )

    assert not report["valid"]
    assert any("tools/run.py" in error for error in report["errors"])


def test_generate_and_download_blocks_unversioned_document_before_packaging(monkeypatch, tmp_path: Path) -> None:
    files = _minimal_workflow_files("ReviewWorkflow")
    selected = next(item for item in files if item["filename"] == "structured_outputs.yaml")
    document = yaml.safe_load(selected["content"])
    del document["schema_version"]
    selected["content"] = yaml.safe_dump(document, sort_keys=False)
    bundle_results = _make_bundle_results([{"workflow_name": "ReviewWorkflow", "files": files}])
    before = copy.deepcopy(bundle_results)
    context = _Context({
        "chat_id": "chat-version-blocked", "app_id": "app-version-blocked",
        "user_id": "user-version-blocked", "pack_name": "ReviewWorkflow",
        "workflow_bundle_results": bundle_results,
    })
    generated_root = tmp_path / "generated"
    ui_mock = AsyncMock()
    registration_mock = AsyncMock()
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(generated_root))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui_mock)
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", registration_mock)

    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
        agent_message="Workflow bundle ready.", context_variables=context,
    ))

    assert result["status"] == "blocked"
    assert context.data["workflow_bundle_validation_status"] == "failed"
    assert any("structured_outputs.yaml" in error and "schema_version" in error for error in result["validation_errors"])
    assert bundle_results == before
    assert not generated_root.exists()
    ui_mock.assert_not_awaited()
    registration_mock.assert_not_awaited()


def test_generate_and_download_multi_workflow_pack_zips_all_bundles(
    monkeypatch, tmp_path: Path
) -> None:
    """Multi-workflow packs write all bundles into a single zip."""
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "OnboardingWorkflow",
            "files": _minimal_workflow_files("OnboardingWorkflow"),
        },
        {
            "workflow_name": "NotificationWorkflow",
            "files": _minimal_workflow_files("NotificationWorkflow"),
        },
    ])

    context = _Context(
        {
            "chat_id": "chat-2",
            "app_id": "app-2",
            "user_id": "user-2",
            "pack_name": "UserPlatformPack",
            "is_multi_workflow": True,
            "workflow_bundle_results": bundle_results,
            **_registry_context(bundle_results, "UserPlatformPack"),
        }
    )

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))    monkeypatch.setattr(generate_and_download_module, "record_workflow_export", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "record_workflow_artifacts", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_api_url", lambda app_id: f"https://api.test/{app_id}")
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_websocket_url", lambda app_id: f"wss://ws.test/{app_id}")
    monkeypatch.setattr(
        generate_and_download_module,
        "_register_workflow_bundle_artifact_version",
        AsyncMock(return_value=type("AV", (), {"id": "av_2"})()),
    )
    monkeypatch.setattr(
        generate_and_download_module,
        "use_ui_tool",
        AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}}),
    )

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Pack bundle ready.",
            context_variables=context,
        )
    )

    assert result["status"] == "success"
    zip_entry = result["ui_files"][0]
    assert "UserPlatformPack" in zip_entry["name"]

    with zipfile.ZipFile(Path(zip_entry["path"])) as zf:
        names = zf.namelist()
    assert any("OnboardingWorkflow" in n for n in names)
    assert any("NotificationWorkflow" in n for n in names)


def test_generate_and_download_returns_error_when_bundle_results_missing(
    monkeypatch, tmp_path: Path
) -> None:
    """Returns an error when workflow_bundle_results is absent from context."""
    context = _Context(
        {
            "chat_id": "chat-3",
            "app_id": "app-3",
            "user_id": "user-3",
        }
    )

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Bundle ready.",
            context_variables=context,
        )
    )

    assert result["status"] == "error"
    assert "workflow_bundle_results" in result["message"].lower()


def test_generate_and_download_skips_meta_key(monkeypatch, tmp_path: Path) -> None:
    """The _meta key in workflow_bundle_results is ignored when writing files."""
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "SimpleWorkflow",
            "files": _minimal_workflow_files("SimpleWorkflow"),
        }
    ])

    context = _Context(
        {
            "chat_id": "chat-4",
            "app_id": "app-4",
            "user_id": "user-4",
            "pack_name": "SimpleWorkflow",
            "workflow_bundle_results": bundle_results,
            **_registry_context(bundle_results, "SimpleWorkflow"),
        }
    )

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))    monkeypatch.setattr(generate_and_download_module, "record_workflow_export", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "record_workflow_artifacts", AsyncMock())
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_api_url", lambda app_id: "https://api.test")
    monkeypatch.setattr(generate_and_download_module, "resolve_agent_websocket_url", lambda app_id: "wss://ws.test")
    monkeypatch.setattr(
        generate_and_download_module,
        "_register_workflow_bundle_artifact_version",
        AsyncMock(return_value=type("AV", (), {"id": "av_4"})()),
    )
    monkeypatch.setattr(
        generate_and_download_module,
        "use_ui_tool",
        AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}}),
    )

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Done.",
            context_variables=context,
        )
    )

    assert result["status"] == "success"
    with zipfile.ZipFile(Path(result["ui_files"][0]["path"])) as zf:
        # _meta key must not produce a directory in the zip
        assert not any("_meta" in n for n in zf.namelist())


def test_generate_and_download_blocks_missing_required_workflow_file_before_ui(
    monkeypatch,
    tmp_path: Path,
) -> None:
    files = [
        file_entry
        for file_entry in _minimal_workflow_files("BrokenWorkflow")
        if file_entry["filename"] != "ui_config.yaml"
    ]
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "BrokenWorkflow",
            "files": files,
        }
    ])
    context = _Context(
        {
            "chat_id": "chat-blocked-1",
            "app_id": "app-blocked-1",
            "user_id": "user-blocked-1",
            "pack_name": "BrokenWorkflow",
            "workflow_bundle_results": bundle_results,
        }
    )
    ui_mock = AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}})

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui_mock)

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Done.",
            context_variables=context,
        )
    )

    assert result["status"] == "blocked"
    assert context.data["workflow_bundle_validation_status"] == "failed"
    assert "ui_config.yaml" in "\n".join(result["validation_errors"])
    ui_mock.assert_not_awaited()


def test_duplicate_event_binding_routes_to_the_conflicting_workflow_for_repair(monkeypatch, tmp_path: Path) -> None:
    trigger = {
        "type": "event", "event": "domain.orders.submitted", "capability_id": "review-order",
        "description": "Review submitted orders before releasing shipments.",
    }
    names = ["ReviewOrder", "NotifyOwner"]
    context = _Context({
        "chat_id": "review-orders", "app_id": "orders", "pack_name": "Orders",
        "workflows_spec": [{"name": name} for name in names],
        "workflow_bundle_results": _make_bundle_results([
            {"workflow_name": name, "files": _minimal_workflow_files(name, startup_mode="BackendOnly", triggers=[trigger])}
            for name in names
        ]),
    })
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    ui = AsyncMock()
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui)
    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
        agent_message="Ready.", context_variables=context,
    ))
    assert result["status"] == "blocked"
    assert result["outcome"] == "needs_revision", result
    assert result["workflow_bundle_repair"]["failed_workflows"] == ["NotifyOwner"]
    assert any("Duplicate event binding" in issue and "domain.orders.submitted" in issue for issue in result["validation_errors"])
    ui.assert_not_awaited()


def test_unknown_event_namespace_returns_the_owning_workflow_for_repair(monkeypatch, tmp_path: Path) -> None:
    name = "ReviewOrder"
    trigger = {"type": "event", "event": "orders.future", "capability_id": "review",
               "description": "Review an order before it is sent to fulfillment."}
    context = _Context({
        "chat_id": "review-orders", "app_id": "orders", "pack_name": "Orders",
        "workflows_spec": [{"name": name}],
        "workflow_bundle_results": _make_bundle_results([{
            "workflow_name": name, "files": _minimal_workflow_files(name, startup_mode="BackendOnly", triggers=[trigger]),
        }]),
    })
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
        agent_message="Ready.", context_variables=context,
    ))
    assert result["outcome"] == "needs_revision"
    assert result["workflow_bundle_repair"]["failed_workflows"] == [name]
    assert any("orders.future" in issue and "must use" in issue for issue in result["validation_errors"])


def test_generate_and_download_blocks_event_trigger_semantic_drift_before_ui(
    monkeypatch,
    tmp_path: Path,
) -> None:
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "TicketBatchTriageWorkflow",
            "files": _minimal_workflow_files(
                "TicketBatchTriageWorkflow",
                startup_mode="BackendOnly",
                triggers=[
                    {
                        "type": "event",
                        "event": "domain.support_ticket.batch_requested",
                        "description": "Trigger for batch requested event.",
                    }
                ],
                include_task_batches=True,
            ),
        }
    ])
    context = _Context(
        {
            "chat_id": "chat-blocked-2",
            "app_id": "app-blocked-2",
            "user_id": "user-blocked-2",
            "pack_name": "TicketBatchTriageWorkflow",
            "workflow_bundle_results": bundle_results,
        }
    )
    ui_mock = AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}})

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui_mock)

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Done.",
            context_variables=context,
        )
    )

    assert result["status"] == "blocked"
    assert context.data["workflow_bundle_validation_status"] == "failed"
    check_ids = {
        item["check_id"]
        for item in context.data["workflow_bundle_semantic_drift"]["workflows"][0]["semantic_drifts"]
        if item["severity"] == "error"
    }
    assert "event_trigger_capability_id_semantic_drift" in check_ids
    assert "event_trigger_description_semantic_drift" in check_ids
    ui_mock.assert_not_awaited()


def test_expected_event_does_not_hide_a_sibling_without_a_capability_id(monkeypatch, tmp_path: Path) -> None:
    named = "domain.orders.submitted"
    sibling = "domain.orders.escalated"
    review = "OrderReview"
    valid = {"type": "event", "event": named, "capability_id": "review-order",
             "description": "Review submitted orders for fulfillment."}
    unbound = {"type": "event", "event": sibling, "description": "Review escalated orders for fulfillment."}
    context = _Context({
        "chat_id": "orders-repair", "app_id": "orders", "pack_name": "Orders",
        "workflows_spec": [
            {"name": review, "context_variables": {"expected_event_trigger": named, "expected_workflow_capability_id": "review-order"}},
            {"name": "OrderSearch"},
        ],
        "workflow_bundle_results": _make_bundle_results([
            {"workflow_name": review, "files": _minimal_workflow_files(review, startup_mode="BackendOnly", triggers=[valid, unbound])},
            {"workflow_name": "OrderSearch", "files": _minimal_workflow_files("OrderSearch")},
        ]),
    })
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    ui, register = AsyncMock(), AsyncMock()
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui)
    monkeypatch.setattr(generate_and_download_module, "_register_workflow_bundle_artifact_version", register)
    result = asyncio.run(generate_and_download_module.generate_and_download(
        DownloadRequest={"confirmation_only": False, "storage_backend": "none"}, agent_message="Ready.", context_variables=context,
    ))
    assert (result["status"], result["outcome"]) == ("blocked", "needs_revision")
    assert result["workflow_bundle_repair"]["failed_workflows"] == [review]
    assert any("event_trigger_capability_id_semantic_drift" in issue and sibling in issue for issue in result["validation_errors"])
    register.assert_not_awaited()
    ui.assert_not_awaited()


def test_generate_and_download_blocks_single_worker_conveyor_before_ui(
    monkeypatch,
    tmp_path: Path,
) -> None:
    files = _minimal_workflow_files(
        "TicketBatchTriageWorkflow",
        startup_mode="BackendOnly",
        triggers=[
            {
                "type": "event",
                "event": "domain.support_ticket.batch_requested",
                "capability_id": "ticket-batch-triage-workflow",
                "description": "Requests parallel support ticket triage for queued tickets.",
            }
        ],
        include_task_batches=True,
    )
    for file_entry in files:
        if file_entry["filename"] == "extended_orchestration/task_batches.yaml":
            file_entry["content"] = """
version: 1
conveyors:
  - id: review_tasks
    decomposition_agent: PlannerAgent
    execution_agents:
      - WorkerAgent
    concurrency: 1
    require_owned_paths: false
"""
    bundle_results = _make_bundle_results([
        {
            "workflow_name": "TicketBatchTriageWorkflow",
            "files": files,
        }
    ])
    context = _Context(
        {
            "chat_id": "chat-blocked-3",
            "app_id": "app-blocked-3",
            "user_id": "user-blocked-3",
            "pack_name": "TicketBatchTriageWorkflow",
            "workflow_bundle_results": bundle_results,
        }
    )
    ui_mock = AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}})

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui_mock)

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Done.",
            context_variables=context,
        )
    )

    assert result["status"] == "blocked"
    assert any(
        item["check_id"] == "task_conveyor_parallel_execution_agent_drift"
        for item in context.data["workflow_bundle_semantic_drift"]["workflows"][0]["semantic_drifts"]
    )
    ui_mock.assert_not_awaited()


def test_generate_and_download_schedules_bounded_repair_for_failed_workflow(
    monkeypatch,
    tmp_path: Path,
) -> None:
    good_files = _minimal_workflow_files("GoodWorkflow")
    broken_files = [
        file_entry
        for file_entry in _minimal_workflow_files("BrokenWorkflow")
        if file_entry["filename"] != "ui_config.yaml"
    ]
    bundle_results = _make_bundle_results([
        {"workflow_name": "GoodWorkflow", "files": good_files},
        {"workflow_name": "BrokenWorkflow", "files": broken_files},
    ])
    context = _Context(
        {
            "chat_id": "chat-repair-1",
            "app_id": "app-repair-1",
            "user_id": "user-repair-1",
            "pack_name": "RepairPack",
            "workflow_bundle_results": bundle_results,
            "workflows_spec": [
                {
                    "name": "GoodWorkflow",
                    "task_id": "goodworkflow",
                    "initial_agent": "WorkflowBundleBuilderAgent",
                    "initial_message": "Generate GoodWorkflow.",
                },
                {
                    "name": "BrokenWorkflow",
                    "task_id": "brokenworkflow",
                    "initial_agent": "WorkflowBundleBuilderAgent",
                    "initial_message": "Generate BrokenWorkflow.",
                },
            ],
        }
    )
    ui_mock = AsyncMock(return_value={"status": "completed", "data": {}, "agentContext": {}})

    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path / "generated"))
    monkeypatch.setattr(generate_and_download_module, "use_ui_tool", ui_mock)

    result = asyncio.run(
        generate_and_download_module.generate_and_download(
            DownloadRequest={"confirmation_only": False, "storage_backend": "none"},
            agent_message="Done.",
            context_variables=context,
        )
    )

    assert result["status"] == "blocked"
    assert result["workflow_bundle_repair"]["status"] == "needs_revision"
    assert context.data["workflow_bundle_repair_status"] == "needs_revision"
    assert context.data["workflow_bundle_repair_count"] == 1
    assert context.data["workflow_bundle_repair_failed_workflows"] == ["BrokenWorkflow"]
    assert context.data["workflow_bundle_repair_base_results"] == bundle_results
    assert [item["name"] for item in context.data["workflows_spec"]] == ["BrokenWorkflow"]
    assert "[WORKFLOW BUNDLE REPAIR REQUEST]" in context.data["workflows_spec"][0]["initial_message"]
    ui_mock.assert_not_awaited()
