from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.app_build_plan import app_build_plan
from factory_app.workflows.AppGenerator.tools.app_validation import run_app_bundle_acceptance_gate
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from factory_app.workflows.AppGenerator.tools.generate_and_download import (
    _selected_capability_packs as _build_record_packs,
)
from factory_app.workflows.AppGenerator.tools.generated_bundle_scanner import scan_generated_bundle
from factory_app.workflows.AppGenerator.tools.resolve_managed_capability_templates import (
    resolve_declared_pack_output_paths,
)
from mozaiksai.core.auth.adapters.registry import reset_auth_adapter
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.validation import (
    GeneratedAppValidationRequest,
    validate_generated_app_bundle,
    validate_generated_app_candidate,
)
from tests.factory_context import factory_context
from tests.import_utils import import_module_directly
from tests.reviewed_pack_fixture import reviewed_pack_fixture

WORKSPACE = Path(__file__).resolve().parents[1]
WORKFLOWS_ROOT = WORKSPACE / "factory_app" / "workflows"
PACK_ROOT = WORKSPACE / "factory_app" / "build_context" / "operator_readiness"
BUILD_TIMESTAMP = "2026-08-13T20:00:00+00:00"
LATER_BUILD_TIMESTAMP = "2026-08-13T21:00:00+00:00"
PACK_OUTPUT_PATHS = frozenset(
    {
        "config/operator_readiness.yaml",
        "docs/operations/operator-readiness.md",
        "scripts/check_operator_readiness_local.ps1",
    }
)


class _Context:
    def __init__(self, initial: dict[str, Any] | None = None, *, reviewed_pack_ids=None) -> None:
        self.data = factory_context(initial)
        if reviewed_pack_ids is not None:
            self.data = reviewed_pack_fixture(self.data, reviewed_pack_ids)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class _FakeMongoAdmin:
    async def command(self, *_args: Any, **_kwargs: Any) -> dict[str, int]:
        return {"ok": 1}


class _FakeMongoClient:
    def __init__(self) -> None:
        self.admin = _FakeMongoAdmin()

    def __getitem__(self, _name: str) -> _FakeMongoClient:
        return self

    def __getattr__(self, _name: str) -> _FakeMongoClient:
        return self

    async def command(self, *_args: Any, **_kwargs: Any) -> dict[str, int]:
        return {"ok": 1}

    def close(self) -> None:
        return None


def _selected_packs() -> list[dict[str, str]]:
    return [
        {
            "id": "operator_readiness",
            "capability_source": "config_file",
            "pack_source_path": str(PACK_ROOT),
        }
    ]


def _load_models() -> dict[str, type]:
    workflow_manager = import_module_directly("mozaiksai.core.workflow.workflow_manager")
    structured = import_module_directly("mozaiksai.core.workflow.outputs.structured")
    workflow_manager.UnifiedWorkflowManager._instance = None
    workflow_manager.initialize_workflows(base_path=str(WORKFLOWS_ROOT))
    structured._workflow_models.clear()
    structured._workflow_registries.clear()
    models, _ = structured.load_workflow_structured_outputs("AppGenerator")
    return models


