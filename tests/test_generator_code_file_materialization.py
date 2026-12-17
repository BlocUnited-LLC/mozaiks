from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

import pytest
import yaml
from pydantic import ValidationError

from factory_app.workflows.AppGenerator.tools.assembly_phase import _merge_code_files
from factory_app.workflows.AppGenerator.tools.code_file_utils import (
    extract_code_file_map_from_payload as extract_appgenerator_code_file_map,
)
from factory_app.workflows.AppGenerator.tools.code_file_utils import save_generated_code
from factory_app.workflows.AppGenerator.tools.save_admin_registry import save_admin_registry
from mozaiksai.core.runtime.app.module_loader import (
    ModuleDefinition,
    ModuleReactionsManifest,
    ModuleSettingsManifest,
    SettingDef,
)
from mozaiksai.core.runtime.composition.schema_validation import validate_json_schema
from mozaiksai.core.semantics.closed_contract_schema import import_closed_contract_schema
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.structured_output_overlay import StructuredOutputOverlay
from mozaiksai.core.workflow.generator_support.code_files import (
    extract_code_file_entries_from_payload,
    extract_code_file_map_from_payload,
)
from mozaiksai.core.workflow.outputs.structured import build_models_from_config


def _typed_schema():
    return {
        "type": "object", "description": None, "items_type": None,
        "properties": [
            {"name": "name", "type": "string", "description": "Customer name", "required": True,
             "enum_values": ["Alice", "Bob"], "items_type": None},
            {"name": "tags", "type": "array", "description": None, "required": False,
             "enum_values": [], "items_type": "string"},
        ],
    }


def test_typed_schema_materialization_matches_runtime_validation_without_mutating_source():
    schema = _typed_schema()
    payload = {"module_contract": {
        "module_id": "customers",
        "module_yaml": {"actions": [{"input_schema": schema, "output_schema": schema}],
                        "capabilities": [{"input_schema": schema}]},
        "events_yaml": {"events": [{"payload_schema": schema}]},
    }}
    files = extract_code_file_map_from_payload(payload)
    manifest = yaml.safe_load(files["modules/customers/module.yaml"])
    event_schema = yaml.safe_load(files["modules/customers/contracts/events.yaml"])["events"][0]["payload_schema"]
    request = manifest["actions"][0]["input_schema"]
    assert request == manifest["capabilities"][0]["input_schema"]
    import_closed_contract_schema(request)
    for compiled in (request, manifest["actions"][0]["output_schema"], event_schema):
        assert compiled["required"] == ["name"]
        assert "required" not in compiled["properties"]["name"]
        assert validate_json_schema({"name": "Alice", "tags": ["staff"]}, compiled) is None
        assert validate_json_schema({"name": "Unknown"}, compiled).category == "value_invalid"
        assert validate_json_schema({}, compiled).category == "value_invalid"
        assert validate_json_schema({"name": "Alice", "tags": [2]}, compiled).category == "value_invalid"
    assert validate_json_schema({"name": "Alice", "extra": True}, request).category == "value_invalid"
    assert event_schema["properties"]["name"]["description"] == "Customer name"
    assert validate_json_schema({"name": "Alice", "extra": True}, event_schema) is None
    assert schema == _typed_schema()


@pytest.mark.parametrize("invalid", ["duplicate", "retired_required", "array_type", "nested_object"])
def test_typed_schema_materialization_rejects_unrepresentable_contracts(invalid):
    schema = _typed_schema()
    if invalid == "duplicate":
        schema["properties"].append(dict(schema["properties"][0]))
    elif invalid == "retired_required":
        schema["required"] = []
    elif invalid == "array_type":
        schema["properties"][1]["items_type"] = "imaginary"
    else:
        schema["properties"][1]["type"] = "object"
        schema["properties"][1]["items_type"] = None
    with pytest.raises(ValueError):
        extract_code_file_map_from_payload({"module_contract": {
            "module_id": "customers", "module_yaml": {"actions": [{"input_schema": schema}]},
        }})


