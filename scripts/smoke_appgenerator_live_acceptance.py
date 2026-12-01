from __future__ import annotations

# ruff: noqa: E402
import argparse
import asyncio
import json
import re
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from factory_app.workflows.AppGenerator.tools.app_validation import (
    run_app_bundle_acceptance_gate,
    validate_app_bundle_from_request,
)
from factory_app.workflows.AppGenerator.tools.code_file_utils import save_generated_code
from factory_app.workflows.AppGenerator.tools.export_app_code import resolve_export_gate
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.generator_support.module_policy import render_module_policy
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    materialize_module_read_implementations,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    materialize_module_actions,
    materialize_module_schemas,
    materialize_module_write_implementations,
)
from scripts.smoke_agentgenerator_live_pack import run_live_agentgenerator_pack_smoke

DEFAULT_APP_ID = "support-operations-live-acceptance"
DEFAULT_WORKFLOW_NAME = "TicketBatchTriageWorkflow"
DEFAULT_WORKFLOW_CAPABILITY_ID = "ticket-batch-triage-workflow"
DEFAULT_TRIGGER_EVENT_TYPE = "domain.support_ticket.batch_requested"
SUPPORT_HANDLER_PATH = "modules/support_tickets/backend/handler.py"


class SmokeContext:
    def __init__(self, initial: dict[str, Any]) -> None:
        self.data = dict(initial)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def to_dict(self) -> dict[str, Any]:
        return dict(self.data)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _kebab_from_pascal(value: str) -> str:
    text = re.sub(r"(.)([A-Z][a-z]+)", r"\1-\2", str(value or "").strip())
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", text)
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return text or DEFAULT_WORKFLOW_CAPABILITY_ID


def _reaction_id(capability_id: str, event_type: str) -> str:
    token = re.sub(r"[^A-Za-z0-9]+", "_", f"{capability_id}_{event_type}").strip("_").lower()
    return token[:96] or "workflow_reaction"


def default_workflow_integration() -> dict[str, Any]:
    return {
        "workflow_name": DEFAULT_WORKFLOW_NAME,
        "capability_id": DEFAULT_WORKFLOW_CAPABILITY_ID,
        "startup_mode": "BackendOnly",
        "trigger_events": [
            {
                "event_type": DEFAULT_TRIGGER_EVENT_TYPE,
                "capability_id": DEFAULT_WORKFLOW_CAPABILITY_ID,
                "description": "Requests parallel support-ticket triage.",
            }
        ],
        "source": "default_smoke_contract",
    }


def _trigger_event_type(trigger: dict[str, Any]) -> str | None:
    for key in ("event", "event_type", "type"):
        raw = trigger.get(key)
        value = str(raw or "").strip()
        if value.startswith(("domain.", "platform.", "hosted.")):
            return value
    return None