def _plan_payload() -> dict[str, Any]:
    return {
        "AppBuildPlan": {
            "agent_message": "Materialize the deterministic reports application.",
            "app_kind": "operations_dashboard",
            "pages": [
                {
                    "name": "Reports",
                    "route": "/reports",
                    "purpose": "Review generated operational reports.",
                    "primary_entities": ["Report"],
                    "primary_actions": ["list_reports"],
                    "ui_layout": "full-width",
                    "ui_surface": "declarative_page",
                    "page_type_hint": "record_list",
                    "sections_hint": [
                        {
                            "primitive": "DataTable",
                            "config_hint": json.dumps(
                                {
                                    "columns": ["id", "title", "status"],
                                    "search": True,
                                },
                                sort_keys=True,
                            ),
                            "section_id_hint": "reports-table",
                            "data_source": {"module_id": "reports", "action_id": "list_reports"},
                            "title_hint": "Reports",
                        }
                    ],
                }
            ],
            "entities": [{"name": "Report", "operations": ["read"], "notes": None}],
            "roles": [],
            "auth_strategy": "public",
            "service_scope": ["reports"],
            "frontend_scope": ["reports"],
            "theme_preferences": "high-contrast operations workspace",
            "brand_intent": None,
            "capability_packs": [
                {
                    "capability_pack_id": "operator_readiness",
                    "surface_id": "operator_readiness",
                    "surface_kind": "app_policy",
                    "pack_type": "custom_domain",
                    "label": "Operator Readiness",
                    "summary": "Deterministic local readiness evidence.",
                    "implementation_mode": "hybrid",
                    "capability_source": "config_file",
                }
            ],
            "readiness_profile": "host_operator_platform",
            "revenue_model": "free",
            "external_integrations": [],
            "agent_backend_required": False,
            "build_tasks": [
                {
                    "task_id": "reports.contract",
                    "task_type": "module_contract",
                    "capability_pack_id": "reports",
                    "surface_id": "reports",
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ConfigMiddlewareAgent",
                    "description": "Materialize the reports module contract.",
                    "initial_message": "Emit the canonical reports module and event contracts.",
                    "owned_paths": [
                        "modules/reports/module.yaml",
                        "modules/reports/contracts/events.yaml",
                        "modules/reports/contracts/reactions.yaml",
                    ],
                    "depends_on": [],
                    "acceptance_criteria": ["Action and event references close."],
                },
                {
                    "task_id": "reports.models",
                    "task_type": "data_models",
                    "capability_pack_id": "reports",
                    "surface_id": "reports",
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ModelAgent",
                    "description": "Materialize typed report schemas.",
                    "initial_message": "Emit the report schema implementation.",
                    "owned_paths": ["modules/reports/backend/schemas.py"],
                    "depends_on": ["reports.contract"],
                    "acceptance_criteria": ["Report schema is typed."],
                },
                {
                    "task_id": "reports.services",
                    "task_type": "business_services",
                    "capability_pack_id": "reports",
                    "surface_id": "reports",
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ServiceAgent",
                    "description": "Materialize report handler and service code.",
                    "initial_message": "Emit contract-bound Python implementations.",
                    "owned_paths": [
                        "modules/reports/backend/handler.py",
                        "modules/reports/backend/service.py",
                    ],
                    "depends_on": ["reports.models"],
                    "acceptance_criteria": ["Handler implements every declared action and reaction."],
                },
                {
                    "task_id": "reports.page",
                    "task_type": "page_bundle",
                    "capability_pack_id": None,
                    "surface_id": "reports_page",
                    "surface_kind": "ui_only",
                    "execution_target": "AppGenerator",
                    "initial_agent": "AppSchemaAgent",
                    "description": "Materialize the schema-native reports route.",
                    "initial_message": "Emit app.json, semantic theme tokens, and the reports page.",
                    "owned_paths": ["app.json", "brand/theme_config.json", "ui/pages/reports.yaml"],
                    "depends_on": ["reports.services"],
                    "acceptance_criteria": ["Page action resolves to reports.list_reports."],
                },
            ],
            "pending_schema_migration": None,
            "generation_order": [
                "reports.contract",
                "reports.models",
                "reports.services",
                "reports.page",
            ],
            "carry_forward_decisions": [],
        }
    }