def test_module_only_bundle_round_trips_through_generator_and_runtime_contracts() -> None:
    config = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "factory_app/workflows/AppGenerator/structured_outputs.yaml")
        .read_text(encoding="utf-8")
    )
    bundle_model = build_models_from_config(config["models"])["ModuleContractBundle"]
    bundle = bundle_model.model_validate({
        "module_id": "customers",
        "module_yaml": {
            "schema_version": "mozaiks.module.v1",
            "module": {
                "id": "customers", "display_name": "Customers", "version": "1.0.0",
                "type": "standard", "description": "Customer records", "owner": "app",
                "visibility": "private", "handler": "backend.handler:CustomersModule",
                "user_data_scope": False,
            },
            "permissions": [], "actions": [], "capabilities": [],
        },
        **dict.fromkeys([
            "events_yaml", "reactions_yaml", "notifications_yaml", "settings_yaml", "admin_yaml",
            "profile_yaml", "relationships_yaml", "runtime_extensions_yaml",
        ]),
        "python_stubs": [], "js_stubs": [],
    })

    file_map = extract_code_file_map_from_payload({"module_contract": bundle.model_dump(mode="json")})

    assert set(file_map) == {"modules/customers/module.yaml"}
    module = ModuleDefinition.model_validate(yaml.safe_load(file_map["modules/customers/module.yaml"]))
    assert module.name == "customers"


def test_generated_module_settings_load_through_the_runtime_settings_contract() -> None:
    """Every settings field and type the generator can emit is one the module loader accepts."""
    models = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "factory_app/workflows/AppGenerator/structured_outputs.yaml")
        .read_text(encoding="utf-8")
    )["models"]
    generator_setting = models["ModuleSetting"]["fields"]
    assert set(generator_setting) == set(SettingDef.model_fields)
    setting_types = generator_setting["type"]["values"]
    assert set(setting_types) == set(get_args(SettingDef.model_fields["type"].annotation))

    settings = [
        {"id": f"{kind}_setting", "label": kind.title(), "type": kind, "default": default,
         "description": None, "enum_values": None}
        for kind, default in (("string", "USD"), ("integer", 25), ("boolean", True))
    ]
    settings.append({"id": "enum_setting", "label": "Cadence", "type": "enum", "default": "weekly",
                     "description": "Digest cadence.", "enum_values": ["daily", "weekly"]})
    settings_model = build_models_from_config(models, exact_model_ids=frozenset(models))["ModuleSettingsManifest"]
    generated = settings_model.model_validate({
        "schema_version": "mozaiks.settings.v1",
        "settings": settings,
        "features": [{"id": "beta", "label": "Beta", "type": "boolean", "default": False}],
    })

    file_map = extract_code_file_map_from_payload({"module_contract": {
        "module_id": "customers",
        "module_yaml": {"schema_version": "mozaiks.module.v1", "id": "customers", "actions": []},
        "settings_yaml": generated.model_dump(mode="json"),
    }})
    loaded = ModuleSettingsManifest.model_validate(
        yaml.safe_load(file_map["modules/customers/contracts/settings.yaml"])
    )

    assert {setting.type for setting in loaded.settings} == set(setting_types)
    assert loaded.defaults() == {
        "string_setting": "USD", "integer_setting": 25, "boolean_setting": True, "enum_setting": "weekly",
    }
    assert loaded.settings[-1].enum_values == ["daily", "weekly"]


@pytest.mark.parametrize("name", [
    "events", "reactions", "notifications", "settings", "admin", "profile", "relationships",
])
def test_null_module_manifest_cannot_be_resurrected_by_raw_output(name: str) -> None:
    """A null typed companion means the module declares none: the raw copy is dropped."""
    payload = {
        "module_contract": {"module_id": "customers", f"{name}_yaml": None},
        "code_files": [{"filename": f"modules/customers/contracts/{name}.yaml", "content": "{}"}],
    }

    assert f"modules/customers/contracts/{name}.yaml" not in extract_code_file_map_from_payload(payload)


def test_null_module_yaml_cannot_be_replaced_by_raw_output() -> None:
    """module.yaml is required, so a raw copy without its typed field is rejected."""
    payload = {
        "module_contract": {"module_id": "customers", "module_yaml": None},
        "code_files": [{"filename": "modules/customers/module.yaml", "content": "{}"}],
    }
    with pytest.raises(ValueError, match="module_contract.module_yaml is null"):
        extract_code_file_map_from_payload(payload)


