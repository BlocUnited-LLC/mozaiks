"""Tests for hook_file_contract_context.py."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

_APPGEN_DIR = (
    Path(__file__).parent.parent
    / "factory_app"
    / "workflows"
    / "AppGenerator"
)
_APPGEN_CATALOG_DIR = (
    Path(__file__).parent.parent
    / "factory_app"
    / "build_context"
    / "AppGenerator"
)
_HOOKS_YAML = _APPGEN_DIR / "middleware.yaml"
_FILE_CONTRACTS_PATH = _APPGEN_CATALOG_DIR / "file_contracts.yaml"
_MODULE_ARCHETYPES_PATH = _APPGEN_CATALOG_DIR / "module_archetypes.yaml"


class _FakeAgent:
    def __init__(self, name: str, context_variables: dict[str, Any] | None = None):
        self.name = name
        self.system_message = ""
        self.context_variables = context_variables or {}
        self._update_calls: list[str] = []

    def update_system_message(self, message: str) -> None:
        self.system_message = message
        self._update_calls.append(message)


class TestContractArtifacts:
    def test_file_contracts_yaml_valid(self):
        with open(_FILE_CONTRACTS_PATH, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        assert isinstance(data, dict)
        assert "task_contracts" in data
        assert "module_contract" in data["task_contracts"]
        assert "page_bundle" in data["task_contracts"]

    def test_module_archetypes_yaml_valid(self):
        with open(_MODULE_ARCHETYPES_PATH, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        assert isinstance(data, dict)
        assert "archetypes" in data
        assert {"standard", "messaging", "workflow", "transactional"}.issubset(data["archetypes"].keys())


class TestHooksYaml:
    def test_cookie_cutter_hook_entries_present(self):
        with open(_HOOKS_YAML, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        hooks = data["prompt_middleware"]

        expected_agents = {
            "AppPlanAgent",
            "AppSchemaAgent",
            "RefinementHarnessAgent",
            "ConfigMiddlewareAgent",
            "ServiceAgent",
            "FrontendStubAgent",
            "ControllerAgent",
        }

        actual_agents = {
            hook.get("agent")
            for hook in hooks
            if hook.get("filename") == "hook_file_contract_context.py"
            and hook.get("function") == "inject_cookie_cutter_contracts_context"
        }

        assert expected_agents.issubset(actual_agents)


class TestInjectCookieCutterContractsContext:
    @pytest.fixture(autouse=True)
    def _import_hook(self):
        import sys

        tools_path = str(_APPGEN_DIR / "tools")
        if tools_path not in sys.path:
            sys.path.insert(0, tools_path)
        if "hook_file_contract_context" in sys.modules:
            del sys.modules["hook_file_contract_context"]
        import hook_file_contract_context as m

        self.mod = m

    def test_wrong_agent_name_is_noop(self):
        agent = _FakeAgent(name="InterviewAgent")
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert agent.system_message == ""

    def test_app_plan_agent_gets_planning_contracts(self):
        agent = _FakeAgent(name="AppPlanAgent")
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[FILE CONTRACTS CONTEXT]" in msg
        assert "module_contract:" in msg
        assert "page_bundle:" in msg
        assert "refinement_harness:" in msg
        assert "Runtime truth remains build_tasks" in msg

    def test_app_schema_agent_gets_page_bundle_contract(self):
        agent = _FakeAgent(name="AppSchemaAgent")
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[FILE CONTRACTS CONTEXT]" in msg
        assert "page_bundle:" in msg
        assert "action_type: workflow" in msg

    def test_app_only_plan_replaces_workflow_catalog_without_stale_guidance(self):
        surface = {"surface_id": "gallery", "surface_kind": "ui_only"}
        context = {"build_mode": "initial", "design_surface_map": {"surfaces": [surface]}}
        agent = _FakeAgent("AppPlanAgent", context)
        for kind in ("workflow", "ui_only", "module", "workflow"):
            surface["surface_kind"] = kind
            self.mod.inject_cookie_cutter_contracts_context(agent, [])
            message = agent.system_message
            assert message.count("[WORKFLOW ARCHETYPE CONTEXT]") == 1
            assert ("archetype: proposal_only" in message) == (kind == "workflow")
            assert ("no workflow surfaces" in message) == (kind != "workflow")
            assert "page_bundle:" in message and "module_contract:" in message

    @pytest.mark.parametrize("override", [
        {"build_mode": "revision"}, {"brownfield_registration": {"id": "old"}},
        {"design_surface_map": {}}, {"design_surface_map": {"surfaces": []}},
        {"design_surface_map": {"surfaces": [{"surface_kind": "module"}]}},
        {"design_surface_map": {"surfaces": [{"surface_id": "x", "surface_kind": "unknown"}]}},
        {"design_surface_map": {"surfaces": [
            {"surface_id": "orders", "surface_kind": "module", "workflow_triggers": ["domain.paid"]},
        ]}},
        {"concept_blueprint": {"agentic_capabilities": ["Review"]}},
        {"generated_workflow_integrations": [{"workflow_name": "Review"}]},
        {"upstream_workflow_bundle_artifact_version_id": "saved"},
        {"artifact_version_refs": {"workflow_bundle": "saved"}},
        {"workflow_registry_source_artifact_version_id": "saved"},
        {"generated_workflow_startup_mode": "BackendOnly"},
        {"app_build_plan": {"capability_packs": [{"surface_kind": "workflow"}]}},
    ])
    def test_keep_workflow_catalog_for_retained_uncertain_or_workflow_inputs(self, override):
        agent = _FakeAgent("AppPlanAgent", {
            "build_mode": "initial",
            "design_surface_map": {"surfaces": [{"surface_id": "items", "surface_kind": "module"}]},
            **override,
        })
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "archetype: proposal_only" in agent.system_message

    def test_planner_receives_exact_materializer_page_paths(self):
        from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge

        agent = _FakeAgent(name="AppPlanAgent")
        agent.context_variables = ContextVariablesBridge({"experience_spec": {"pages": [
            {"name": "Book List", "ui_surface": "declarative_page", "route": "/library/books"},
            {"name": "Start Here", "ui_surface": "declarative_page", "route": "/"},
        ]}})
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "`Book List` (`/library/books`) -> `ui/pages/books.yaml`" in agent.system_message
        assert "`Start Here` (`/`) -> `ui/pages/start_here.yaml`" in agent.system_message
        assert "case-sensitive" in agent.system_message

        agent.context_variables.set("experience_spec", {"pages": [{"name": "Archive", "ui_surface": "declarative_page", "route": "/archive"}]})
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "`Archive` (`/archive`) -> `ui/pages/archive.yaml`" in agent.system_message
        assert "`ui/pages/books.yaml`" not in agent.system_message

    def test_planner_receives_custom_page_and_registry_ownership(self):
        agent = _FakeAgent(name="AppPlanAgent", context_variables={"experience_spec": {"pages": [
            {"name": "Focus", "route": "/focus", "ui_surface": "custom_react_page"},
            {"name": "History", "route": "/history", "ui_surface": "declarative_page"},
        ]}})
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        message = agent.system_message
        assert "`Focus` (`/focus`) -> `ui/pages/custom/focus.jsx`" in message
        assert "`History` (`/history`) -> `ui/pages/history.yaml`" in message
        assert "One page_bundle task must own all" in message
        assert "`ui/route_manifest.json` and `ui/index.js`" in message
        assert "`ui/pages/focus.yaml`" not in message

    @pytest.mark.parametrize("name", ["AppPlanAgent", "AppSchemaAgent"])
    def test_page_contract_distinguishes_design_hints_from_runtime_bindings(self, name):
        agent = _FakeAgent(name=name)
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "not executable API authority" in agent.system_message
        assert "data_source" in agent.system_message
        assert "module_id" in agent.system_message
        assert "action_id" in agent.system_message
        assert "A ui_only page does not create that action" in agent.system_message

    def test_config_middleware_agent_gets_module_contract_and_archetypes(self):
        agent = _FakeAgent(
            name="ConfigMiddlewareAgent",
            context_variables={
                "current_build_task": {
                    "task_type": "module_contract",
                    "capability_pack_id": "orders",
                }
            },
        )
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[FILE CONTRACTS CONTEXT]" in msg
        assert "module_contract:" in msg
        assert "[MODULE ARCHETYPES CONTEXT]" in msg
        assert "standard:" in msg
        assert "messaging:" in msg

    def test_control_plane_agent_gets_refinement_harness_contract(self):
        agent = _FakeAgent(
            name="RefinementHarnessAgent",
            context_variables={
                "current_build_task": {
                    "task_type": "refinement_harness",
                }
            },
        )
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[FILE CONTRACTS CONTEXT]" in msg
        assert "refinement_harness:" in msg
        assert "refinement_harness/config/harness.yaml" in msg
        assert "module_contract:" not in msg
        assert "service_foundation:" not in msg
        assert "[MODULE ARCHETYPES CONTEXT]" not in msg

    def test_service_agent_uses_selected_module_archetype(self):
        agent = _FakeAgent(
            name="ServiceAgent",
            context_variables={
                "module_contract": {
                    "module_yaml": {
                        "module": {
                            "type": "workflow",
                        }
                    }
                }
            },
        )
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[MODULE ARCHETYPES CONTEXT]" in msg
        assert "Selected module type: workflow" in msg
        assert "validate_transition" in msg

    @staticmethod
    def _service_context(module_type="standard"):
        path = "modules/orders/module.yaml"
        contract = {
            "task_id": "contract", "task_type": "module_contract", "capability_pack_id": "orders",
            "initial_agent": "ConfigMiddlewareAgent", "owned_paths": [path],
        }
        task = {
            "task_id": "implement", "task_type": "business_services", "capability_pack_id": "orders",
            "initial_agent": "ServiceAgent", "depends_on": ["other", "contract"],
            "owned_paths": ["modules/orders/backend/service.py"],
        }
        identity = {"id": "orders", "handler": "backend.handler:OrdersModule"}
        if module_type:
            identity["type"] = module_type
        return {
            "build_mode": "initial", "task_run_mode": True, "current_build_task_id": "implement",
            "current_task": deepcopy(task), "current_build_task": task,
            "app_build_plan": {"build_tasks": [contract, deepcopy(task)]},
            "dependency_task_outputs": {
                "other": {"code_files": [{"filename": "modules/messages/module.yaml",
                                          "content": "module: {id: messages, type: messaging}"}]},
                "contract": {"code_files": [{"filename": path, "content": yaml.safe_dump({"module": identity})}]},
            },
        }

    @pytest.mark.parametrize("kind,patterns", [
        ("standard", ["file_storage", "notification_preferences"]), ("workflow", ["state_machine"]),
    ])
    def test_service_guidance_uses_only_admitted_owner_and_preserves_specializations(self, kind, patterns):
        context = self._service_context(kind)
        before = deepcopy(context)
        agent = _FakeAgent("ServiceAgent", context)
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert f"Selected module type: {kind}" in msg
        assert "Other available backend archetypes:" in msg and "\nmessaging:\n" not in msg
        assert all(f"\n{pattern}:\n" in msg for pattern in patterns)
        assert context == before
        for task in (context["current_build_task"], context["current_task"]):
            task["recommended_module_type"] = "messaging"
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "Selected module type: messaging" in agent.system_message
        assert f"Selected module type: {kind}" not in agent.system_message

    @pytest.mark.parametrize("case", [
        "unknown", "missing", "undeclared", "duplicate", "other_owner", "stale_task", "revision", "repair", "baseline",
        "stale_plan", "stale_id", "brownfield",
    ])
    def test_service_keeps_full_guidance_without_one_fresh_dependency(self, case):
        ctx = self._service_context({"unknown": "special", "missing": None}.get(case, "standard"))
        deps = ctx["dependency_task_outputs"]
        if case == "undeclared":
            ctx["current_build_task"]["depends_on"] = ctx["current_task"]["depends_on"] = ["other"]
        elif case == "duplicate":
            deps["other"] = deepcopy(deps["contract"])
        elif case == "other_owner":
            ctx["app_build_plan"]["build_tasks"][0]["capability_pack_id"] = "other"
        elif case == "stale_task":
            ctx["current_task"]["task_id"] = "previous"
        elif case == "stale_plan":
            ctx["app_build_plan"]["build_tasks"][1]["capability_pack_id"] = "previous"
        elif case == "stale_id":
            ctx["current_task_id"] = "previous"
        elif case == "brownfield":
            ctx["brownfield_registration"] = {"id": "imported"}
        elif case == "revision":
            ctx["build_mode"] = "revision"
        elif case == "repair":
            ctx["bundle_repair_target"] = "ServiceAgent"
        elif case == "baseline":
            file, = deps.pop("contract")["code_files"]
            ctx["generated_files"] = {file["filename"]: file["content"]}
        agent = _FakeAgent("ServiceAgent", ctx)
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert "Selected module type:" not in agent.system_message
        assert "\nmessaging:\n" in agent.system_message and "\nstandard:\n" in agent.system_message

    def test_service_still_rejects_mismatched_module_identity(self):
        context = self._service_context()
        context["dependency_task_outputs"]["contract"]["code_files"][0]["content"] = "module: {id: other, type: standard}"
        with pytest.raises(ValueError, match="does not belong to module 'orders'"):
            self.mod._build_file_contracts_body(_FakeAgent("ServiceAgent", context), {})

    def test_service_policy_inventory_is_code_owned_even_when_task_owns_path(self):
        from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge

        policy = "modules/orders/backend/policy.py"
        service = "modules/orders/backend/service.py"
        context = ContextVariablesBridge({
            "current_build_task": {
                "task_type": "business_services", "capability_pack_id": "orders",
                "owned_paths": [policy, service],
            },
            "module_contract": {"python_stubs": [{"path": policy}, {"path": service}]},
        })
        agent = _FakeAgent(name="ServiceAgent")
        agent.context_variables = context
        before = context.snapshot()
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        message = agent.system_message
        assert "final artifact inventory, not a request to author every file" in message
        assert f"Code-rendered policy artifacts; omit from python_files:\n  - {policy}" in message
        assert "Do not emit a comment-only or pass stub" in message
        assert context.snapshot() == before

        context.set("current_build_task", {"task_type": "business_services", "owned_paths": [service]})
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert policy not in agent.system_message
        assert "final artifact inventory, not a request to author every file" in agent.system_message

    def test_controller_agent_gets_api_surface_contract(self):
        agent = _FakeAgent(name="ControllerAgent")
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        msg = agent.system_message
        assert "[FILE CONTRACTS CONTEXT]" in msg
        assert "api_surface:" in msg
        assert "/api/modules/{module_name}/{action_name}" in msg

    def test_is_idempotent(self):
        agent = _FakeAgent(name="AppPlanAgent")
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        self.mod.inject_cookie_cutter_contracts_context(agent, [])
        assert agent.system_message.count("[FILE CONTRACTS CONTEXT]") == 1