def _typed_task_outputs(models: dict[str, type]) -> dict[str, dict[str, Any]]:
    empty_object = {"type": "object", "description": None, "items_type": None, "properties": []}
    event = "domain.reports.report_viewed"
    config_output = models["ConfigMiddlewareOutput"].model_validate(
        {
            "mode": "module_contract_bundle",
            "service_foundation_bundle": None,
            "module_contract": {
                "module_id": "reports",
                "module_yaml": {
                    "schema_version": "mozaiks.module.v1",
                    "module": {
                        "id": "reports", "display_name": "Reports", "version": "1.0.0",
                        "type": "standard", "description": "Operational reports.",
                        "owner": "app", "visibility": "internal", "handler": "backend.handler:ReportsModule",
                    },
                    "permissions": [],
                    "actions": [{
                        "id": "list_reports", "description": "List operational reports.",
                        "handler_method": "list_reports", "emits": [event], "permissions": [],
                        "input_schema": empty_object,
                        "output_schema": {
                            **empty_object,
                            "properties": [{
                                "name": "reports", "type": "array", "items_type": "object",
                                "description": None, "required": False, "enum_values": [],
                                "items_properties": [
                                    {"name": name, "type": "string", "description": None,
                                     "items_type": None, "required": False, "enum_values": []}
                                    for name in ("id", "title", "status")
                                ],
                            }],
                        },
                    }],
                    "capabilities": [{
                        "capability_id": "reports.view", "kind": "action", "target": "list_reports",
                        "title": "View reports", "permissions": [], "input_schema": None,
                    }],
                },
                "events_yaml": {
                    "schema_version": "mozaiks.events.v1",
                    "events": [{
                        "type": event, "version": 1, "description": "A report list was viewed.",
                        "producer": "reports", "payload_schema": empty_object,
                    }],
                },
                "reactions_yaml": {
                    "schema_version": "mozaiks.reactions.v1",
                    "reactions": [{
                        "id": "record_report_view", "event_type": event,
                        "target": {
                            "kind": "handler", "handler_method": "record_report_view",
                            "capability_id": None, "notification_id": None,
                        },
                        "idempotency_key": "report-view:{event.id}", "permissions": [],
                    }],
                },
                "fixtures_yaml": None, "notifications_yaml": None, "settings_yaml": None,
                "admin_yaml": None, "profile_yaml": None, "relationships_yaml": None,
                "runtime_extensions_yaml": None, "python_stubs": [], "js_stubs": [],
            },
            "deleted_files": None,
            "agent_message": "Materialized reports contracts.",
        }
    )
    model_output = models["ModelOutput"].model_validate(
        {
            "model_files": [
                {
                    "path": "modules/reports/backend/schemas.py",
                    "entity_name": "Report",
                    "purpose": "Typed report response.",
                    "content": "from typing import TypedDict\n\nclass Report(TypedDict):\n    id: str\n    title: str\n    status: str\n",
                }
            ],
            "agent_message": "Materialized report schemas.",
        }
    )
    service_output = models["ServiceOutput"].model_validate(
        {
            "python_files": [
                {
                    "path": "modules/reports/backend/handler.py",
                    "kind": "handler",
                    "purpose": "Contract-bound reports dispatch.",
                    "contract_refs": ["module_yaml.actions[list_reports]"],
                    "content": (
                        "from .service import ReportsService\n\n"
                        "class ReportsModule:\n"
                        "    async def list_reports(self, ctx, **params):\n"
                        "        return await ReportsService().list_reports(ctx, **params)\n\n"
                        "    async def record_report_view(self, ctx, **params):\n"
                        "        return {\"recorded\": True}\n"
                    ),
                },
                {
                    "path": "modules/reports/backend/service.py",
                    "kind": "service",
                    "purpose": "Bounded report behavior behind the module contract.",
                    "contract_refs": ["module_yaml.actions[list_reports]"],
                    "content": (
                        "class ReportsService:\n"
                        "    async def list_reports(self, ctx, **params):\n"
                        "        return {\"reports\": [{\"id\": \"report-1\", \"title\": \"Readiness\", \"status\": \"ready\"}]}\n"
                    ),
                },
            ],
            "deleted_files": None,
            "agent_message": "Materialized report runtime code.",
        }
    )
    schema_output = models["AppSchemaOutput"].model_validate(
        {
            "agent_message": "Materialized the reports application shell.",
            "manifest": {
                "app_name": "Deterministic Reports",
                "description": "Offline deterministic materialization proof.",
                "tagline": None,
                "value_proposition": None,
                "version": "1.0.0",
                "auth_strategy": "public",
                "roles": [],
                "default_route": "/reports",
                "pages": ["reports"],
                "custom_routes": [],
            },
            "pages": [
                {
                    "schema_version": "mozaiks.app_page.v1",
                    "name": "Reports",
                    "route": "/reports",
                    "title": "Reports",
                    "page_type": "record_list",
                    "layout": "grid",
                    "shell_mode": "standard",
                    "roles": None,
                    "navigation": None,
                    "meta": None,
                    "sections": [{
                        "id": "reports-table", "primitive": "DataTable",
                        "config": {
                            "columns": [{"key": key, "label": key.title(), "type": "text", "width": None} for key in ("id", "title", "status")],
                            "data_source": {"module_id": "reports", "action_id": "list_reports"}, "search": True,
                            "data_key": "reports",
                        },
                    }],
                }
            ],
            "custom_route_bundle": None,
            "theme_config_patch": {
                "theme": {
                    "primary": "#0f766e",
                    "variant": "professional",
                    "radius": "6px",
                    "font": "IBM Plex Sans",
                    "font_heading": "IBM Plex Serif",
                    "appearance": "light",
                    "density": "compact",
                    "branding": None,
                },
                "identity": {
                    "name": "Deterministic Reports",
                    "tagline": "Operational clarity",
                    "app_name": "Deterministic Reports",
                },
                "fonts": None,
            },
            "shell_config": None,
            "asset_manifest": None,
        }
    )
    return {
        "reports.contract": config_output.model_dump(mode="json"),
        "reports.models": model_output.model_dump(mode="json"),
        "reports.services": service_output.model_dump(mode="json"),
        "reports.page": schema_output.model_dump(mode="json"),
    }