def test_extract_code_file_map_preserves_empty_package_markers() -> None:
    payload = {
        "code_files": [
            {"filename": "services/__init__.py", "content": ""},
            {
                "filename": "services/integrations/__init__.py",
                "content": "",
                "filecontent": "raise RuntimeError('must not override explicit empty content')",
            },
            {"filename": "services/missing.py", "content": None},
        ],
    }

    expected = {"services/__init__.py": "", "services/integrations/__init__.py": ""}
    assert extract_code_file_map_from_payload(payload) == expected
    assert {item["filename"]: item["content"] for item in _merge_code_files([payload])} == expected


def test_extract_code_file_map_materializes_typed_service_output() -> None:
    payload = {
        "python_files": [
            {
                "path": "modules/task_manager/backend/handler.py",
                "kind": "handler",
                "purpose": "Implements module actions.",
                "contract_refs": ["module_yaml.actions[*].handler_method"],
                "content": "class TaskManagerModule:\n    pass\n",
            }
        ],
        "code_files": [
            {
                "filename": "modules/task_manager/backend/handler.py",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map["modules/task_manager/backend/handler.py"] == "class TaskManagerModule:\n    pass\n"


def test_extract_code_file_map_materializes_typed_database_output() -> None:
    payload = {
        "database_files": [
            {
                "path": "data/contract.json",
                "kind": "data_contract_json",
                "purpose": "Data contract artifact.",
                "entity_refs": ["project"],
                "content": "{\"collections\":[]}\n",
            }
        ],
        "code_files": [
            {
                "filename": "data/contract.json",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map["data/contract.json"] == "{\"collections\":[]}\n"


def test_extract_code_file_map_unwraps_provider_output_envelope() -> None:
    payload = {
        "DatabaseOutput": {
            "database_files": [
                {
                    "path": "data/contract.json",
                    "kind": "data_contract_json",
                    "purpose": "Data contract artifact.",
                    "entity_refs": ["ticket"],
                    "content": "{\"surfaces\":[]}\n",
                }
            ],
            "pending_schema_migration": None,
            "agent_message": "Staged data contract.",
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map == {"data/contract.json": "{\"surfaces\":[]}\n"}


def test_extract_code_file_map_canonicalizes_module_contract_paths() -> None:
    payload = {
        "code_files": [
            {"filename": "modules/tickets/events.yaml", "content": "events: []\n"},
            {"filename": "modules/tickets/admin.yaml", "content": "panels: []\n"},
            {"filename": "modules/tickets/relationships.yaml", "content": "providers: []\n"},
            {"filename": "modules/tickets/module.yaml", "content": "id: tickets\n"},
        ]
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map == {
        "modules/tickets/contracts/admin.yaml": "panels: []\n",
        "modules/tickets/contracts/events.yaml": "events: []\n",
        "modules/tickets/contracts/relationships.yaml": "providers: []\n",
        "modules/tickets/module.yaml": "id: tickets\n",
    }


def test_extract_code_file_map_materializes_typed_module_contract_bundle() -> None:
    payload = {
        "module_contract": {
            "module_id": "tickets",
            "module_yaml": {
                "schema_version": "mozaiks.module.v1",
                "id": "tickets",
                "actions": [],
            },
            "events_yaml": {
                "schema_version": "mozaiks.events.v1",
                "events": [],
            },
            "settings_yaml": {
                "schema_version": "mozaiks.settings.v1",
                "settings": [],
            },
            "admin_yaml": {
                "schema_version": "mozaiks.admin.v2",
                "panels": [],
            },
            "reactions_yaml": {"schema_version": "mozaiks.reactions.v1", "reactions": []},
            "notifications_yaml": None,
            "runtime_extensions_yaml": None,
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert set(file_map) == {
        "modules/tickets/module.yaml",
        "modules/tickets/contracts/events.yaml",
        "modules/tickets/contracts/settings.yaml",
        "modules/tickets/contracts/admin.yaml",
        "modules/tickets/contracts/reactions.yaml",
    }
    assert yaml.safe_load(file_map["modules/tickets/module.yaml"])["id"] == "tickets"


def test_typed_reactions_materialize_incoming_and_workflow_triggered_targets() -> None:
    payload = {
        "module_contract": {
            "module_id": "orders",
            "module_yaml": {"schema_version": "mozaiks.module.v1", "id": "orders", "actions": []},
            "reactions_yaml": {
                "schema_version": "mozaiks.reactions.v1",
                "reactions": [
                    {
                        "id": "order_created_notify",
                        "event_type": "domain.orders.created",
                        "target": {"kind": "notification", "notification_id": "order-created"},
                        "idempotency_key": "order-created:{event.id}",
                    },
                    {
                        "id": "workflow_review",
                        "event_type": "domain.documents.analysis_requested",
                        "target": {"kind": "capability", "capability_id": "orders-review"},
                        "idempotency_key": "analysis:{event.id}",
                    },
                ],
            },
        }
    }

    files = extract_code_file_map_from_payload(payload)
    rendered = yaml.safe_load(files["modules/orders/contracts/reactions.yaml"])
    assert rendered["schema_version"] == "mozaiks.reactions.v1"
    assert [item["target"]["kind"] for item in rendered["reactions"]] == ["notification", "capability"]
    assert rendered["reactions"][1]["target"]["capability_id"] == "orders-review"


@pytest.mark.parametrize("filters", [None, [], {}, ["payload.approved"], {"approved": True}])
def test_generated_reaction_filters_preserve_only_unconditional_legacy_shapes(filters):
    reaction = {"id": "review", "event_type": "domain.orders.approved", "filters": filters,
                "target": {"kind": "capability", "capability_id": "order-review"}}
    payload = {"module_contract": {"module_id": "orders", "reactions_yaml": {
        "schema_version": "mozaiks.reactions.v1", "reactions": [reaction]}}}
    if filters:
        with pytest.raises(ValueError, match="filters the event router cannot enforce"):
            extract_code_file_map_from_payload(payload)
    else:
        path = "modules/orders/contracts/reactions.yaml"
        manifest = ModuleReactionsManifest.model_validate(yaml.safe_load(extract_code_file_map_from_payload(payload)[path]))
        assert manifest.reactions[0].event_type == "domain.orders.approved"
        assert manifest.reactions[0].filters in (None, {})
    assert reaction["filters"] == filters


@pytest.fixture(scope="module")
def appgenerator_models():
    config = Path(__file__).parents[1] / "factory_app/workflows/AppGenerator/structured_outputs.yaml"
    definitions = yaml.safe_load(config.read_text(encoding="utf-8"))["models"]
    return build_models_from_config(definitions, exact_model_ids=frozenset(definitions))


def _save_typed_output(model, **fields):
    assert "code_files" not in model.model_json_schema()["properties"]
    output = model.model_validate({**fields, "agent_message": None}).model_dump(mode="json")
    context = ContextVariablesBridge({})
    if "admin_registry" in output:
        save_admin_registry(**output, context_variables=context)
    else:
        save_generated_code(StructuredOutputOverlay(context, output))
    saved = context.snapshot()
    with pytest.raises(ValidationError, match="code_files"):
        model.model_validate({**output, "code_files": saved["code_files"]})
    return extract_appgenerator_code_file_map(saved)


def test_service_foundation_uses_typed_files_only(appgenerator_models):
    files = _save_typed_output(
        appgenerator_models["ConfigMiddlewareOutput"], mode="service_foundation", module_contract=None,
        service_foundation_bundle={"files": [{
            "path": "backend/config.py", "kind": "config", "purpose": "Configuration.",
            "contract_refs": [], "content": "SETTINGS = {}\n",
        }]},
    )
    assert files == {"backend/config.py": "SETTINGS = {}\n"}


def test_database_output_compiles_typed_migration_only(appgenerator_models):
    migration = {"migration_id": "notes", "operations": [
        {"type": "ensure_collection", "module_id": "notes", "entity_name": "Note"},
    ]}
    files = _save_typed_output(
        appgenerator_models["DatabaseOutput"], pending_schema_migration=None,
        database_files=[{
            "path": "data/migrations/notes.json", "kind": "data_migration_json",
            "purpose": "Add notes.", "entity_refs": ["Note"], "content": json.dumps(migration),
        }],
    )
    assert json.loads(files["data/migrations/notes.json"]) == {
        **migration, "version": "1", "schema_version": "mozaiks.data_migration.v1",
    }


def test_model_output_preserves_python_source(appgenerator_models):
    source = "class Note:\n    title: str\n"
    files = _save_typed_output(appgenerator_models["ModelOutput"], model_files=[{
        "path": "modules/notes/backend/schemas.py", "entity_name": "Note",
        "purpose": "Note schema.", "content": source,
    }])
    assert files == {"modules/notes/backend/schemas.py": source}


def test_frontend_output_preserves_jsx_and_barrel_source(appgenerator_models):
    jsx = "export default function Notes() { return <p>{'{{ title }}'}</p>; }\n"
    barrel = (
        "import Notes from './admin/Notes.jsx';\n"
        "export function register(registerComponent) { registerComponent('notes.panel', Notes, {}); }\n"
    )
    files = _save_typed_output(appgenerator_models["FrontendStubOutput"], registration_barrel=barrel, js_files=[{
        "path": "ui/admin/Notes.jsx", "surface": "admin_component", "registry_key": "notes.panel",
        "purpose": "Notes panel.", "contract_refs": ["admin_yaml.panels[notes.panel].component"], "content": jsx,
    }])
    assert files == {"ui/admin/Notes.jsx": jsx, "ui/index.js": barrel}


def test_refinement_output_renders_typed_harness(appgenerator_models):
    files = _save_typed_output(appgenerator_models["RefinementHarnessOutput"], refinement_harness={
        "harness_yaml": {"schema_version": "mozaiks.refinement_harness.v1",
                         "extends": "mozaiks.default_refinement_harness", "overrides": None},
        "tools_yaml": None, "policies_yaml": None, "prompt_files": [],
    })
    harness = yaml.safe_load(files["refinement_harness/config/harness.yaml"])
    assert harness["extends"] == "mozaiks.default_refinement_harness"


def test_admin_registry_output_renders_typed_pages(appgenerator_models):
    page = {"id": "notes", "label": "Notes", "path": "/admin/notes", "icon": "dashboard",
            "order": 1, "enabled": True, "scope": "app"}
    files = _save_typed_output(appgenerator_models["AdminRegistryOutput"], admin_registry={
        "schema_version": "mozaiks.admin.registry.v1", "pages": [page],
    })
    registry = yaml.safe_load(files["admin/admin_registry.yaml"])
    assert registry["pages"] == [{**page, "show_in_navigation": True}]

    operator = dict(page, scope="workspace", show_in_navigation=False, surfaces=["studio"])
    files = _save_typed_output(appgenerator_models["AdminRegistryOutput"], admin_registry={
        "schema_version": "mozaiks.admin.registry.v1", "pages": [operator],
    })
    assert yaml.safe_load(files["admin/admin_registry.yaml"])["pages"] == [operator]
    with pytest.raises(ValidationError, match="surfaces"):
        appgenerator_models["AdminRegistryPage"].model_validate(dict(operator, surfaces=["invalid"]))


def test_factory_provider_schema_rejects_a_reaction_filter_expression(appgenerator_models):
    reaction = appgenerator_models["ModuleReaction"]
    assert "filters" not in reaction.model_json_schema()["properties"]
    with pytest.raises(ValueError, match="filters"):
        reaction.model_validate({"id": "review", "event_type": "domain.orders.approved",
                                 "target": {"kind": "capability", "handler_method": None,
                                            "capability_id": "order-review", "notification_id": None},
                                 "idempotency_key": "review", "permissions": [], "filters": ["payload.approved"]})


def test_extract_code_file_map_materializes_module_contract_with_profile_yaml() -> None:
    payload = {
        "module_contract": {
            "module_id": "wallet",
            "module_yaml": {
                "schema_version": "mozaiks.module.v1",
                "id": "wallet",
                "actions": [{"id": "get_wallet_summary", "name": "Get Wallet Summary", "description": "Returns balance."}],
            },
            "profile_yaml": {
                "schema_version": "mozaiks.profile.v1",
                "panels": [
                    {
                        "id": "wallet-balance",
                        "title": "Wallet",
                        "kind": "metrics",
                        "action": "get_wallet_summary",
                        "fields": [
                            {"id": "balance", "label": "Balance", "type": "currency"},
                        ],
                    }
                ],
            },
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert "modules/wallet/contracts/profile.yaml" in file_map
    parsed = yaml.safe_load(file_map["modules/wallet/contracts/profile.yaml"])
    assert parsed["schema_version"] == "mozaiks.profile.v1"
    assert parsed["panels"][0]["id"] == "wallet-balance"
    assert parsed["panels"][0]["kind"] == "metrics"
    assert parsed["panels"][0]["fields"][0]["type"] == "currency"


def test_extract_code_file_map_omits_profile_yaml_when_null() -> None:
    payload = {
        "module_contract": {
            "module_id": "projects",
            "module_yaml": {"schema_version": "mozaiks.module.v1", "id": "projects", "actions": []},
            "profile_yaml": None,
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert "modules/projects/contracts/profile.yaml" not in file_map


def test_extract_code_file_map_materializes_module_contract_with_relationships_yaml() -> None:
    payload = {
        "module_contract": {
            "module_id": "projects",
            "module_yaml": {"schema_version": "mozaiks.module.v1", "id": "projects", "actions": []},
            "relationships_yaml": {
                "schema_version": "mozaiks.relationships.v1",
                "providers": [
                    {
                        "id": "owned-projects",
                        "label": "Owned Projects",
                        "action": "list_user_project_relationships",
                        "resource_types": ["project"],
                        "relationship_types": ["owner"],
                    }
                ],
            },
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert "modules/projects/contracts/relationships.yaml" in file_map
    parsed = yaml.safe_load(file_map["modules/projects/contracts/relationships.yaml"])
    assert parsed["schema_version"] == "mozaiks.relationships.v1"
    assert parsed["providers"][0]["id"] == "owned-projects"
    assert parsed["providers"][0]["resource_types"] == ["project"]


def test_extract_code_file_map_materializes_app_schema_output() -> None:
    payload = {
        "AppSchemaOutput": {
            "agent_message": "Generated pages.",
            "manifest": {
                "app_name": "Support Operations",
                "default_route": "/tickets",
                "auth_strategy": "role-based",
                "roles": ["support"],
            },
            "pages": [
                {
                    "name": "Tickets",
                    "route": "/tickets",
                    "sections": [],
                }
            ],
            "custom_route_bundle": None,
            "theme_config_patch": {"theme": {"appearance": "dark"}},
            "shell_config": None,
            "asset_manifest": None,
            "data_contract": None,
        }
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert set(file_map) == {
        "app.json",
        "provenance.yaml",
        "brand/theme_config.json",
        "ui/pages/tickets.yaml",
    }
    assert '"appName": "Support Operations"' in file_map["app.json"]
    provenance = yaml.safe_load(file_map["provenance.yaml"])
    assert provenance["schema_version"] == "mozaiks.provenance.v1"
    assert provenance["app_kind"] == "generated"
    assert provenance["created_with"]["workflow"] == "AppGenerator"
    assert "name: Tickets" in file_map["ui/pages/tickets.yaml"]


def test_extract_code_file_map_materializes_typed_model_output() -> None:
    payload = {
        "model_files": [
            {
                "path": "modules/projects/backend/schemas.py",
                "entity_name": "project",
                "purpose": "Project document shapes.",
                "content": "class ProjectRecord(TypedDict):\n    project_id: str\n",
            }
        ],
        "code_files": [
            {
                "filename": "modules/projects/backend/schemas.py",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map["modules/projects/backend/schemas.py"] == "class ProjectRecord(TypedDict):\n    project_id: str\n"


def test_extract_code_file_map_materializes_typed_service_foundation_output() -> None:
    payload = {
        "service_foundation_bundle": {
            "files": [
                {
                    "path": "backend/config.py",
                    "kind": "config",
                    "purpose": "Config loader.",
                    "contract_refs": ["build_tasks[service_foundation].owned_paths"],
                    "content": "SETTINGS = {}\n",
                }
            ]
        },
        "code_files": [
            {
                "filename": "backend/config.py",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map["backend/config.py"] == "SETTINGS = {}\n"


def test_extract_code_file_map_materializes_typed_frontend_stub_output() -> None:
    payload = {
        "js_files": [
            {
                "path": "ui/admin/CampaignMetricsPanel.jsx",
                "surface": "admin_component",
                "registry_key": "projects.metrics",
                "purpose": "Campaign metrics custom panel.",
                "contract_refs": ["admin_yaml.panels[projects.metrics].component"],
                "content": "export default function CampaignMetricsPanel() { return null; }\n",
            }
        ],
        "registration_barrel": "export function register() {}\n",
        "code_files": [],
    }

    file_map = extract_code_file_map_from_payload(payload)

    assert file_map["ui/admin/CampaignMetricsPanel.jsx"] == "export default function CampaignMetricsPanel() { return null; }\n"
    assert file_map["ui/index.js"] == "export function register() {}\n"


def test_extract_code_file_entries_sorts_typed_materialized_files() -> None:
    payload = {
        "js_files": [
            {
                "path": "ui/admin/ZetaPanel.jsx",
                "surface": "admin_component",
                "registry_key": "zeta.panel",
                "purpose": "Zeta panel.",
                "contract_refs": [],
                "content": "export default function ZetaPanel() { return null; }\n",
            }
        ],
        "registration_barrel": "export function register() {}\n",
        "python_files": [
            {
                "path": "modules/demo/backend/handler.py",
                "kind": "handler",
                "purpose": "Demo handler.",
                "contract_refs": [],
                "content": "class DemoModule:\n    pass\n",
            }
        ],
    }

    entries = extract_code_file_entries_from_payload(payload)
    filenames = [entry["filename"] for entry in entries]

    assert filenames == sorted(filenames)


def test_appgenerator_extract_code_file_map_materializes_typed_refinement_harness() -> None:
    payload = {
        "refinement_harness": {
            "harness_yaml": {
                "schema_version": "mozaiks.refinement_harness.v1",
                "extends": "mozaiks.default_refinement_harness",
                "overrides": {
                    "routing": {
                        "artifacts": [
                            {
                                "artifact_kind": "app_bundle",
                                "label": "custom app bundle",
                            }
                        ],
                    },
                    "checkpoints": [
                        {
                            "event": "coding_requested",
                            "append_tool_ids": ["app_local_context"],
                        }
                    ],
                },
            },
            "tools_yaml": {
                "schema_version": "mozaiks.refinement_harness.tools.v1",
                "tools": [
                    {
                        "id": "app_local_context",
                        "kind": "context_tool",
                        "description": "Load app-local refinement context.",
                        "entrypoint": "app.refinement_tools:app_local_context",
                        "available_to": ["coding_requested"],
                    }
                ],
            },
            "policies_yaml": {
                "schema_version": "mozaiks.refinement_harness.policies.v1",
                "scope": {
                    "max_selected_paths": 3,
                    "auto_apply_max_paths": 1,
                    "overflow_behavior": "clarify",
                },
            },
            "prompt_files": [
                {
                    "id": "coding_refinement_system",
                    "filename": "",
                    "content": "Use app-local coding guidance.",
                }
            ],
        },
        "code_files": [
            {
                "filename": "refinement_harness/config/harness.yaml",
                "content": "BROKEN",
            }
        ],
    }

    file_map = extract_appgenerator_code_file_map(payload)

    assert set(file_map) == {
        "config/refinement_policy.yaml",
        "refinement_harness/config/harness.yaml",
        "refinement_harness/config/tools.yaml",
        "refinement_harness/config/policies.yaml",
        "refinement_harness/prompts/coding_refinement_system.yaml",
    }
    harness_yaml = yaml.safe_load(file_map["refinement_harness/config/harness.yaml"])
    assert harness_yaml["extends"] == "mozaiks.default_refinement_harness"
    assert harness_yaml["overrides"]["routing"]["artifacts"][0]["label"] == "custom app bundle"
    assert harness_yaml["overrides"]["checkpoints"][0]["append_tool_ids"] == ["app_local_context"]
    assert harness_yaml["overrides"]["prompts"] == {
        "coding_refinement_system": "refinement_harness/prompts/coding_refinement_system.yaml"
    }
    assert yaml.safe_load(file_map["refinement_harness/config/tools.yaml"]) == {
        "schema_version": "mozaiks.refinement_harness.tools.v1",
        "tools": [
            {
                "id": "app_local_context",
                "kind": "context_tool",
                "description": "Load app-local refinement context.",
                "entrypoint": "app.refinement_tools:app_local_context",
                "available_to": ["coding_requested"],
            }
        ],
    }
    assert yaml.safe_load(file_map["refinement_harness/prompts/coding_refinement_system.yaml"]) == {
        "id": "coding_refinement_system",
        "content": "Use app-local coding guidance.",
    }


def test_appgenerator_refinement_harness_rejects_prompt_paths_outside_pack() -> None:
    payload = {
        "refinement_harness": {
            "harness_yaml": {
                "schema_version": "mozaiks.refinement_harness.v1",
                "extends": "mozaiks.default_refinement_harness",
                "overrides": None,
            },
            "prompt_files": [
                {
                    "id": "unsafe_prompt",
                    "filename": "prompts/unsafe_prompt.yaml",
                    "content": "No.",
                }
            ],
        }
    }

    with pytest.raises(ValueError, match="refinement harness prompt files"):
        extract_appgenerator_code_file_map(payload)


def test_appgenerator_refinement_harness_rejects_missing_extends() -> None:
    payload = {
        "refinement_harness": {
            "harness_yaml": {
                "schema_version": "mozaiks.refinement_harness.v1",
                "extends": "app.local_refinement_harness",
                "overrides": {},
            },
        }
    }

    with pytest.raises(ValueError, match="must extend"):
        extract_appgenerator_code_file_map(payload)


def test_appgenerator_refinement_harness_rejects_full_pack_manifest() -> None:
    payload = {
        "refinement_harness": {
            "harness_yaml": {
                "schema_version": "mozaiks.refinement_harness.v1",
                "routing": {
                    "default_artifact_kind": "app_bundle",
                    "artifacts": [
                        {
                            "artifact_kind": "app_bundle",
                            "label": "app bundle",
                            "routes": {
                                "patch": {
                                    "workflow_sequence": "app_revision",
                                    # Extra field that must be rejected
                                    "affected_workflows": ["AppGenerator"],
                                },
                                "design": {"workflow_sequence": "app_surface_revision"},
                                "feature": {"workflow_sequence": "app_revision"},
                                "core": {"workflow_sequence": "full_rebuild"},
                            },
                        }
                    ],
                },
                "checkpoints": [],
            },
        }
    }

    with pytest.raises(ValueError, match="extends overlay"):
        extract_appgenerator_code_file_map(payload)


def test_assembly_phase_merges_typed_service_and_frontend_outputs() -> None:
    merged = _merge_code_files(
        [
            {
                "python_files": [
                    {
                        "path": "modules/task_manager/backend/handler.py",
                        "kind": "handler",
                        "purpose": "Implements module actions.",
                        "contract_refs": ["module_yaml.actions[*].handler_method"],
                        "content": "class TaskManagerModule:\n    pass\n",
                    }
                ],
                "code_files": [],
            },
            {
                "js_files": [
                    {
                        "path": "ui/admin/CampaignMetricsPanel.jsx",
                        "surface": "admin_component",
                        "registry_key": "projects.metrics",
                        "purpose": "Campaign metrics custom panel.",
                        "contract_refs": ["admin_yaml.panels[projects.metrics].component"],
                        "content": "export default function CampaignMetricsPanel() { return null; }\n",
                    }
                ],
                "registration_barrel": "export function register() {}\n",
                "code_files": [],
            },
        ]
    )

    file_map = {entry["filename"]: entry["content"] for entry in merged}

    assert "modules/task_manager/backend/handler.py" in file_map
    assert "ui/admin/CampaignMetricsPanel.jsx" in file_map
    assert file_map["ui/index.js"] == "export function register() {}\n"


def test_assembly_phase_merges_typed_database_model_and_service_foundation_outputs() -> None:
    approved_contract = {"version": "1", "surfaces": []}
    merged = _merge_code_files(
        [
            {
                "database_files": [
                    {
                        "path": "data/contract.json",
                        "kind": "data_contract_json",
                        "purpose": "Data contract artifact.",
                        "entity_refs": ["project"],
                        "content": "{\"surfaces\":[]}\n",
                    }
                ],
                "code_files": [],
            },
            {
                "model_files": [
                    {
                        "path": "modules/projects/backend/schemas.py",
                        "entity_name": "project",
                        "purpose": "Project document shapes.",
                        "content": "class ProjectRecord(TypedDict):\n    project_id: str\n",
                    }
                ],
                "code_files": [],
            },
            {
                "service_foundation_bundle": {
                    "files": [
                        {
                            "path": "backend/config.py",
                            "kind": "config",
                            "purpose": "Config loader.",
                            "contract_refs": ["build_tasks[service_foundation].owned_paths"],
                            "content": "SETTINGS = {}\n",
                        }
                    ]
                },
                "code_files": [],
            },
        ],
        data_contract=approved_contract,
    )

    file_map = {entry["filename"]: entry["content"] for entry in merged}

    assert json.loads(file_map["data/contract.json"]) == approved_contract
    assert file_map["modules/projects/backend/schemas.py"] == "class ProjectRecord(TypedDict):\n    project_id: str\n"
    assert file_map["backend/config.py"] == "SETTINGS = {}\n"