def _load_generated_orchestrator(live_result: dict[str, Any]) -> dict[str, Any]:
    bundle_root = Path(str(live_result.get("bundle_root") or ""))
    workflow_dir = bundle_root / DEFAULT_WORKFLOW_NAME
    orchestrator_path = workflow_dir / "orchestrator.yaml"
    if not orchestrator_path.is_file():
        raise RuntimeError(f"Generated workflow orchestrator is missing: {orchestrator_path}")
    loaded = yaml.safe_load(orchestrator_path.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(loaded, dict):
        raise RuntimeError(f"Generated workflow orchestrator is not a mapping: {orchestrator_path}")
    return loaded


def workflow_integration_from_live_agentgenerator(live_result: dict[str, Any]) -> dict[str, Any]:
    orchestrator = _load_generated_orchestrator(live_result)
    workflow_name = str(orchestrator.get("workflow_name") or DEFAULT_WORKFLOW_NAME).strip()
    startup_mode = str(orchestrator.get("workflow_startup_mode") or "").strip()
    triggers = orchestrator.get("triggers") if isinstance(orchestrator.get("triggers"), list) else []

    trigger_events: list[dict[str, Any]] = []
    for trigger in triggers:
        if not isinstance(trigger, dict):
            continue
        event_type = _trigger_event_type(trigger)
        if not event_type:
            continue
        capability_id = str(trigger.get("capability_id") or "").strip()
        trigger_events.append(
            {
                "event_type": event_type,
                "capability_id": capability_id or None,
                "description": str(trigger.get("description") or "").strip(),
            }
        )

    capability_id = next(
        (
            str(item.get("capability_id")).strip()
            for item in trigger_events
            if str(item.get("capability_id") or "").strip()
        ),
        _kebab_from_pascal(workflow_name),
    )

    errors: list[str] = []
    event_types = {str(item.get("event_type") or "") for item in trigger_events}
    if DEFAULT_TRIGGER_EVENT_TYPE not in event_types:
        errors.append(
            f"Generated {workflow_name} did not declare expected trigger {DEFAULT_TRIGGER_EVENT_TYPE!r}."
        )
    if startup_mode != "BackendOnly":
        errors.append(
            f"Generated {workflow_name} startup mode was {startup_mode!r}; expected 'BackendOnly'."
        )

    return {
        "workflow_name": workflow_name or DEFAULT_WORKFLOW_NAME,
        "capability_id": capability_id,
        "startup_mode": startup_mode,
        "trigger_events": trigger_events,
        "source": "live_agentgenerator_bundle",
        "errors": errors,
    }


def build_appgenerator_acceptance_files(
    workflow_integration: dict[str, Any] | None = None,
    *, app_id: str = DEFAULT_APP_ID,
) -> dict[str, str]:
    integration = workflow_integration or default_workflow_integration()
    workflow_name = str(integration.get("workflow_name") or DEFAULT_WORKFLOW_NAME)
    capability_id = str(integration.get("capability_id") or DEFAULT_WORKFLOW_CAPABILITY_ID)
    trigger_events = integration.get("trigger_events") if isinstance(integration.get("trigger_events"), list) else []
    trigger_event_type = DEFAULT_TRIGGER_EVENT_TYPE
    for item in trigger_events:
        if isinstance(item, dict) and str(item.get("event_type") or "").strip():
            trigger_event_type = str(item["event_type"]).strip()
            break
    reaction_id = _reaction_id(capability_id, trigger_event_type)

    data_contract = {
        "version": "1",
        "app_id": app_id,
        "surfaces": [
            {
                "surface_id": "support_tickets",
                "surface_kind": "module",
                "collections": [
                    {
                        "name": "tickets",
                        "scope": "app",
                        "entity": "Ticket", "tenancy": "app_wide", "owner_field": None,
                        "search_by": "ticket_id",
                        "fields": [
                            {"name": name, "type": "string", "required": True}
                            for name in ("app_id", "ticket_id", "customer_name", "issue", "priority")
                        ],
                        "ownership": {
                            "surface_id": "support_tickets",
                            "surface_kind": "module",
                        },
                    }
                ],
            }
        ],
        "shared_collections": [],
    }

    files = {
        "app.json": json.dumps(
            {
                "appId": app_id,
                "appName": "Support Operations",
                "version": "1.0.0",
                "startup": {"landing_spot": "/support-tickets"},
            }
        ),
        "config/ai.json": json.dumps(
            {
                "chat": {"chat_startup_mode": "ask"},
                "workflows": {"entry_point": None},
            }
        ),
        "config/shell.json": json.dumps(
            {
                "navigation": {"autoFromPages": True},
                "header": {"show": True},
            }
        ),
        "ui/route_manifest.json": json.dumps(
            {
                "pages": [
                    {
                        "path": "/support-tickets",
                        "component": "SchemaPage",
                        "label": "Support Tickets",
                        "order": 10,
                        "schema": "support_tickets",
                        "navigation": {"group": "main"},
                        "meta": {"title": "Support Tickets"},
                    }
                ]
            }
        ),
        "ui/pages/support_tickets.yaml": """
schema_version: mozaiks.app_page.v1
name: SupportTickets
route: /support-tickets
title: Support Tickets
page_type: record_list
layout: full-width
sections:
  - id: ticket-list
    primitive: DataTable
    config:
      columns:
        - key: ticket_id
          label: Ticket
      api_endpoint: /api/modules/support_tickets/list_tickets
      data_key: items
      total_key: total
      pagination: true
      pagination_mode: server
      page_size: 20
  - id: ticket-create
    primitive: Form
    config:
      submit_label: Create Ticket
      fields:
        - name: customer_name
          label: Customer
          type: text
          required: true
        - name: issue
          label: Issue
          type: text
          required: true
      submit_action:
        label: Create Ticket
        action_type: submit
        href: /api/modules/support_tickets/create_ticket
  - id: batch-triage
    primitive: Form
    config:
      submit_label: Request Triage
      fields:
        - name: priority
          label: Priority
          type: text
      submit_action:
        label: Request Triage
        action_type: submit
        href: /api/modules/support_tickets/request_batch_triage
""",
        "data/contract.json": json.dumps(data_contract),
        "modules/support_tickets/backend/policy.py": render_module_policy(
            "support_tickets", data_contract["surfaces"][0]["collections"],
        ),
        "security/secrets.yaml": """
version: 1
secrets:
  - env: SUPPORT_WEBHOOK_SECRET
    required: false
""",
        "modules/support_tickets/module.yaml": f"""
schema_version: mozaiks.module.v1
module:
  id: support_tickets
  display_name: Support Tickets
  version: 1.0.0
  description: Support ticket intake and batch triage requests.
  handler: backend.handler:SupportTicketsModule
actions:
  - id: list_tickets
    description: List support tickets visible to the current workspace.
    handler_method: list_tickets
    input_schema:
      type: object
      properties: {{}}
    output_schema:
      type: object
  - id: create_ticket
    description: Create a support ticket.
    handler_method: create_ticket
    input_schema:
      type: object
      required:
        - customer_name
        - issue
      properties:
        customer_name:
          type: string
        issue:
          type: string
        priority:
          type: string
    output_schema:
      type: object
      required: [item]
      properties:
        item:
          type: object
          required: [ticket_id]
          properties:
            ticket_id:
              type: string
    emits:
      - domain.support_ticket.created
  - id: request_batch_triage
    description: Request agentic triage for the current support ticket queue.
    handler_method: request_batch_triage
    input_schema:
      type: object
      properties:
        priority:
          type: string
    output_schema:
      type: object
    emits:
      - {trigger_event_type}
capabilities:
  - capability_id: support_tickets.list
    kind: action
    target: list_tickets
    title: List support tickets
  - capability_id: support_tickets.create
    kind: action
    target: create_ticket
    title: Create support ticket
  - capability_id: support_tickets.request_batch_triage
    kind: action
    target: request_batch_triage
    title: Request batch triage
  - capability_id: {capability_id}
    kind: workflow
    target: {workflow_name}
    title: Run ticket batch triage workflow
""",
        "modules/support_tickets/contracts/events.yaml": f"""
schema_version: mozaiks.events.v1
events:
  - type: domain.support_ticket.created
    version: 1
    description: Emitted after a support ticket is created.
    producer: support_tickets
    payload_schema:
      type: object
      required:
        - ticket_id
  - type: {trigger_event_type}
    version: 1
    description: Emitted when a support ticket queue needs agentic triage.
    producer: support_tickets
    payload_schema:
      type: object
      required:
        - priority
""",
        "modules/support_tickets/contracts/reactions.yaml": f"""
schema_version: mozaiks.reactions.v1
reactions:
  - id: {reaction_id}
    event_type: {trigger_event_type}
    target:
      kind: capability
      capability_id: {capability_id}
    description: Route the support ticket batch request to the generated workflow capability.
""",
        "modules/support_tickets/backend/__init__.py": "",
        "modules/support_tickets/backend/handler.py": """
from . import service


class SupportTicketsModule:
    async def list_tickets(self, ctx, **params):
        return await service.list_tickets(ctx, **params)

    async def create_ticket(self, ctx, **params):
        return await service.create_ticket(ctx, **params)

    async def request_batch_triage(self, ctx, **params):
        return await service.request_batch_triage(ctx, **params)
""",
        "modules/support_tickets/backend/service.py": f'''
from uuid import uuid4

from . import repo


def ticket_document(*, customer_name, issue, priority=None):
    return {{
        "ticket_id": uuid4().hex,
        "customer_name": str(customer_name or "").strip(),
        "issue": str(issue or "").strip(),
        "priority": str(priority or "normal").strip(),
        "status": "open",
    }}


def batch_request_document(*, priority=None):
    return {{
        "priority": str(priority or "all").strip(),
        "status": "requested",
    }}


async def create_ticket(ctx, **params):
    record = ticket_document(
        customer_name=params.get("customer_name"),
        issue=params.get("issue"),
        priority=params.get("priority"),
    )
    created = await repo.insert_ticket(ctx, record)
    await _emit(ctx, "domain.support_ticket.created", created)
    return {{"item": created}}


async def request_batch_triage(ctx, **params):
    request = batch_request_document(priority=params.get("priority"))
    await _emit(ctx, "{trigger_event_type}", request)
    return {{"batch_request": request}}


async def _emit(ctx, event_type, payload):
    emit = getattr(ctx, "emit", None)
    if callable(emit):
        await emit(event_type, payload)
''',
        "modules/support_tickets/backend/repo.py": """
def _collection(ctx):
    persistence = getattr(ctx, "persistence", None)
    if persistence is None:
        return None
    return persistence.collection("support_tickets", "tickets")


async def insert_ticket(ctx, record):
    collection = _collection(ctx)
    if collection is None:
        return record
    await collection.insert_one(dict(record))
    return record
""",
    }
    # backend/schemas.py is code-rendered from the data contract below.
    read_plan = {"capability_packs": [{
        "capability_pack_id": "support_tickets", "capability_source": "generated_module",
        "primary_entities": ["Ticket"],
    }]}
    files.update(materialize_module_actions(files, app_build_plan=read_plan, data_contract=data_contract))
    files.update(materialize_module_schemas(files, app_build_plan=read_plan, data_contract=data_contract))
    files.update(materialize_module_read_implementations(files, app_build_plan=read_plan, data_contract=data_contract))
    files.update(materialize_module_write_implementations(files, app_build_plan=read_plan, data_contract=data_contract))
    return files


def build_appgenerator_acceptance_task_state(files: dict[str, str]) -> dict[str, Any]:
    """Declare the deterministic fixture's task ownership and accepted contributions."""
    prefix = "modules/support_tickets/"
    lanes = [
        ("persistence", "persistence_contract", "DatabaseAgent", ["data/contract.json"], []),
        ("contract", "module_contract", "ConfigMiddlewareAgent", [
            prefix + "module.yaml", prefix + "contracts/events.yaml", prefix + "contracts/reactions.yaml",
        ], ["persistence"]),
        ("models", "data_models", "ModelAgent", [prefix + "backend/schemas.py"], ["contract", "persistence"]),
        ("services", "business_services", "ServiceAgent", [
            prefix + "backend/handler.py", prefix + "backend/service.py", prefix + "backend/repo.py",
            prefix + "backend/policy.py",
        ], ["contract", "models", "persistence"]),
        ("pages", "page_bundle", "AppSchemaAgent", [
            "app.json", "config/ai.json", "config/shell.json", "ui/route_manifest.json", "ui/pages/support_tickets.yaml",
        ], ["contract", "services"]),
    ]
    tasks = [
        {"task_id": "support_" + lane, "task_type": task_type, "initial_agent": agent,
         "capability_pack_id": "support_tickets", "owned_paths": paths,
         "surface_id": "support_tickets", "surface_kind": "ui_only" if lane == "pages" else "module",
         "execution_target": "AppGenerator", "description": f"Emit the support {lane} fixture.",
         "initial_message": "Emit the assigned support fixture using its supplied prerequisite contracts.",
         "acceptance_criteria": ["Preserve declared ownership and prerequisite contracts."],
         "depends_on": ["support_" + dependency for dependency in dependencies]}
        for lane, task_type, agent, paths, dependencies in lanes
    ]
    return {
        "data_contract": json.loads(files["data/contract.json"]),
        "app_build_plan": {
            "agent_message": "Build the support fixture from its approved contracts.",
            "agent_backend_required": True,
            "app_kind": "internal_app", "auth_strategy": "public", "roles": [], "entities": [],
            "build_tasks": tasks,
            "pages": [{"name": "SupportTickets", "route": "/support-tickets", "purpose": "Manage support tickets.",
                       "ui_surface": "declarative_page"}],
            "capability_packs": [{
                "capability_pack_id": "support_tickets", "surface_id": "support_tickets",
                "pack_type": "custom_domain", "label": "Support Tickets",
                "summary": "Manage support tickets and request triage.", "implementation_mode": "declarative_module",
                "surface_kind": "module", "capability_source": "generated_module",
                "primary_entities": ["Ticket"],
                "operations": ["list_tickets", "create_ticket", "request_batch_triage"],
            }],
        },
        "app_task_batch_results": {
            task["task_id"]: {"code_files": [
                {"filename": path, "content": files[path]}
                for path in task["owned_paths"] if path in files
            ]}
            for task in tasks
        },
    }


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel_path, content in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


async def _load_runtime_app(files: dict[str, str], *, temp_prefix: str) -> dict[str, Any]:
    try:
        with tempfile.TemporaryDirectory(prefix=temp_prefix) as temp_dir:
            app_root = Path(temp_dir) / "app"
            _write_files(app_root, files)
            loaded = await AppLoader.load(str(app_root))
            reaction_capability_ids: list[str] = []
            for module in loaded.modules:
                reactions = module.manifests.reactions.reactions if module.manifests.reactions else []
                reaction_capability_ids.extend(
                    reaction.target.capability_id
                    for reaction in reactions
                    if reaction.target.kind == "capability"
                )
            return {
                "loaded": True,
                "app_name": loaded.definition.name,
                "module_ids": [item.name for item in loaded.modules],
                "page_names": [page.name for page in loaded.definition.pages],
                "reaction_capability_ids": reaction_capability_ids,
            }
    except Exception as exc:
        return {"loaded": False, "error": str(exc)}


async def validate_appgenerator_acceptance_handoff(
    *,
    workflow_integration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    integration = workflow_integration or default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    context = ContextVariablesBridge(
        {
            "workflow_name": "AppGenerator",
            "app_id": DEFAULT_APP_ID,
            "chat_id": "live-agentgenerator-appgenerator-handoff",
            "generated_files": files,
            "generated_workflow_name": integration.get("workflow_name"),
            "generated_workflow_capability_id": integration.get("capability_id"),
            "generated_workflow_startup_mode": integration.get("startup_mode"),
            "generated_workflow_trigger_events": integration.get("trigger_events") or [],
            **build_appgenerator_acceptance_task_state(files),
        }
    )

    validation = await validate_app_bundle_from_request(
        {"validation_strategy": "docker", "start_dev_server": False}, context_variables=context,
    )
    acceptance = validation["app_bundle_acceptance_result"]
    export_gate = resolve_export_gate(context)
    loader_result = await _load_runtime_app(
        dict(context.get("generated_files") or {}),
        temp_prefix="mozaiks-appgenerator-acceptance-",
    )

    errors: list[str] = []
    if not acceptance.get("passed"):
        errors.append("App bundle acceptance did not pass.")
    if not export_gate.get("allow_export"):
        errors.extend(str(reason) for reason in export_gate.get("reasons") or [])
    if not loader_result.get("loaded"):
        errors.append(f"Runtime app loader failed: {loader_result.get('error')}")
    capability_id = str(integration.get("capability_id") or "")
    if capability_id and capability_id not in loader_result.get("reaction_capability_ids", []):
        errors.append(f"Runtime app loader did not find workflow reaction capability {capability_id!r}.")

    return _json_safe(
        {
            "success": not errors,
            "validation_errors": errors,
            "workflow_integration": integration,
            "app_bundle_acceptance_status": acceptance.get("status"),
            "app_bundle_validation_evidence": acceptance.get("validation_evidence"),
            "app_validation_result": validation["app_validation_result"],
            "acceptance": acceptance,
            "export_gate": export_gate,
            "runtime_loader": loader_result,
            "context": context.snapshot(),
        }
    )


async def run_deterministic_appgenerator_repair_loop_smoke() -> dict[str, Any]:
    """Prove a scoped handler correction preserves accepted work before export."""

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    accepted_handler = files[SUPPORT_HANDLER_PATH]
    files[SUPPORT_HANDLER_PATH] = accepted_handler.replace(
        "class SupportTicketsModule:", "class UndeclaredSupportHandler:",
    )
    unrelated = {path: content for path, content in files.items() if path != SUPPORT_HANDLER_PATH}
    context = ContextVariablesBridge(
        {
            "workflow_name": "AppGenerator",
            "app_id": DEFAULT_APP_ID,
            "chat_id": "appgenerator-repair-loop-smoke",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            **build_appgenerator_acceptance_task_state(files),
        }
    )

    initial_acceptance = await run_app_bundle_acceptance_gate(
        files=files,
        context_variables=context,
    )
    saved = save_generated_code(StructuredOutputOverlay(context, {
        "code_files": [{"filename": SUPPORT_HANDLER_PATH, "content": accepted_handler}],
    }))
    repaired_validation = await validate_app_bundle_from_request(
        {"validation_strategy": "docker", "start_dev_server": False}, context_variables=context,
    )
    repaired_acceptance = repaired_validation["app_bundle_acceptance_result"]
    export_gate = resolve_export_gate(context)

    from factory_app.workflows.AppGenerator.tools.code_file_utils import (
        admitted_app_file_map,
    )

    packaged_files = admitted_app_file_map(context)
    runtime_loader = await _load_runtime_app(
        dict(context.get("generated_files") or {}),
        temp_prefix="mozaiks-appgenerator-repair-",
    )

    errors: list[str] = []
    if initial_acceptance.get("passed"):
        errors.append("Initial bundle unexpectedly passed despite its undeclared handler class.")
    initial_repair = initial_acceptance.get("bundle_repair") or {}
    if initial_repair.get("status") != "needs_revision":
        errors.append("Initial handler failure did not schedule a repair pass.")
    if initial_repair.get("target_agent") != "ServiceAgent":
        errors.append("Initial handler failure did not route repair to ServiceAgent.")
    if saved.get("saved_files") != [SUPPORT_HANDLER_PATH]:
        errors.append("Scoped repair did not save exactly the handler file.")
    if repaired_acceptance.get("passed") is not True:
        errors.append("Repaired bundle acceptance did not pass.")
    if (repaired_acceptance.get("bundle_repair") or {}).get("status") != "passed":
        errors.append("Bundle repair status did not reset to passed.")
    if packaged_files.get(SUPPORT_HANDLER_PATH) != accepted_handler:
        errors.append("Download packaging merge lost the corrected handler implementation.")
    if any(packaged_files.get(path) != content for path, content in unrelated.items()):
        errors.append("Scoped repair changed unrelated accepted output.")
    if not export_gate.get("allow_export"):
        errors.extend(str(reason) for reason in export_gate.get("reasons") or [])
    if not runtime_loader.get("loaded"):
        errors.append(f"Runtime app loader failed after repair: {runtime_loader.get('error')}")

    return _json_safe(
        {
            "success": not errors,
            "validation_errors": errors,
            "repaired_path": SUPPORT_HANDLER_PATH,
            "initial_acceptance_status": initial_acceptance.get("status"),
            "initial_bundle_repair": initial_repair,
            "repaired_acceptance_status": repaired_acceptance.get("status"),
            "app_validation_result": repaired_validation["app_validation_result"],
            "repaired_bundle_repair": repaired_acceptance.get("bundle_repair"),
            "export_gate": export_gate,
            "packaging": {
                "file_count": len(packaged_files),
                "handler_matches_contract": packaged_files.get(SUPPORT_HANDLER_PATH) == accepted_handler,
                "preserved_unrelated_output": all(packaged_files.get(path) == content for path, content in unrelated.items()),
            },
            "runtime_loader": runtime_loader,
            "context": context.snapshot(),
        }
    )


async def run_live_agentgenerator_to_appgenerator_acceptance_smoke(
    *,
    timeout_seconds: float = 600.0,
    enable_telemetry: bool = False,
) -> dict[str, Any]:
    load_dotenv(REPO_ROOT / ".env")
    live_result = await run_live_agentgenerator_pack_smoke(
        timeout_seconds=timeout_seconds,
        enable_telemetry=enable_telemetry,
    )
    if not live_result.get("success"):
        return _json_safe(
            {
                "success": False,
                "validation_errors": [
                    "Live AgentGenerator pack smoke failed before AppGenerator acceptance."
                ],
                "live_agentgenerator": live_result,
            }
        )

    integration = workflow_integration_from_live_agentgenerator(live_result)
    integration_errors = [str(item) for item in integration.get("errors") or []]
    if integration_errors:
        return _json_safe(
            {
                "success": False,
                "validation_errors": integration_errors,
                "live_agentgenerator": {
                    "success": live_result.get("success"),
                    "bundle_root": live_result.get("bundle_root"),
                    "task_batch_meta": live_result.get("task_batch_meta"),
                    "task_run_trace": live_result.get("task_run_trace"),
                    "validation": live_result.get("validation"),
                    "semantic_drift": live_result.get("semantic_drift"),
                    "promotion": live_result.get("promotion"),
                },
                "workflow_integration": integration,
            }
        )

    acceptance_result = await validate_appgenerator_acceptance_handoff(
        workflow_integration=integration,
    )
    errors = list(acceptance_result.get("validation_errors") or [])
    return _json_safe(
        {
            "success": not errors,
            "validation_errors": errors,
            "live_agentgenerator": {
                "success": live_result.get("success"),
                "app_id": live_result.get("app_id"),
                "bundle_root": live_result.get("bundle_root"),
                "active_workflows_root": live_result.get("active_workflows_root"),
                "task_batch_meta": live_result.get("task_batch_meta"),
                "task_run_trace": live_result.get("task_run_trace"),
                "validation": live_result.get("validation"),
                "semantic_drift": live_result.get("semantic_drift"),
                "promotion": live_result.get("promotion"),
            },
            "workflow_integration": integration,
            "appgenerator_acceptance": acceptance_result,
        }
    )


async def run_deterministic_appgenerator_acceptance_smoke() -> dict[str, Any]:
    return await validate_appgenerator_acceptance_handoff(
        workflow_integration=default_workflow_integration(),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the live AgentGenerator to deterministic AppGenerator acceptance smoke. "
            "Use --skip-agentgenerator for the no-live AppGenerator fixture gate."
        )
    )
    parser.add_argument("--timeout-seconds", type=float, default=600.0)
    parser.add_argument(
        "--skip-agentgenerator",
        action="store_true",
        help="Run only the deterministic AppGenerator acceptance half.",
    )
    parser.add_argument(
        "--repair-loop",
        action="store_true",
        help="Run the deterministic AppGenerator ownership-scoped handler repair and export-gate smoke.",
    )
    parser.add_argument(
        "--enable-telemetry",
        action="store_true",
        help="Opt into AG2 telemetry middleware during the live smoke. Disabled by default.",
    )
    args = parser.parse_args()

    if args.repair_loop:
        payload = asyncio.run(run_deterministic_appgenerator_repair_loop_smoke())
    elif args.skip_agentgenerator:
        payload = asyncio.run(run_deterministic_appgenerator_acceptance_smoke())
    else:
        payload = asyncio.run(
            run_live_agentgenerator_to_appgenerator_acceptance_smoke(
                timeout_seconds=float(args.timeout_seconds),
                enable_telemetry=bool(args.enable_telemetry),
            )
        )
    print(json.dumps(payload, indent=2), flush=True)
    return 0 if payload.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