async def _materialize(
    models: dict[str, type],
    *,
    build_timestamp: str = BUILD_TIMESTAMP,
) -> tuple[dict[str, str], _Context]:
    typed_plan = models["AppBuildPlanOutput"].model_validate(_plan_payload())
    context = _Context(
        {
            "app_id": "deterministic-reports",
            "app_name": "Deterministic Reports",
            "app_slug": "deterministic-reports",
            "build_timestamp": build_timestamp,
            "readiness_profile": "host_operator_platform",
            "evidence_mode": "local_no_spend",
            "capability_packs": _selected_packs(),
        }, reviewed_pack_ids=["operator_readiness"],
    )
    plan = typed_plan.AppBuildPlan.model_dump(mode="json")
    app_build_plan(AppBuildPlan=plan, context_variables=context)
    context.set("app_task_batch_results", _typed_task_outputs(models))
    assembled = await assemble_app_tasks(context_variables=context)
    files = {str(item["filename"]): str(item["content"]) for item in assembled["code_files"]}
    return files, context


def _write_bundle(root: Path, files: dict[str, str]) -> None:
    for relative_path, content in files.items():
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_typed_plan_rejects_unknown_taxonomy() -> None:
    models = _load_models()
    invalid = deepcopy(_plan_payload())
    invalid["AppBuildPlan"]["pages"][0]["page_type_hint"] = "invented_dashboard"

    with pytest.raises(ValidationError, match="page_type_hint"):
        models["AppBuildPlanOutput"].model_validate(invalid)


def test_plan_rejects_unresolved_task_reference() -> None:
    models = _load_models()
    typed_plan = models["AppBuildPlanOutput"].model_validate(_plan_payload())
    plan = typed_plan.AppBuildPlan.model_dump(mode="json")
    plan["build_tasks"][1]["depends_on"] = ["missing.contract"]

    with pytest.raises(ValueError, match="unknown task ids"):
        app_build_plan(AppBuildPlan=plan, context_variables=_Context({"capability_packs": _selected_packs()}, reviewed_pack_ids=["operator_readiness"]))


