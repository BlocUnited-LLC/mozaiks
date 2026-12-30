"""Project the generated workflow bundle's bindings into AppGenerator worker prompts."""

from __future__ import annotations

import json
import re
from typing import Any

from factory_app.workflows._shared.hook_utils import update_agent_section
from factory_app.workflows._shared.workflow_integration import (
    workflow_binding_assignments,
    workflow_integration_metadata_from_context,
    workflow_integration_source_error,
    workflow_integration_source_pin,
)
from factory_app.workflows.DesignDocs.tools.page_input import PAGE_ANSWER_GUIDANCE, page_record_key
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.pack.config import compose_global_pack_graph
from mozaiksai.core.workflow.pack.registry_context import project_registry_context

SECTION_HEADER = "[WORKFLOW INTEGRATION CONTRACT]"


def inject_workflow_integration_contract(agent, messages: list[dict[str, Any]]) -> None:
    """Render the event and launch contracts from every orchestrator in the bundle."""
    context = agent.context_variables
    metadata = workflow_integration_metadata_from_context(context)
    pin = workflow_integration_source_pin(context)
    if workflow_integration_source_error(context) or (pin and pin != (metadata or {}).get("source_artifact_version_id")):
        update_agent_section(
            agent, SECTION_HEADER, "The pinned workflow bundle is unavailable. Leave workflow targets empty until it is loaded."
        )
        return
    workflows = metadata["workflows"] if metadata else []
    if agent.name == "ServiceAgent":
        workflows = [workflow for workflow in workflows if workflow.get("result_write_plans")]
        if not workflows and SECTION_HEADER not in agent.system_message:
            return
    if not workflows:
        if metadata is not None or SECTION_HEADER in agent.system_message:
            update_agent_section(agent, SECTION_HEADER, "No generated workflows are bound to this build.")
        return

    blocks = []
    # The module contract assigned each binding; validation names the same module
    # when the binding is incomplete, so repair reaches it.
    assignments = workflow_binding_assignments(context) if agent.name == "ConfigMiddlewareAgent" else {}
    task = detach(context.get("current_build_task")) or {}
    task_modules = {
        match[1] for path in task.get("owned_paths") or []
        if isinstance(path, str) and (match := re.fullmatch(r"modules/([^/]+)/module\.yaml", path))
    } if isinstance(task, dict) else set()
    for workflow in workflows:
        name = workflow["workflow_name"]
        capability_id = workflow["capability_id"]
        startup_mode = workflow["startup_mode"] or "UserDriven"
        events = workflow["trigger_events"]
        if agent.name == "AppPlanAgent":
            block = _build_app_plan_block(name, capability_id, startup_mode, events)
        elif agent.name == "ConfigMiddlewareAgent":
            block = _build_config_middleware_block(
                capability_id, events, workflow_name=name, assigned=assignments.get(capability_id),
                task_modules=task_modules,
            )
        else:
            block = _build_generic_block(name, capability_id, startup_mode)
        if "launch_context_variables" in workflow:
            block += "\nDeclared caller-writable launch inputs: " + json.dumps(workflow["launch_context_variables"], sort_keys=True)
            block += "\nUse only these names in page workflow context_variables; bind record/version identity from the selected authorized resource."
        if binding := workflow.get("page_input"):
            module = binding["module_id"]
            if agent.name == "ConfigMiddlewareAgent":
                block = (
                    f"Only {module}/module.yaml declares workflow capability {capability_id} targeting {name}. "
                    "Launched by the page. No event reaction or result action."
                )
            else:
                collection = f"{module}.{binding['collection']}"
                block += (
                    f"\nOn approved custom_react_page {binding['route']} include a direct workflow_touchpoint "
                    f"for {name} using a saved {collection} record. "
                    f"{module}/module.yaml declares capability {capability_id} targeting {name}. "
                    f"No event, result write or extra module action. {PAGE_ANSWER_GUIDANCE}"
                )
                if agent.name in {"AppSchemaAgent", "FrontendStubAgent", "AppUIQualityAgent"}:
                    try:
                        row_key = page_record_key(workflow, context.get("data_contract"))
                    except (TypeError, ValueError):
                        update_agent_section(
                            agent, SECTION_HEADER,
                            "Restore the approved data contract before binding a page workflow. Do not guess a record key.",
                        )
                        return
                    block += (
                        "\nImport { RecordWorkflowAction } from '@mozaiks/chat-ui'. Pass complete, freshly authorized "
                        "rows. Replace the rows array only on a completed list read. "
                        "Drive list effects with stable query inputs, never the returned rows or selected objects."
                        "\nFor editable records import { useRecordEditor } from '../../lib/recordEditor.js'. "
                        "Factory supplies the file. Define emptyDraft with only editable field defaults."
                        "\nconst { selectedRecord, setSelectedRecord, mode, draft, setDraft } = "
                        f"useRecordEditor(rows, {json.dumps(row_key)}, {json.dumps(collection)}, emptyDraft);"
                        "\nUse setSelectedRecord(savedRow) on selection/save, null for New. Use setDraft for edits. "
                        "Render from mode ('create' or 'edit') and draft. Send selectedRecord's ID and updated_at "
                        "directly, including after reload. The hook pins both on first edit. Never duplicate mode or "
                        "the edit target, or reset drafts in effects. Shared React Button takes onClick, not action."
                        "\nFor selection alone preserve route-controlled selection or import useRecordSelection "
                        f"from '@mozaiks/chat-ui' and use useRecordSelection(rows, {json.dumps(row_key)}, {json.dumps(collection)})."
                        "\nRender this button with a product-specific label. Keep the literal key on the row, "
                        "never in fields or workflow inputs."
                        f"\n<RecordWorkflowAction workflow={json.dumps(name)} fields={{{json.dumps(binding['fields'])}}} "
                        f'record={{selectedRecord}} recordKeyField={json.dumps(row_key)} label="Review" />'
                        "\nOn refresh, derive the visible editor and action from the restored selectedRecord. "
                        "Keep the draft with its original version and preserve unsaved edits on list refresh. "
                        "Let the component restore the answer. Never relaunch, cache contents or show the start receipt. "
                        "For View last answer help, explain reopening in this tab for this revision. "
                        "Keep accuracy cautions separate. Never call answers temporary or transient or promise permanent access."
                    )
        for plan in workflow.get("result_write_plans", []):
            write = plan["result_write"]
            block += (
                f"\nApproved result for {plan['event_type']} → {capability_id}, owning module {plan['module_id']}:"
                f"\n  target.result_write: {json.dumps(write, sort_keys=True)}"
                f"\n  Input schema compiled from the workflow result agent: {json.dumps(workflow['result_output_schema'], sort_keys=True)}"
                f"\n  {write['source_action']} inserts into private per-user collection {write['collection']},"
                f" then emits the event. Its payload_schema requires string {write['record_key']} from that insert."
                f"\n  Factory compiles the internal {write['action']} receiver from that exact result schema. "
                f"Omit its action declaration and keep record identity outside its inputs: {', '.join(write['fields'])}. "
                "Factory wires its reviewed capability and event reaction. Keep other declared capabilities and reactions."
                "\n  Declare the record key and result fields in the collection. The thin action handler delegates"
                " to its module service, which returns await ctx.commit_workflow_result with only those result"
                " fields. The host binds the originating record and owner. Include the module, data contract,"
                " event, reaction, service, and any requested page changes in the build plan."
            )
        blocks.append(block)
    registry = detach(context.get("workflow_registry"))
    registry_source = context.get("workflow_registry_source_artifact_version_id")
    if isinstance(registry, dict) and registry_source and registry_source == (metadata or {}).get("source_artifact_version_id"):
        graph = compose_global_pack_graph(registry)
        projection = project_registry_context(graph, sequence_ids=[sequence.id for sequence in graph.journeys])
        blocks.append("\n".join([
            "Declared workflow topology from the pinned bundle:",
            json.dumps(projection, sort_keys=True),
            "Persistent pages own navigation and resource views. Bind workflow launches using the declared page action contract.",
            "For a named workflow sequence, set action_type: workflow with workflow_id and optional journey_id equal to a listed sequence id containing that workflow. Carry the same journey_id in the approved workflow touchpoint.",
            "Keep journey_id beside workflow_id, outside context_variables. Omit journey_id to use existing default routing. Each control may select a different declared sequence without implementing sequence order.",
            "Resume links use the saved authorized chat identity. Refinement routes and downstream execution remain server-owned.",
            "Do not copy sequence order or dependency policy into page code, a UI pill, or a second registry.",
        ]))
    update_agent_section(agent, SECTION_HEADER, "\n\n".join(blocks))


