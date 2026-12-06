"""The approved plan's producer of a workflow's trigger events is assigned its binding.

Live tool-lending run 45 (mozaiks#1198, 2026-12-06): the plan's event_flows
bound domain.reservations.loan_overdue_detected, produced by module
reservations, to workflow capability overdue_reminder_assistant. Every module
contract task was told only to declare the reactions "in the module contract
assigned the binding", and none did. Both workflow_integration diagnostics
then named globs (modules/*/...), which have no single repair owner, so repair
was blocked at attempt 0 and the build ended.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from factory_app.workflows._shared.workflow_integration import (
    workflow_binding_declarers,
    workflow_binding_module,
)
from factory_app.workflows.AppGenerator.tools import app_validation
from factory_app.workflows.AppGenerator.tools.hook_workflow_integration_contract import (
    inject_workflow_integration_contract,
)
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair
from scripts.smoke_appgenerator_live_acceptance import (
    DEFAULT_TRIGGER_EVENT_TYPE,
    DEFAULT_WORKFLOW_CAPABILITY_ID,
    build_appgenerator_acceptance_files,
    build_appgenerator_acceptance_task_state,
    default_workflow_integration,
)
from tests.test_smoke_appgenerator_live_acceptance import SmokeContext

MANIFEST = "modules/support_tickets/module.yaml"
REACTIONS = "modules/support_tickets/contracts/reactions.yaml"


def _flow(producer, capability=DEFAULT_WORKFLOW_CAPABILITY_ID, event=DEFAULT_TRIGGER_EVENT_TYPE):
    return {"producer_pack_id": producer, "producing_action": "request_batch_triage", "event_type": event,
            "workflow_capability_ids": [capability]}


def test_the_plans_single_producer_is_assigned_the_binding():
    plan = {"event_flows": [_flow("reservations"), _flow("reservations", event="domain.other.x"),
                            _flow("tools", capability="other_capability")]}
    assert workflow_binding_module(plan, DEFAULT_WORKFLOW_CAPABILITY_ID) == "reservations"
    assert workflow_binding_module(plan, "unbound_capability") is None
    plan["event_flows"].append(_flow("tools"))
    assert workflow_binding_module(plan, DEFAULT_WORKFLOW_CAPABILITY_ID) is None  # several producers: undetermined
    assert workflow_binding_module(None, DEFAULT_WORKFLOW_CAPABILITY_ID) is None


def _undeclared_binding_files():
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files[REACTIONS]
    manifest = yaml.safe_load(files[MANIFEST])
    manifest["capabilities"] = [c for c in manifest.get("capabilities") or [] if c.get("kind") != "workflow"]
    files[MANIFEST] = yaml.safe_dump(manifest, sort_keys=False)
    return integration, files


def _integration_context(integration, **extra):
    return SmokeContext({
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
        **extra,
    })


def _paths(result):
    return {item["test"]: item["path"] for item in result["failed_tests"]
            if item["test"] in {"workflow_capability_declared", "workflow_trigger_reaction_declared"}}


def test_an_undeclared_binding_names_the_plans_assigned_module():
    integration, files = _undeclared_binding_files()
    context = _integration_context(integration, app_build_plan={"event_flows": [_flow("support_tickets")]})

    result = app_validation.validate_workflow_integration_contract(files, context)

    assert _paths(result) == {"workflow_capability_declared": MANIFEST, "workflow_trigger_reaction_declared": REACTIONS}


@pytest.mark.parametrize("flows", [
    [],  # no plan binding
    [_flow("support_tickets"), _flow("support_tickets_copy")],  # several producers
    [_flow("no_such_module")],  # the assigned module is not in the bundle
])
def test_an_undeclared_binding_without_one_assigned_module_keeps_the_glob(flows):
    integration, files = _undeclared_binding_files()
    context = _integration_context(integration, app_build_plan={"event_flows": flows})

    result = app_validation.validate_workflow_integration_contract(files, context)

    assert _paths(result) == {
        "workflow_capability_declared": "modules/*/module.yaml",
        "workflow_trigger_reaction_declared": "modules/*/contracts/reactions.yaml",
    }


def _two_module_context(integration, files, flows):
    """Run 45's shape: two module contracts, neither listing the optional reactions companion.

    The second module makes modules/*/module.yaml ambiguous; with no task
    listing a reactions.yaml, modules/*/contracts/reactions.yaml matches none.
    """
    files["modules/tools/module.yaml"] = yaml.safe_dump({"module": {"id": "tools", "name": "Tools"}, "actions": []})
    state = build_appgenerator_acceptance_task_state(files)
    state["app_build_plan"]["event_flows"] = flows
    support = next(t for t in state["app_build_plan"]["build_tasks"] if t["task_id"] == "support_contract")
    support["owned_paths"] = [path for path in support["owned_paths"] if path != REACTIONS]
    tools = {**support, "task_id": "tools_contract", "capability_pack_id": "tools", "surface_id": "tools",
             "owned_paths": ["modules/tools/module.yaml"]}
    state["app_build_plan"]["build_tasks"].append(tools)
    state["app_task_batch_results"]["tools_contract"] = {"code_files": [
        {"filename": "modules/tools/module.yaml", "content": files["modules/tools/module.yaml"]},
    ]}
    return _integration_context(integration, generated_files=files, **state)


def test_the_assigned_contract_task_is_repaired_instead_of_blocking_the_build():
    integration, files = _undeclared_binding_files()
    context = _two_module_context(integration, files, [_flow("support_tickets")])
    scan = app_validation.validate_workflow_integration_contract(files, context)

    repair = prepare_bundle_repair({"passed": False, "diagnostics": scan["failed_tests"]}, context)

    assert repair["status"] == "needs_revision", repair["diagnostics"]
    assert repair["active"]["task_id"] == "support_contract"
    assert {MANIFEST, REACTIONS} <= set(repair["active"]["allowed_paths"])
    assert "must be declared as a module workflow capability" in repair["repair_request"]
    assert "is not routed to capability" in repair["repair_request"]


def test_without_a_plan_binding_two_modules_still_leave_the_repair_blocked():
    """The unchanged dead end this change removes when the plan names the producer."""
    integration, files = _undeclared_binding_files()
    context = _two_module_context(integration, files, [])
    scan = app_validation.validate_workflow_integration_contract(files, context)

    repair = prepare_bundle_repair({"passed": False, "diagnostics": scan["failed_tests"]}, context)

    assert repair["status"] == "blocked"
    assert {item["block_reason"] for item in repair["diagnostics"]} == {"missing_or_ambiguous_owner"}


def _contract_prompt(task_paths, flows, generated_files=None):
    integration = default_workflow_integration()
    agent = SimpleNamespace(name="ConfigMiddlewareAgent", system_message="Module contract author", context_variables={
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
        "app_build_plan": {"event_flows": flows},
        "current_build_task": {"task_type": "module_contract", "owned_paths": task_paths},
        "generated_files": generated_files or {},
    })
    agent.update_system_message = lambda text: setattr(agent, "system_message", text)
    inject_workflow_integration_contract(agent, [])
    return agent.system_message


def test_the_assigned_module_contract_is_told_to_declare_the_binding():
    prompt = _contract_prompt([MANIFEST], [_flow("support_tickets")])
    assert "This module contract (support_tickets) is assigned the binding" in prompt
    assert f"capability_id: {DEFAULT_WORKFLOW_CAPABILITY_ID} and target: {default_workflow_integration()['workflow_name']}" in prompt
    assert f"event_type: {DEFAULT_TRIGGER_EVENT_TYPE}" in prompt


def test_another_module_contract_is_told_not_to_declare_it():
    prompt = _contract_prompt(["modules/tools/module.yaml"], [_flow("support_tickets")])
    assert "module support_tickets is assigned this binding. Do not declare" in prompt
    assert f"event_type: {DEFAULT_TRIGGER_EVENT_TYPE}" not in prompt
    assert "module.yaml workflow target" not in prompt


def _declared_elsewhere_files():
    """The producer leaves the binding out; module tools declares the capability but routes no reaction."""
    integration, files = _undeclared_binding_files()
    files["modules/tools/module.yaml"] = yaml.safe_dump({
        "module": {"id": "tools", "name": "Tools"}, "actions": [],
        "capabilities": [{"id": "overdue_workflow", "kind": "workflow", "capability_id": integration["capability_id"],
                          "target": integration["workflow_name"]}],
    })
    return integration, files


def test_a_module_declaring_the_capability_keeps_the_binding_in_prompt_and_diagnostic():
    """Validation and the contract prompt name one owner, so repair is asked for what the prompt allows."""
    integration, files = _declared_elsewhere_files()
    flows = [_flow("support_tickets")]
    context = _integration_context(integration, app_build_plan={"event_flows": flows})

    result = app_validation.validate_workflow_integration_contract(files, context)
    declarer = _contract_prompt(["modules/tools/module.yaml"], flows, files)
    producer = _contract_prompt([MANIFEST], flows, files)

    assert _paths(result) == {"workflow_trigger_reaction_declared": "modules/tools/contracts/reactions.yaml"}
    assert "This module contract (tools) is assigned the binding" in declarer
    assert f"event_type: {DEFAULT_TRIGGER_EVENT_TYPE}" in declarer
    assert "module tools is assigned this binding. Do not declare" in producer
    assert "module.yaml workflow target" not in producer


def test_several_declarers_leave_the_owner_undetermined():
    plan = {"event_flows": [_flow("reservations")]}
    assert workflow_binding_module(plan, DEFAULT_WORKFLOW_CAPABILITY_ID, {"tools"}) == "tools"
    assert workflow_binding_module(plan, DEFAULT_WORKFLOW_CAPABILITY_ID, {"tools", "notes"}) is None
    integration, files = _declared_elsewhere_files()
    assert workflow_binding_declarers(files, integration["capability_id"], integration["workflow_name"]) == {"tools"}
    assert workflow_binding_declarers(files, integration["capability_id"], "OtherWorkflow") == set()


def test_a_result_bearing_workflow_does_not_hide_the_next_workflows_assignment(monkeypatch):
    """The prompt loop over result_write_plans must not replace the plan read for later workflows."""
    from factory_app.workflows.AppGenerator.tools import hook_workflow_integration_contract as hook

    write = {"source_action": "create_note", "collection": "notes", "record_key": "note_id",
             "action": "record_summary", "fields": ["summary"]}
    result_bearing = {"workflow_name": "Summarizer", "capability_id": "summarizer", "startup_mode": "BackendOnly",
                      "trigger_events": ["domain.notes.created"], "result_output_schema": {"type": "object"},
                      "result_write_plans": [{"event_type": "domain.notes.created", "module_id": "notes",
                                              "result_write": write}]}
    plain = {"workflow_name": default_workflow_integration()["workflow_name"],
             "capability_id": DEFAULT_WORKFLOW_CAPABILITY_ID, "startup_mode": "BackendOnly",
             "trigger_events": [DEFAULT_TRIGGER_EVENT_TYPE]}
    monkeypatch.setattr(hook, "workflow_integration_metadata_from_context",
                        lambda _context: {"workflows": [result_bearing, plain]})

    prompt = _contract_prompt([MANIFEST], [_flow("support_tickets")])

    assert "This module contract (support_tickets) is assigned the binding" in prompt


@pytest.mark.parametrize(("module", "assigned"), [("support_tickets", True), ("tools", False)])
def test_the_manifest_guard_lets_only_the_assigned_module_write_its_reactions(module, assigned):
    """Live run 47: the guard forbade the reactions companion the binding requires, costing a repair."""
    from factory_app.workflows.AppGenerator.tools.hook_domain_catalog_context import (
        inject_module_file_manifest_guard,
    )
    from tests.test_hook_domain_catalog_context import _FakeAgent

    integration = default_workflow_integration()
    task = {"task_id": f"{module}_contract", "task_type": "module_contract", "capability_pack_id": module,
            "owned_paths": [f"modules/{module}/module.yaml", f"modules/{module}/contracts/events.yaml"]}
    agent = _FakeAgent(name="ConfigMiddlewareAgent", context_variables={
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
        "current_build_task": task,
        "app_build_plan": {"build_tasks": [task], "event_flows": [_flow("support_tickets")]},
    })

    inject_module_file_manifest_guard(agent, [])

    line = next(text for text in agent.system_message.splitlines() if f"modules/{module}/contracts/reactions.yaml" in text)
    assert ("omit; leave" in line) is not assigned
    assert "module_contract.reactions_yaml" in line


def test_without_one_assigned_module_the_prompt_is_unchanged():
    prompt = _contract_prompt([MANIFEST], [_flow("support_tickets"), _flow("tools")])
    assert "emit these reaction entries only in the module contract assigned the binding" in prompt
    assert f"event_type: {DEFAULT_TRIGGER_EVENT_TYPE}" in prompt