@pytest.mark.asyncio
async def test_materializer_rejects_path_traversal() -> None:
    models = _load_models()
    files, context = await _materialize(models)
    context.set(
        "code_files",
        [
            *[{"filename": path, "content": content} for path, content in files.items()],
            {"filename": "../../outside.txt", "content": "escape"},
            {"filename": "config/safe.txt", "content": "inside"},
        ],
    )
    assembled = await assemble_app_tasks(context_variables=context)
    paths = [str(item["filename"]) for item in assembled["code_files"]]

    assert "../../outside.txt" not in paths
    assert "config/safe.txt" in paths
    assert all(not Path(path).is_absolute() and ".." not in Path(path).parts for path in paths)
    assert files


def test_basic_table_config_does_not_acquire_resource_table_fields() -> None:
    models = _load_models()
    for name in ("AppPageSection", "AppPageChildSection"):
        section = models[name].model_validate({
            "id": "reports-table", "primitive": "DataTable",
            "config": {"columns": [{"key": "title", "label": "Title", "type": "text", "width": None}]},
        })
        config = section.model_dump(mode="json")["config"]
        assert config["search_keys"] is None
        for resource_only in ("filters", "default_filter", "sorts", "default_sort", "search_placeholder"):
            assert resource_only not in config


def test_operator_readiness_registers_only_declared_safe_pack_outputs() -> None:
    assert resolve_declared_pack_output_paths(_selected_packs()) == PACK_OUTPUT_PATHS

    base_files = {"app.json": "{}"}
    for unsafe_path in (
        "docs/operations/undeclared.md",
        "config/operator_readiness.yml",
        "/config/operator_readiness.yaml",
        "../config/operator_readiness.yaml",
    ):
        errors = scan_generated_bundle(
            {**base_files, unsafe_path: "unexpected"},
            capability_packs=_selected_packs(),
        )
        assert errors, f"Pack path guard accepted undeclared or unsafe path: {unsafe_path}"