def _build_app_plan_block(workflow_name: str, capability_id: str, startup_mode: str, trigger_events: list) -> str:
    entry_behavior = {
        "AgentDriven": "entered through an upstream workflow or sequence",
        "UserDriven": "entered through a user-facing workflow launch",
        "BackendOnly": "entered through a declared domain event",
    }.get(startup_mode, startup_mode)
    lines = [
        f"workflow_name  : {workflow_name}",
        f"capability_id  : {capability_id}",
        f"startup_mode   : {startup_mode} ({entry_behavior})",
        "The common workflow trigger resolves first-turn behavior from the runtime launch contract.",
        "HARD CONSTRAINTS",
        "Include this capability_id in workflow_capability_ids only for the following event types.",
    ]
    for event in trigger_events:
        event_type = event["event_type"] if isinstance(event, dict) else event
        lines.append(f"  - event_type: {event_type}  →  workflow capability: {capability_id}")
    if not trigger_events:
        lines.append("  trigger_events: (none declared)")
    return "\n".join(lines)


def _build_config_middleware_block(
    capability_id: str, trigger_events: list, *, workflow_name: str, assigned: str | None, task_modules: set[str],
) -> str:
    """The reactions for one workflow binding, and whether this module contract is assigned it.

    ``assigned`` comes from ``workflow_binding_module``: the module already
    declaring the capability, else the plan's one producer of its trigger
    events. Validation names that same module's files when the binding is
    incomplete. Telling each contract task whether that is its own module keeps
    the binding from being left out (mozaiks#1198 run 45) or declared twice.
    """
    if assigned and assigned not in task_modules:
        return (
            f"Workflow {workflow_name} (capability_id: {capability_id}): module {assigned} is assigned this "
            "binding. Do not declare this workflow capability or its reactions in this module contract."
        )
    lines = [f"module.yaml workflow target: {workflow_name}", f"Workflow capability_id: {capability_id}"]
    if assigned:
        lines.extend([
            f"This module contract ({assigned}) is assigned the binding: it already declares this workflow "
            "capability, or the approved plan's event_flows name it as the producer of the trigger events.",
            f"HARD CONSTRAINT: keep or add a module.yaml capabilities[] entry with kind: workflow, capability_id: "
            f"{capability_id} and target: {workflow_name}, and emit these reaction entries in this module's "
            "contracts/reactions.yaml.",
        ])
    else:
        lines.append("HARD CONSTRAINT: emit these reaction entries only in the module contract assigned the binding.")
    for index, event in enumerate(trigger_events):
        event_type = event["event_type"] if isinstance(event, dict) else event
        lines.extend([
            f"  - id: {_reaction_id_for_event(capability_id, event_type, index)}",
            f"    event_type: {event_type}",
            "    target:",
            "      kind: capability",
            f"      capability_id: {capability_id}",
        ])
    if not trigger_events:
        lines.append("  trigger_events: (none declared)")
    return "\n".join(lines)


def _reaction_id_for_event(capability_id: str, event_type: str, index: int) -> str:
    token = re.sub(r"[^a-zA-Z0-9]+", "_", f"{capability_id}_{event_type}").strip("_").lower()
    return token or f"workflow_reaction_{index + 1}"


def _build_generic_block(workflow_name: str, capability_id: str, startup_mode: str) -> str:
    return "\n".join([
        f"AgentGenerator workflow: {workflow_name}",
        f"  workflow_id   : {workflow_name}  (use for direct page launches)",
        f"  capability_id : {capability_id}  (use in workflow_capability_ids)",
        f"  startup_mode  : {startup_mode}  (runtime-owned launch behavior)",
    ])


__all__ = ["inject_workflow_integration_contract"]