@pytest.mark.asyncio
async def test_typed_plan_materializes_validates_loads_and_serves_same_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = _load_models()
    files_one, context_one = await _materialize(models, build_timestamp=BUILD_TIMESTAMP)
    files_two, _ = await _materialize(models, build_timestamp=BUILD_TIMESTAMP)
    files_later, _ = await _materialize(models, build_timestamp=LATER_BUILD_TIMESTAMP)

    required = {
        "app.json",
        "brand/theme_config.json",
        "ui/pages/reports.yaml",
        "modules/reports/module.yaml",
        "modules/reports/contracts/events.yaml",
        "modules/reports/contracts/reactions.yaml",
        "modules/reports/backend/handler.py",
        "modules/reports/backend/service.py",
        "modules/reports/backend/schemas.py",
        "config/operator_readiness.yaml",
        "scripts/check_operator_readiness_local.ps1",
        "docs/operations/operator-readiness.md",
    }
    assert required <= files_one.keys()
    assert list(files_one) == sorted(files_one)
    assert yaml.safe_load(files_one["config/operator_readiness.yaml"])["readiness_profile"] == "host_operator_platform"
    assert "{{ readiness_profile }}" not in files_one["config/operator_readiness.yaml"]
    page = yaml.safe_load(files_one["ui/pages/reports.yaml"])
    assert page["sections"][0]["primitive"] == "DataTable"
    assert page["sections"][0]["config"]["api_endpoint"] == "/api/modules/reports/list_reports"
    assert files_one == files_two

    changed_paths = {
        path
        for path in files_one
        if files_one[path] != files_later[path]
    }
    assert changed_paths == {"provenance.yaml", ".mozaiks/pack_provenance.json"}
    app_provenance = yaml.safe_load(files_one["provenance.yaml"])
    later_app_provenance = yaml.safe_load(files_later["provenance.yaml"])
    assert app_provenance["created_with"].pop("timestamp") == BUILD_TIMESTAMP
    assert later_app_provenance["created_with"].pop("timestamp") == LATER_BUILD_TIMESTAMP
    assert app_provenance == later_app_provenance
    pack_provenance = json.loads(files_one[".mozaiks/pack_provenance.json"])
    later_pack_provenance = json.loads(files_later[".mozaiks/pack_provenance.json"])
    assert pack_provenance.pop("generated_at") == BUILD_TIMESTAMP
    assert later_pack_provenance.pop("generated_at") == LATER_BUILD_TIMESTAMP
    assert pack_provenance == later_pack_provenance

    plan = context_one.get("app_build_plan")
    validation = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files=files_one,
            build_tasks=plan["build_tasks"],
            capability_packs=_selected_packs(),
        )
    )
    assert scan_generated_bundle(files_one, capability_packs=_selected_packs(), context_variables=context_one) == []
    # operator_readiness renders only .j2 templates. Validation never renders them, so the public
    # facade, which has no build context, verifies their declared outputs and the pinned identity.
    assert validation.passed is True, validation.diagnostics
    assert [item["pack_id"] for item in validation.resolved_capability_packs] == ["operator_readiness"]

    # A Studio refinement candidate is validated with {"app_id": ...} and its build record's pack rows.
    candidate = await validate_generated_app_candidate(
        files=dict(files_one), app_id="deterministic-reports", validation_strategy="docker",
        capability_packs=_build_record_packs(context_one),
    )
    acceptance_result = candidate["app_bundle_acceptance_result"]
    assert acceptance_result["validation_evidence"]["failed"] == [], acceptance_result["failed_tests"]
    assert acceptance_result["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]

    acceptance = await run_app_bundle_acceptance_gate(
        files=files_one,
        context_variables=context_one,
        capability_packs=_selected_packs(),
    )
    assert acceptance["status"] == "pending", acceptance
    assert acceptance["validation_evidence"]["failed"] == []
    assert acceptance["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]
    assert context_one.get("generated_files") == files_one

    app_root = tmp_path / "app"
    _write_bundle(app_root, files_one)

    loaded = await AppLoader.load(str(app_root))
    assert loaded.definition.name == "Deterministic Reports"
    assert [module.name for module in loaded.modules] == ["reports"]
    assert [page.name for page in loaded.definition.pages] == ["reports"]

    fake_mongo_client = _FakeMongoClient()
    monkeypatch.setenv("PLATFORM_PATH", str(app_root))
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("MOZAIKS_DATABASE_STARTUP_POLICY", "best_effort")
    monkeypatch.setattr("mozaiksai.hosts.runtime.get_mongo_client", lambda: fake_mongo_client)
    monkeypatch.setattr("mozaiksai.core.startup.validation.get_mongo_client", lambda: fake_mongo_client)
    reset_auth_adapter()

    from mozaiksai.hosts import platform

    monkeypatch.setattr(platform.runtime_app, "mongo_client", fake_mongo_client)
    with TestClient(platform.app, raise_server_exceptions=False) as client:
        health = client.get("/health")
        assert health.status_code == 200, health.text
        assert health.json()["status"] == "ok"

        page_response = client.get("/api/pages/reports")
        assert page_response.status_code == 200, page_response.text
        assert page_response.json()["sections"][0]["config"]["api_endpoint"] == (
            "/api/modules/reports/list_reports"
        )

        action_response = client.post(
            "/api/modules/reports/list_reports",
            json={"params": {}},
        )
        assert action_response.status_code == 200, action_response.text
        assert action_response.json() == {
            "reports": [
                {"id": "report-1", "title": "Readiness", "status": "ready"}
            ]
        }
