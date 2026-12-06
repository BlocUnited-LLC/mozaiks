from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from tests.factory_context import factory_context
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_factory_pack_selection import _enable_managed


def _load_save_app_schema_module():
    workspace = Path(__file__).resolve().parents[1]
    file_path = (
        workspace
        / "factory_app"
        / "workflows"
        / "AppGenerator"
        / "tools"
        / "save_app_schema.py"
    )
    module_name = "tests.appgenerator_save_app_schema_direct"
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


save_app_schema_module = _load_save_app_schema_module()


class _Context:
    def __init__(self, initial=None) -> None:
        self.data = factory_context(initial)

    def set(self, key, value) -> None:
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)


def _module_context():
    return _Context({"generated_files": {
        f"modules/{module_id}/module.yaml": yaml.safe_dump({
            "module": {"id": module_id}, "actions": [{"id": action, "output_schema": {
                "type": "array", "items": {"type": "object", "properties": {
                    "name": {"type": "string"}, "email": {"type": "string"},
                }},
            }} for action in actions],
        })
        for module_id, actions in {"users": ["list_users", "create_user"], "tickets": ["save_settings"]}.items()
    }})


def test_factory_save_discards_reviewed_pack_page_by_its_route_stem(tmp_path, monkeypatch):
    """The reviewed pack supplies billing.yaml and the manifest may land on /billing."""
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    _enable_managed(tmp_path, monkeypatch)
    placeholder_module = yaml.safe_dump({"module": {"id": "billing_portal"}, "actions": [
        {"id": "get_subscription_status", "api_surface": "public_readonly", "permissions": [],
         "output_schema": {"type": "object", "properties": {"subscription_status": {"type": "string"}}}},
    ]})
    billing = {
        **_base_page(), "name": "Billing", "route": "/billing", "title": "Billing",
        "sections": [{"id": "billing-info", "primitive": "ResourceTable", "title": "Billing", "config": {
            "columns": [{"key": "billing_id", "label": "ID"}],
            "data_source": {"module_id": "billing_portal", "action_id": "get_subscription_status"},
            "data_key": "billing_info", "selection": "single",
        }}],
    }
    initial = {
        "generated_files": {"modules/billing_portal/module.yaml": placeholder_module},
        "experience_spec": {"pages": [
            {"name": "Dashboard", "route": "/dashboard", "ui_surface": "declarative_page"},
            {"name": "Billing", "route": "/billing", "ui_surface": "declarative_page"},
        ]},
    }
    manifest = {**_base_manifest(), "default_route": "/billing", "pages": ["Dashboard", "Billing"]}
    pages = [_base_page(), billing]
    context = ContextVariablesBridge(reviewed_pack_fixture(initial, ["mozaikspay"]))
    result = save_app_schema_module.save_app_schema(
        manifest=manifest, pages=pages, context_variables=context,
    )
    assert "rejected" not in result, result
    assert context.get("app_schema_ready") is True
    assert [page["name"] for page in context.get("app_pages")] == ["Dashboard"]
    saved_manifest = context.get("app_manifest")
    assert list(saved_manifest["pages"]) == ["Dashboard", "Billing"]
    assert saved_manifest["default_route"] == "/billing"
    assert not list(tmp_path.rglob("billing.yaml"))

    # Registration alone leaves the same placeholder subject to binding validation.
    empty_selection = ContextVariablesBridge(reviewed_pack_fixture(initial, []))
    with pytest.raises(ValueError, match="'billing_info' must select a declared array"):
        save_app_schema_module.save_app_schema(
            manifest=manifest, pages=pages, context_variables=empty_selection,
        )
    assert empty_selection.get("app_schema_ready") is not True
    assert not list(tmp_path.rglob("billing.yaml"))


def _base_manifest():
    return {
        "app_name": "Ops Portal",
        "version": "1.0.0",
        "default_route": "/dashboard",
        "pages": ["Dashboard"],
        "custom_routes": [],
    }


def _base_page():
    return {
        "schema_version": "mozaiks.app_page.v1",
        "name": "Dashboard",
        "route": "/dashboard",
        "title": "Dashboard",
        "page_type": "record_list",
        "layout": "grid",
        "sections": [{"id": "hero", "primitive": "Panel", "config": {"title": "Overview"}}],
    }


@pytest.mark.parametrize("source", ["typed_output", "merged_baseline"])
def test_page_name_cannot_overwrite_admitted_auth(tmp_path, monkeypatch, source):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    approved_auth = "approved auth bytes remain unchanged\n"
    escaped = {**_base_page(), "name": "../../config/auth", "route": "/escaped"}
    generated_files = {"config/auth.yaml": approved_auth}
    if source == "merged_baseline":
        generated_files["ui/pages/escaped.yaml"] = yaml.safe_dump(escaped)
        pages = [_base_page()]
        manifest = {**_base_manifest(), "pages": ["Dashboard", escaped["name"]]}
    else:
        pages = [escaped]
        manifest = {**_base_manifest(), "pages": [escaped["name"]]}
    context = _Context({"generated_files": generated_files})
    output_dir = save_app_schema_module._resolve_output_dir(context_variables=context, manifest_dict=manifest)
    auth_file = output_dir / "config" / "auth.yaml"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text(approved_auth, encoding="utf-8")

    with pytest.raises(ValueError, match="page filename"):
        save_app_schema_module.save_app_schema(manifest=manifest, pages=pages, context_variables=context)

    assert auth_file.read_text(encoding="utf-8") == approved_auth
    assert context.get("generated_files") == generated_files
    assert context.get("app_schema_ready") is not True


@pytest.mark.parametrize("relative", ["ui/pages/../../config/auth.yaml", "./ui/pages/home.yaml", "C:/auth.yaml"])
def test_schema_artifact_target_rejects_noncanonical_or_escaping_paths(tmp_path, relative):
    with pytest.raises(ValueError, match="App schema artifact path"):
        save_app_schema_module._app_artifact_target(tmp_path, relative)


def test_partial_schema_repair_preserves_pages_and_updates_validation_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    dashboard = _base_page()
    customers = {**_base_page(), "name": "Customers", "route": "/customers", "title": "Customers"}
    backend = "class Handler: ..."
    context = _Context({
        "generated_files": {
            "ui/pages/Dashboard.yaml": yaml.safe_dump(dashboard),
            "ui/pages/Customers.yaml": yaml.safe_dump(customers),
            "modules/customers/backend/handler.py": backend,
        },
        "code_files": [{"filename": "ui/pages/Customers.yaml", "content": yaml.safe_dump(customers)}],
    })
    customers["title"] = "My Customers"

    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[customers], context_variables=context,
    )

    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    files = admitted_app_file_map(context)
    assert files["modules/customers/backend/handler.py"] == backend
    assert yaml.safe_load(files["ui/pages/Dashboard.yaml"]) == dashboard
    assert yaml.safe_load(files["ui/pages/Customers.yaml"])["title"] == "My Customers"
    assert {page["route"] for page in context.get("app_pages")} == {"/dashboard", "/customers"}
    assert json.loads(files["app.json"])["startup"]["landing_spot"] == "/dashboard"


def _page_repair_context(tmp_path, monkeypatch):
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(tmp_path))
    context = _Context()
    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[_base_page()], context_variables=context,
    )
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    # Assembly publishes the saved schema as the bundle a later repair starts from.
    context.set("generated_files", admitted_app_file_map(context))
    tasks = [
        {"task_id": "page", "task_type": "page_bundle", "initial_agent": "AppSchemaAgent",
         "owned_paths": ["ui/pages/Dashboard.yaml"], "depends_on": []},
        {"task_id": "config", "task_type": "app_config", "initial_agent": "ConfigMiddlewareAgent",
         "owned_paths": ["config/shell.json"], "depends_on": []},
    ]
    context.set("app_build_plan", {"build_tasks": tasks})
    context.set("app_task_batch_items", tasks)
    context.set("bundle_repair_target", "AppSchemaAgent")
    context.set("bundle_repair_result", {"active": {
        "task_id": "page", "target_agent": "AppSchemaAgent", "request_id": "page-repair-1",
        "allowed_paths": ["ui/pages/Dashboard.yaml"], "status": "selected",
    }})
    return context


def test_schema_repair_checks_materialized_ownership_before_any_bundle_mutation(tmp_path, monkeypatch):
    from copy import deepcopy

    context = _page_repair_context(tmp_path, monkeypatch)
    before = deepcopy(context.data)
    output_dir = Path(context.get("generated_app_dir"))
    disk_before = {path.relative_to(output_dir).as_posix(): path.read_bytes()
                   for path in output_dir.rglob("*") if path.is_file()}
    changed = {**_base_page(), "title": "Repaired dashboard"}

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[changed], shell_config={"navigation": {}},
        context_variables=context,
    )

    assert "repair rejected" in result
    assert "config/shell.json" in result
    assert context.get("generated_files") == before["generated_files"]
    assert context.get("code_files") == before["code_files"]
    assert context.get("app_pages") == before["app_pages"]
    assert context.get("bundle_repair_result")["active"]["status"] == "rejected"
    assert {path.relative_to(output_dir).as_posix(): path.read_bytes()
            for path in output_dir.rglob("*") if path.is_file()} == disk_before


def test_schema_repair_preserves_deterministic_scaffolds_and_unrelated_bytes(tmp_path, monkeypatch):
    context = _page_repair_context(tmp_path, monkeypatch)
    before = dict(context.get("generated_files"))

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[{**_base_page(), "title": "Repaired dashboard"}],
        context_variables=context,
    )

    assert "repair rejected" not in result
    assert context.get("bundle_repair_result")["active"]["status"] == "responded"
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    # The repair reaches the admitted overlay; generated_files stays the last assembled bundle.
    assert context.get("generated_files") == before
    admitted = admitted_app_file_map(context)
    assert yaml.safe_load(admitted["ui/pages/Dashboard.yaml"])["title"] == "Repaired dashboard"
    for path, content in before.items():
        if path != "ui/pages/Dashboard.yaml":
            assert admitted[path] == content


def test_page_repair_under_its_display_label_replaces_the_assembled_page(tmp_path, monkeypatch):
    # Live run 28a (2026-12-05): the batch lane names a page after its file
    # (``notes``) while the repair used the plan's label (``Notes``). Merging by
    # name kept both, their shared route rejected the repair, and a correct fix
    # was discarded twice before the build failed.
    context = _page_repair_context(tmp_path, monkeypatch)
    files = dict(context.get("generated_files"))
    assembled = yaml.safe_load(files.pop("ui/pages/Dashboard.yaml"))
    assembled["name"] = "dashboard"
    files["ui/pages/dashboard.yaml"] = yaml.safe_dump(assembled)
    context.set("generated_files", files)
    context.set("code_files", [])  # No earlier repair overlay: the assembled bundle is the baseline.
    tasks = [{**task, "owned_paths": ["ui/pages/dashboard.yaml"]} if task["task_id"] == "page" else task
             for task in context.get("app_task_batch_items")]
    context.set("app_build_plan", {"build_tasks": tasks})
    context.set("app_task_batch_items", tasks)
    context.set("bundle_repair_result", {"active": {
        **context.get("bundle_repair_result")["active"], "allowed_paths": ["ui/pages/dashboard.yaml"],
    }})

    repaired = {**_base_page(), "name": "Dashboard", "title": "Repaired dashboard"}
    result = save_app_schema_module.save_app_schema(
        manifest={**_base_manifest(), "pages": ["Dashboard"]}, pages=[repaired], context_variables=context,
    )

    assert "repair rejected" not in result
    assert context.get("bundle_repair_result")["active"]["status"] == "responded"
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    admitted = admitted_app_file_map(context)
    page = yaml.safe_load(admitted["ui/pages/dashboard.yaml"])
    assert page["name"] == "dashboard" and page["title"] == "Repaired dashboard"
    assert "ui/pages/Dashboard.yaml" not in admitted
    assert [p["name"] for p in context.get("app_pages")] == ["dashboard"]


def _constructed_create_modal() -> dict:
    from mozaiksai.core.workflow.generator_support.page_binding_construction import _action_modal

    return _action_modal(
        module_id="requests", action_id="create_request", identifier="request_id", entity="Request", edit=False,
        action={"input_schema": {"properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
    )


def _repair_beside_assembled_technician_page(tmp_path, monkeypatch, *, payload=None):
    context = _page_repair_context(tmp_path, monkeypatch)
    modal = _constructed_create_modal()
    if payload is not None:
        modal["config"]["children"][0]["config"]["submit_action"]["payload"] = payload
    technician = {**_base_page(), "name": "technician", "route": "/technician", "title": "Technician"}
    technician["sections"] = [*technician["sections"], modal]
    context.set("generated_files", {**context.get("generated_files"), "ui/pages/technician.yaml": yaml.safe_dump(technician)})
    result = save_app_schema_module.save_app_schema(
        manifest={**_base_manifest(), "pages": ["Dashboard", "technician"]},
        pages=[{**_base_page(), "title": "Repaired dashboard"}], context_variables=context,
    )
    return context, technician, result


def test_page_repair_keeps_an_assembled_page_whose_constructed_form_posts_key_value_entries(tmp_path, monkeypatch):
    # Live run 52 (mozaiks#1198): page construction gives a modal form a
    # key/value list payload, which the runtime page contract accepts and
    # serves as an object. A repair of one page re-validated every assembled
    # page and refused another's constructed form ("submit_action.payload must
    # be an object or null"): a section no agent wrote and the repair could
    # not edit, so the build failed.
    assert _constructed_create_modal()["config"]["children"][0]["config"]["submit_action"]["payload"] == [
        {"key": "summary", "value": "{form.summary}"},
    ]

    context, technician, result = _repair_beside_assembled_technician_page(tmp_path, monkeypatch)

    assert "repair rejected" not in result, result
    assert context.get("bundle_repair_result")["active"]["status"] == "responded"
    from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map

    admitted = admitted_app_file_map(context)
    assert yaml.safe_load(admitted["ui/pages/Dashboard.yaml"])["title"] == "Repaired dashboard"
    assert yaml.safe_load(admitted["ui/pages/technician.yaml"]) == technician


def test_a_page_action_payload_the_runtime_contract_refuses_is_still_refused(tmp_path, monkeypatch):
    context, _, result = _repair_beside_assembled_technician_page(tmp_path, monkeypatch, payload="everything")

    assert "repair rejected" in result
    assert "submit_action.payload" in result
    assert context.get("bundle_repair_result")["active"]["status"] == "rejected"


def test_invalid_page_repair_is_rejected_before_context_or_disk_changes(tmp_path, monkeypatch):
    from copy import deepcopy

    context = _page_repair_context(tmp_path, monkeypatch)
    before = deepcopy(context.data)
    output_dir = Path(context.get("generated_app_dir"))
    disk_before = {path.relative_to(output_dir).as_posix(): path.read_bytes()
                   for path in output_dir.rglob("*") if path.is_file()}
    invalid_page = {**_base_page(), "sections": []}

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[invalid_page], context_variables=context,
    )

    assert "repair rejected" in result
    assert "at least one section" in result
    assert context.get("bundle_repair_result")["active"]["status"] == "rejected"
    assert context.get("app_pages") == before["app_pages"]
    assert context.get("code_files") == before["code_files"]
    assert context.get("generated_files") == before["generated_files"]
    assert {path.relative_to(output_dir).as_posix(): path.read_bytes()
            for path in output_dir.rglob("*") if path.is_file()} == disk_before
    context.set("bundle_repair_result", {})
    context.set("bundle_repair_target", None)
    with pytest.raises(ValueError, match="at least one section"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(), pages=[invalid_page], context_variables=context,
        )


def test_schema_repair_filesystem_failure_remains_uncertain(tmp_path, monkeypatch):
    from copy import deepcopy

    context = _page_repair_context(tmp_path, monkeypatch)
    before = deepcopy(context.data)

    def unavailable(*args, **kwargs):
        raise OSError("storage unavailable")

    monkeypatch.setattr(save_app_schema_module, "_persist_to_filesystem", unavailable)
    with pytest.raises(RuntimeError, match="Could not write schema files to disk"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(), pages=[_base_page()], context_variables=context,
        )
    assert context.get("bundle_repair_result")["active"]["status"] == "selected"
    assert context.data == before


def _canonical_page():
    return {
        "schema_version": "mozaiks.app_page.v1",
        "name": "Dashboard",
        "route": "/dashboard",
        "title": "Dashboard",
        "page_type": "record_list",
        "layout": "grid",
        "sections": [
            {
                "id": "overview",
                "primitive": "Grid",
                "config": {
                    "columns": 2,
                    "gap": "md",
                    "children": [
                        {
                            "primitive": "Metric",
                            "config": {
                                "label": "Total Users",
                                "value": 12,
                                "detail": "Active user count",
                            },
                        },
                        {
                            "primitive": "Panel",
                            "config": {
                                "title": "Create User",
                                "subtitle": "Open the create user modal from the page actions.",
                            },
                        },
                    ],
                },
            },
            {
                "id": "user-table",
                "primitive": "DataTable",
                "config": {
                    "columns": [
                        {"key": "name", "label": "Name", "sortable": True},
                        "email",
                    ],
                    "data_source": {"module_id": "users", "action_id": "list_users"},
                    "selection": "single",
                    "actions": [
                        {
                            "id": "open-user",
                            "label": "Open User",
                            "action_type": "navigate",
                            "href": "/users/{id}",
                            "requires_selection": True,
                        }
                    ],
                },
            },
            {
                "id": "create-user-modal",
                "primitive": "Modal",
                "config": {
                    "title": "Add User",
                    "size": "medium",
                    "children": [
                        {
                            "primitive": "Form",
                            "config": {
                                "fields": [
                                    {"name": "email", "label": "Email", "type": "email", "required": True},
                                    {
                                        "name": "role",
                                        "label": "Role",
                                        "type": "select",
                                        "options": [
                                            {"label": "Admin", "value": "admin"},
                                            {"label": "Member", "value": "member"},
                                        ],
                                    },
                                ],
                                "submit_label": "Create User",
                                "submit_action": {
                                    "label": "Submit Create User",
                                    "action_type": "submit",
                                    "data_source": {"module_id": "users", "action_id": "create_user"},
                                },
                            },
                        }
                    ],
                },
            },
        ],
    }


def _custom_route_bundle():
    return {
        "route_manifest": [
            {
                "id": "deal-room",
                "label": "Deal Room",
                "path": "/deal-room",
                "component": "InvestorDealRoomPage",
                "requiresAuth": True,
                "order": 2,
                "meta": {"title": "Investor Deal Room"},
                "purpose": "Complex investor collaboration surface with live state and nested interactions.",
            }
        ],
        "page_files": [
            {
                "route_id": "deal-room",
                "path": "ui/pages/custom/InvestorDealRoom.jsx",
                "component_name": "InvestorDealRoom",
                "registry_key": "InvestorDealRoomPage",
                "purpose": "Bounded custom marketplace deal room page.",
                "contract_refs": ["custom_route_bundle.route_manifest[deal-room]"],
                "content": (
                    "import { PageFrame, useChatUI } from '@mozaiks/chat-ui';\n\n"
                    "export default function InvestorDealRoom() {\n"
                    "  const { user } = useChatUI();\n"
                    "  return (\n"
                    "    <PageFrame name=\"investor-deal-room\" layout=\"full-width\">\n"
                    "      <section className=\"flex flex-col gap-4\">\n"
                    "        <h1 className=\"text-2xl font-semibold text-foreground\">Deal Room</h1>\n"
                    "        <p className=\"text-sm text-muted-foreground\">{user?.displayName || 'Investor'}</p>\n"
                    "      </section>\n"
                    "    </PageFrame>\n"
                    "  );\n"
                    "}\n"
                ),
            }
        ],
    }


def _data_contract():
    return {
        "version": "1",
        "app_id": "app_123",
        "artifact_version_id": None,
        "surfaces": [
            {
                "surface_id": "users",
                "surface_kind": "module",
                "collections": [
                    {
                        "name": "users",
                        "scope": "app",
                        "entity": "User", "tenancy": "per_user", "owner_field": "user_id",
                        "ownership": {"surface_id": "users", "surface_kind": "module"},
                        "fields": [
                            {"name": "app_id", "type": "string", "required": True},
                            {"name": "user_id", "type": "string", "required": True},
                        ],
                        "indexes": [
                            {"keys": [["app_id", 1], ["user_id", 1]], "unique": True}
                        ],
                        "search_by": "user_id",
                        "lifecycle": {
                            "write_mode": "module_action",
                            "migration_policy": "additive_only",
                        },
                    }
                ],
            }
        ],
        "shared_collections": [],
        "policies": {
            "default_scope_field": "app_id",
            "allow_destructive_migrations": False,
        },
    }


def test_save_app_schema_rejects_unknown_top_level_primitive(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [{"id": "hero", "primitive": "Wizard", "config": {}}]

    with pytest.raises(ValueError, match="Wizard"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_unknown_nested_grid_child(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {
            "id": "grid",
            "primitive": "Grid",
            "config": {
                "columns": 2,
                "children": [
                    {"primitive": "Metric", "config": {"label": "Users", "value": 12}},
                    {"primitive": "Wizard", "config": {}},
                ]
            },
        }
    ]

    with pytest.raises(ValueError, match="Wizard"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_accepts_empty_primitive(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    page = _base_page()
    page["sections"] = [{"id": "empty-state", "primitive": "Empty", "config": {}}]

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[page],
        theme_config_patch=None,
        context_variables=context,
    )

    assert "App: Ops Portal" in result
    assert context.data["app_schema_ready"] is True


def test_save_app_schema_accepts_workflow_action(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context({"generated_files": {
        "workflows/CustomerSupport/orchestrator.yaml": "workflow_name: CustomerSupport\n",
    }})
    page = _base_page()
    page["sections"] = [
        {
            "id": "launch-workflow",
            "primitive": "Button",
            "config": {
                "label": "Open Customer Support",
                "action": {
                    "label": "Open Customer Support",
                    "action_type": "workflow",
                    "workflow_id": "CustomerSupport",
                    "context_variables": {
                        "customer_id": "{id}",
                        "source_page": "dashboard",
                    },
                },
            },
        }
    ]

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[page],
        theme_config_patch=None,
        context_variables=context,
    )

    assert "App: Ops Portal" in result


def test_save_app_schema_accepts_canonical_declarative_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _module_context()

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[_canonical_page()],
        theme_config_patch=None,
        context_variables=context,
    )

    dashboard_yaml = (tmp_path / "ui" / "pages" / "Dashboard.yaml").read_text(encoding="utf-8")
    app_json = json.loads((tmp_path / "app.json").read_text(encoding="utf-8"))

    assert "App: Ops Portal" in result
    assert app_json["appName"] == "Ops Portal"
    assert app_json["startup"]["landing_spot"] == "/dashboard"
    assert not (tmp_path / "app.yaml").exists()
    assert "create-user-modal" in dashboard_yaml
    assert context.data["app_pages"][0]["sections"][0]["primitive"] == "Grid"


def test_save_app_schema_writes_app_identity_metadata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    manifest = {
        **_base_manifest(),
        "description": "Ops Portal coordinates customer follow-up, account review, and team handoffs.",
        "tagline": "Customer operations in one place",
        "value_proposition": "A focused workspace for teams to act on customer account signals faster.",
    }

    save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[_canonical_page()],
        theme_config_patch=None,
        context_variables=_module_context(),
    )

    app_json = json.loads((tmp_path / "app.json").read_text(encoding="utf-8"))
    assert app_json["description"] == manifest["description"]
    assert app_json["tagline"] == manifest["tagline"]
    assert app_json["value_proposition"] == manifest["value_proposition"]


def test_save_app_schema_persists_typed_journeys_and_preserves_catalog_on_omission(monkeypatch, tmp_path):
    from mozaiksai.core.workflow.outputs.structured import load_workflow_structured_outputs

    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    _, registry = load_workflow_structured_outputs("AppGenerator")
    typed = registry["AppSchemaAgent"].model_validate({
        "agent_message": "Wrote journey catalog.", "manifest": None, "pages": [],
        "journeys": [{
            "journey_id": "open-dashboard", "task": "Find open tickets", "start_route": "/dashboard",
            "starting_state": "Signed in", "success_criterion": "Can read the open tickets",
            "audiences": [{"id": "reviewer", "label": "Reviewer", "description": "Checks ticket status."}],
        }],
    })
    inputs = {"manifest": _base_manifest(), "pages": [_base_page()], "context_variables": _module_context()}
    save_app_schema_module.save_app_schema(**inputs, journeys=typed.model_dump()["journeys"])
    path = tmp_path / "config/journeys.json"
    before = path.read_bytes()
    catalog = json.loads(before)
    assert catalog["app_id"] == "generated-app"
    assert catalog["schema_version"] == "mozaiks.app_journeys.v1"
    assert catalog["journeys"][0]["audiences"][0]["label"] == "Reviewer"
    save_app_schema_module.save_app_schema(**inputs)
    assert path.read_bytes() == before

    # A multibyte update must fit the same UTF-8 budget as the stored catalog.
    with monkeypatch.context() as patch:
        patch.setattr("mozaiksai.core.app_context.journeys._MAX_CATALOG_BYTES", len(before))
        bigger = {**catalog["journeys"][0], "task": "🗓" * len(catalog["journeys"][0]["task"])}
        with pytest.raises(ValueError, match="4 MiB"):
            save_app_schema_module.save_app_schema(**inputs, journeys=[bigger])
        assert path.read_bytes() == before

    # A scoped revision updates one journey, preserves the rest and retains
    # the role panel when the provider emits its default empty audience array.
    original = {**catalog, "journeys": [*catalog["journeys"], {
        **catalog["journeys"][0], "journey_id": "reply", "task": "Reply to a ticket",
    }]}
    ctx = inputs["context_variables"]
    ctx.data.update(build_mode="revision", revision_source_artifact_version_id="before",
                    revision_journey_catalog_source={"source_id": "before", "document": json.dumps(original)})
    change = {**typed.model_dump()["journeys"][0], "task": "Locate unresolved tickets", "audiences": []}
    save_app_schema_module.save_app_schema(**inputs, journeys=[change])
    updated = json.loads(path.read_bytes())["journeys"]
    assert [row["journey_id"] for row in updated] == ["open-dashboard", "reply"]
    assert updated[0]["audiences"] == original["journeys"][0]["audiences"]
    assert updated[0]["task"] == change["task"] and updated[1] == original["journeys"][1]
    saved = path.read_bytes()
    ctx.data["revision_journey_catalog_source"]["source_id"] = "other-version"
    with pytest.raises(ValueError, match="verified revision source"):
        save_app_schema_module.save_app_schema(**inputs, journeys=[change])
    assert path.read_bytes() == saved

    # An explicit full rebuild can replace the complete catalog and remove a panel.
    ctx.data["workflow_sequence"] = "full_rebuild"
    save_app_schema_module.save_app_schema(**inputs, journeys=[change])
    rebuilt = json.loads(path.read_bytes())["journeys"]
    assert [row["journey_id"] for row in rebuilt] == ["open-dashboard"]
    assert rebuilt[0]["audiences"] == []


def test_save_app_schema_writes_default_ai_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[_base_page()],
        context_variables=_Context(),
    )

    actual = json.loads((tmp_path / "config" / "ai.json").read_text(encoding="utf-8"))
    assert _base_manifest()["app_name"] in actual["ask"]["ask_mode_prompt"]
    assert actual["chat"]["chat_startup_mode"] == "ask"
    assert actual["workflows"]["entry_point"] is None
    assert "Studio" not in actual["ask"]["ask_mode_prompt"]
    assert "support" not in actual
    assert "config/ai.json" in result


def test_save_app_schema_writes_custom_route_bundle(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    manifest = {
        "app_name": "Investor Room",
        "version": "1.0.0",
        "default_route": "/deal-room",
        "pages": [],
        "custom_routes": ["deal-room"],
    }

    result = save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[],
        custom_route_bundle=_custom_route_bundle(),
        context_variables=context,
    )

    route_manifest = json.loads((tmp_path / "ui" / "route_manifest.json").read_text(encoding="utf-8"))
    custom_page = (tmp_path / "ui" / "pages" / "custom" / "InvestorDealRoom.jsx").read_text(encoding="utf-8")
    ui_index = (tmp_path / "ui" / "index.js").read_text(encoding="utf-8")
    app_json = json.loads((tmp_path / "app.json").read_text(encoding="utf-8"))

    assert "ui/route_manifest.json" in result
    assert route_manifest["pages"][0]["id"] == "deal-room"
    assert "PageFrame" in custom_page
    assert "useChatUI" in custom_page
    assert "registerComponent('InvestorDealRoomPage'" in ui_index
    assert app_json["startup"]["landing_spot"] == "/deal-room"
    assert context.data["app_custom_route_bundle"]["route_manifest"][0]["component"] == "InvestorDealRoomPage"
    assert context.data["app_schema_ready"] is True


def test_save_custom_canonical_page_passes_the_real_ui_quality_gate(monkeypatch, tmp_path: Path) -> None:
    from factory_app.workflows.AppGenerator.tools.ui_quality import review_ui_quality

    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    bundle = _custom_route_bundle()
    bundle["page_files"][0]["path"] = "ui/pages/custom/deal_room.jsx"
    save_app_schema_module.save_app_schema(
        manifest={"app_name": "Deal Room", "version": "1.0.0", "default_route": "/deal-room",
                  "pages": [], "custom_routes": ["deal-room"]},
        pages=[], custom_route_bundle=bundle, context_variables=context,
    )
    registry = (tmp_path / "ui/index.js").read_text(encoding="utf-8")
    assert "import InvestorDealRoom from './pages/custom/deal_room'" in registry
    assert "registerComponent('InvestorDealRoomPage', InvestorDealRoom" in registry
    assert context.get("app_ui_quality_warnings") == []
    result = review_ui_quality(context_variables=context)
    assert result["status"] == "passed"
    assert context.get("app_ui_quality_status") == "passed"
    assert context.get("app_ui_quality_revision_count") == 0


def test_save_app_schema_preserves_custom_route_requiresrole_metadata(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    manifest = {
        "app_name": "Investor Room",
        "version": "1.0.0",
        "default_route": "/deal-room",
        "pages": [],
        "custom_routes": ["deal-room"],
    }
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["meta"]["requiresRole"] = "admin"

    save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[],
        custom_route_bundle=custom_bundle,
        context_variables=context,
    )

    route_manifest = json.loads((tmp_path / "ui" / "route_manifest.json").read_text(encoding="utf-8"))

    assert route_manifest["pages"][0]["meta"]["requiresRole"] == "admin"
    assert context.data["app_custom_route_bundle"]["route_manifest"][0]["meta"]["requiresRole"] == "admin"


def test_save_app_schema_preserves_custom_route_routeauth_metadata(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    manifest = {
        "app_name": "Investor Room",
        "version": "1.0.0",
        "default_route": "/deals/:dealId/room",
        "pages": [],
        "custom_routes": ["deal-room"],
    }
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["path"] = "/deals/:dealId/room"
    custom_bundle["route_manifest"][0]["meta"]["routeAuth"] = {
        "module": "deal_access",
        "action": "authorize_deal_route",
        "params": {"deal_id": "$route.dealId"},
    }

    save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[],
        custom_route_bundle=custom_bundle,
        context_variables=context,
    )

    route_manifest = json.loads((tmp_path / "ui" / "route_manifest.json").read_text(encoding="utf-8"))

    route_auth = route_manifest["pages"][0]["meta"]["routeAuth"]
    assert route_auth["module"] == "deal_access"
    assert route_auth["action"] == "authorize_deal_route"
    assert route_auth["params"] == {"deal_id": "$route.dealId"}


def test_save_app_schema_preserves_declarative_page_routeauth_metadata(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    page = _base_page()
    page["route"] = "/projects/:projectId/settings"
    page["meta"] = {
        "routeAuth": {
            "module": "project_access",
            "action": "authorize_project_route",
            "params": [{"key": "project_id", "value": "$route.projectId"}],
        }
    }
    manifest = _base_manifest()
    manifest["default_route"] = "/projects/:projectId/settings"

    save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[page],
        custom_route_bundle=None,
        context_variables=context,
    )

    page_yaml = (tmp_path / "ui" / "pages" / "Dashboard.yaml").read_text(encoding="utf-8")

    assert "routeAuth:" in page_yaml
    assert "module: project_access" in page_yaml
    assert context.data["app_pages"][0]["meta"]["routeAuth"]["action"] == "authorize_project_route"
    assert context.data["app_pages"][0]["meta"]["routeAuth"]["params"] == {"project_id": "$route.projectId"}


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
def test_save_app_schema_checks_routeauth_companion_before_publishing(monkeypatch, tmp_path, custom, allowed):
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    field = "allowed" if allowed else "authorized"
    module = yaml.safe_dump({"module": {"id": "route_access"}, "actions": [{
        "id": "authorize_route", "output_schema": {
            "type": "object", "required": [field], "properties": {field: {"type": "boolean"}},
        },
    }]})
    original = {"modules/route_access/module.yaml": module}
    context = _Context({"generated_files": original})
    route_auth = {"module": "route_access", "action": "authorize_route", "params": {}}
    manifest = _base_manifest()
    if custom:
        bundle = _custom_route_bundle()
        bundle["route_manifest"][0]["meta"]["routeAuth"] = route_auth
        manifest.update(default_route="/deal-room", pages=[], custom_routes=["deal-room"])
        pages = []
    else:
        bundle = None
        pages = [{**_base_page(), "meta": {"routeAuth": route_auth}}]
    if allowed:
        save_app_schema_module.save_app_schema(manifest=manifest, pages=pages, custom_route_bundle=bundle, context_variables=context)
        assert context.get("app_schema_ready") is True
    else:
        with pytest.raises(ValueError, match="required boolean 'allowed'"):
            save_app_schema_module.save_app_schema(manifest=manifest, pages=pages, custom_route_bundle=bundle, context_variables=context)
        assert not list(tmp_path.iterdir())
        assert context.get("generated_files") == original
        assert context.get("app_schema_ready") is not True


def test_save_app_schema_rejects_invalid_custom_route_routeauth(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    manifest = {
        "app_name": "Investor Room",
        "version": "1.0.0",
        "default_route": "/deal-room",
        "pages": [],
        "custom_routes": ["deal-room"],
    }
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["meta"]["routeAuth"] = {
        "module": "",
        "action": "authorize_deal_route",
        "params": {},
    }

    with pytest.raises(ValueError, match=r"meta\.routeAuth\.module is required"):
        save_app_schema_module.save_app_schema(
            manifest=manifest,
            pages=[],
            custom_route_bundle=custom_bundle,
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_invalid_declarative_page_routeauth(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["meta"] = {
        "routeAuth": {
            "module": "",
            "action": "authorize_project_route",
            "params": {},
        }
    }

    with pytest.raises(ValueError, match=r"Page 'Dashboard'\.meta\.routeAuth\.module is required"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            custom_route_bundle=None,
            context_variables=_Context(),
        )


def test_save_app_schema_canonicalizes_manifest_page_index(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    manifest = _base_manifest()
    manifest["pages"] = ["StaleName"]

    save_app_schema_module.save_app_schema(
        manifest=manifest,
        pages=[_base_page()],
        context_variables=context,
    )

    assert context.data["app_manifest"]["pages"] == ["Dashboard"]


def test_save_app_schema_rejects_custom_route_overlap(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    manifest = _base_manifest()
    manifest["custom_routes"] = ["deal-room"]
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["path"] = "/dashboard"

    with pytest.raises(ValueError, match="must not overlap"):
        save_app_schema_module.save_app_schema(
            manifest=manifest,
            pages=[_base_page()],
            custom_route_bundle=custom_bundle,
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_custom_route_component_without_matching_registration(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    manifest = {
        "app_name": "Analytics App",
        "version": "1.0.0",
        "default_route": "/analytics",
        "pages": [],
        "custom_routes": ["analytics"],
    }
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["id"] = "analytics"
    custom_bundle["route_manifest"][0]["path"] = "/analytics"
    custom_bundle["route_manifest"][0]["component"] = "AnalyticsPage"
    custom_bundle["page_files"][0]["route_id"] = "analytics"
    custom_bundle["page_files"][0]["path"] = "ui/pages/custom/AnalyticsPage.jsx"
    custom_bundle["page_files"][0]["component_name"] = "AnalyticsPage"
    custom_bundle["page_files"][0]["registry_key"] = "WrongPage"

    with pytest.raises(ValueError) as exc_info:
        save_app_schema_module.save_app_schema(
            manifest=manifest,
            pages=[],
            custom_route_bundle=custom_bundle,
            context_variables=_Context(),
        )

    message = str(exc_info.value)
    assert "WrongPage" in message
    assert "AnalyticsPage" in message
    assert "/analytics" in message
    assert "ui/index.js registerComponent key" in message


def test_save_app_schema_rejects_custom_page_file_without_route_owner(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    manifest = {
        "app_name": "Reports App",
        "version": "1.0.0",
        "default_route": "/reports",
        "pages": [],
        "custom_routes": ["reports"],
    }
    custom_bundle = _custom_route_bundle()
    custom_bundle["route_manifest"][0]["id"] = "reports"
    custom_bundle["route_manifest"][0]["path"] = "/reports"
    custom_bundle["route_manifest"][0]["component"] = "ReportsPage"
    custom_bundle["page_files"][0]["route_id"] = "orphan"
    custom_bundle["page_files"][0]["path"] = "ui/pages/custom/OrphanPage.jsx"
    custom_bundle["page_files"][0]["component_name"] = "OrphanPage"
    custom_bundle["page_files"][0]["registry_key"] = "OrphanPage"

    with pytest.raises(ValueError) as exc_info:
        save_app_schema_module.save_app_schema(
            manifest=manifest,
            pages=[],
            custom_route_bundle=custom_bundle,
            context_variables=_Context(),
        )

    message = str(exc_info.value)
    assert "route_id 'orphan'" in message
    assert "route path, component key, custom page file, and ui/index.js registration" in message


def test_save_app_schema_rejects_duplicate_section_ids(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {"id": "hero", "primitive": "Panel", "config": {}},
        {"id": "hero", "primitive": "Empty", "config": {}},
    ]

    with pytest.raises(ValueError, match="duplicate section id"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_invalid_form_select_options(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {
            "id": "create-user",
            "primitive": "Form",
            "config": {
                "fields": [
                    {
                        "name": "role",
                        "label": "Role",
                        "type": "select",
                        "options": ["admin"],
                    }
                ]
            },
        }
    ]

    with pytest.raises(ValueError, match=r"options\[0\] must be an object"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_strips_blank_optional_form_placeholder(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {
            "id": "settings",
            "primitive": "Form",
            "config": {
                "fields": [
                    {
                        "name": "sla_hours",
                        "label": "SLA hours",
                        "type": "number",
                        "placeholder": "",
                    }
                ],
                "submit_action": {
                    "label": "Save",
                    "action_type": "submit",
                    "data_source": {"module_id": "tickets", "action_id": "save_settings"},
                    "event_type": "",
                },
            },
        }
    ]

    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[page],
        context_variables=_module_context(),
    )

    dashboard_yaml = (tmp_path / "ui" / "pages" / "Dashboard.yaml").read_text(
        encoding="utf-8"
    )
    assert "placeholder" not in dashboard_yaml
    assert "event_type" not in dashboard_yaml
    assert "href: /api/modules/tickets/save_settings" in dashboard_yaml


def test_save_app_schema_rejects_submit_action_without_data_source(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {
            "id": "settings",
            "primitive": "Form",
            "config": {
                "fields": [
                    {
                        "name": "default_queue",
                        "label": "Default queue",
                        "type": "text",
                        "required": True,
                    }
                ],
                "submit_label": "Save settings",
                "submit_action": {
                    "label": "Save settings",
                    "action_type": "submit",
                },
            },
        }
    ]

    with pytest.raises(ValueError, match=r"submit actions require data_source"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_api_endpoint_query_strings(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["sections"] = [
        {
            "id": "tickets",
            "primitive": "DataTable",
            "config": {
                "columns": [{"key": "title", "label": "Title"}],
                "api_endpoint": "/api/modules/tickets/list_tickets?limit=12",
            },
        }
    ]

    with pytest.raises(ValueError, match="model-authored endpoint URLs"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_compiles_explicit_submit_source(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _module_context()
    page = _base_page()
    page["sections"] = [
        {
            "id": "settings",
            "primitive": "Form",
            "config": {
                "fields": [
                    {
                        "name": "default_queue",
                        "label": "Default queue",
                        "type": "text",
                    }
                ],
                "submit_label": "Save settings",
                "submit_action": {
                    "label": "Save settings",
                    "action_type": "submit",
                    "data_source": {"module_id": "tickets", "action_id": "save_settings"},
                },
            },
        }
    ]

    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[page],
        context_variables=context,
    )

    dashboard_yaml = (tmp_path / "ui" / "pages" / "Dashboard.yaml").read_text(
        encoding="utf-8"
    )
    assert "href: /api/modules/tickets/save_settings" in dashboard_yaml


def test_save_app_schema_writes_shell_and_deep_merges_theme_patch(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()

    brand_dir = tmp_path / "brand"
    config_dir = tmp_path / "config"
    brand_dir.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    (brand_dir / "theme_config.json").write_text(
        json.dumps(
            {
                "theme": {"appearance": "dark", "density": "comfortable"},
                "ui": {"page": {"sectionGap": "2rem"}},
                "colors": {"primary": {"main": "#06b6d4"}},
            }
        ),
        encoding="utf-8",
    )
    (config_dir / "shell.json").write_text(
        json.dumps(
            {
                "header": {"logo": {"src": "logo.svg", "href": "/"}},
                "footer": {"links": [{"label": "Docs", "href": "/docs"}], "visible": True},
            }
        ),
        encoding="utf-8",
    )

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[_base_page()],
        theme_config_patch={
            "theme": {"density": "spacious"},
            "ui": {"page": {"sectionGap": "2.5rem"}, "shell": {"header": {"height": "4.5rem"}}},
        },
        shell_config={
            "header": {
                "actions": [
                    {
                        "id": "launch",
                        "intent": "custom",
                        "label": "Launch",
                        "path": "/launch",
                        "variant": "gradient",
                        "variants": [
                            {
                                "when": {"surface": "workflow_session"},
                                "label": "Open App",
                                "pathTemplate": "/apps/{appId}",
                                "fallbackPath": "/apps",
                            }
                        ],
                    }
                ]
            },
            "footer": {"visible": False},
            "navigation": {
                "policy": {
                    "desktop": {"global": "header", "local": "sidebar", "footer": "visible"},
                    "mobile": {"global": "bottomBar", "local": "sheet", "footer": "hidden"},
                    "maxMobileItems": 4,
                    "autoFromPages": False,
                }
            },
            "chrome": {
                "defaultMode": "standard",
                "modes": {
                    "conversation": {
                        "desktop": {"header": True, "footer": False, "bottomBar": False, "localNav": False},
                        "mobile": {"header": True, "footer": False, "bottomBar": False, "localNav": False},
                    }
                },
            },
        },
        context_variables=context,
    )

    merged_theme = json.loads((brand_dir / "theme_config.json").read_text(encoding="utf-8"))
    merged_shell = json.loads((config_dir / "shell.json").read_text(encoding="utf-8"))

    assert merged_theme["theme"]["appearance"] == "dark"
    assert merged_theme["theme"]["density"] == "spacious"
    assert merged_theme["ui"]["page"]["sectionGap"] == "2.5rem"
    assert merged_theme["ui"]["shell"]["header"]["height"] == "4.5rem"
    assert merged_theme["colors"]["primary"]["main"] == "#06b6d4"

    assert merged_shell["header"]["logo"]["src"] == "logo.svg"
    assert merged_shell["header"]["actions"][0]["label"] == "Launch"
    assert merged_shell["header"]["actions"][0]["variants"][0]["when"]["surface"] == "workflow_session"
    assert merged_shell["footer"]["visible"] is False
    assert merged_shell["footer"]["links"][0]["label"] == "Docs"
    assert merged_shell["navigation"]["policy"]["mobile"]["local"] == "sheet"
    assert merged_shell["navigation"]["policy"]["maxMobileItems"] == 4
    assert merged_shell["chrome"]["defaultMode"] == "standard"
    assert merged_shell["chrome"]["modes"]["conversation"]["mobile"]["bottomBar"] is False

    assert context.data["app_theme_config_patch"]["theme"]["density"] == "spacious"
    assert context.data["app_shell_config"]["footer"]["visible"] is False
    assert context.data["app_asset_manifest"] is None
    assert "brand/theme_config.json" in result
    assert "config/shell.json" in result


def test_save_app_schema_rejects_invalid_shell_mode(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = _base_page()
    page["shell_mode"] = "floating-toolbar"

    with pytest.raises(ValueError, match="shell_mode"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[page],
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_non_contract_shell_shortcut_fields(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="desktopHeader"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            shell_config={"shortcuts": {"desktopHeader": ["dashboard"]}},
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_non_contract_shell_policy_fields(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="max_mobile_items"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            shell_config={"navigation": {"policy": {"max_mobile_items": 4}}},
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_non_contract_chrome_fields(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="default_mode"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            shell_config={"chrome": {"default_mode": "standard"}},
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_route_override_shell_actions(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="route_overrides"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            shell_config={
                "header": {
                    "actions": [
                        {
                            "id": "create",
                            "label": "Create",
                            "path": "/create",
                            "route_overrides": [{"when": {"pathPrefix": "/chat"}, "path": "/apps"}],
                        }
                    ]
                }
            },
            context_variables=_Context(),
        )


def test_save_app_schema_rejects_path_based_shell_action_variant(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="when.path"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            shell_config={
                "header": {
                    "actions": [
                        {
                            "id": "create",
                            "label": "Create",
                            "path": "/create",
                            "variants": [
                                {"when": {"path": "/chat"}, "label": "Open", "path": "/apps"}
                            ],
                        }
                    ]
                }
            },
            context_variables=_Context(),
        )


def test_save_app_schema_writes_and_merges_asset_manifest(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "asset_manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "assets": [
                    {
                        "asset_id": "brand-logo",
                        "kind": "logo",
                        "source": "local",
                        "path": "brand/assets/logo.svg",
                        "url": None,
                        "alt": "Brand logo",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[_base_page()],
        asset_manifest={
            "version": "1.0",
            "assets": [
                {
                    "asset_id": "landing-hero",
                    "kind": "hero_image",
                    "source": "remote",
                    "path": None,
                    "url": "https://cdn.example.com/hero.png",
                    "alt": "Landing hero image",
                    "usage": ["Dashboard"],
                }
            ],
        },
        context_variables=context,
    )

    merged_manifest = json.loads((config_dir / "asset_manifest.json").read_text(encoding="utf-8"))
    assert merged_manifest["version"] == "1.0"
    assert merged_manifest["assets"][0]["asset_id"] == "landing-hero"
    assert context.data["app_asset_manifest"]["assets"][0]["asset_id"] == "landing-hero"
    assert "config/asset_manifest.json" in result


@pytest.mark.parametrize("manifest_source", ["emitted", "existing"])
def test_save_app_schema_checks_images_against_the_effective_manifest(monkeypatch, tmp_path, manifest_source):
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    page = {**_base_page(), "sections": [
        {"id": "hero", "primitive": "Image", "config": {"asset_id": "hero"}},
    ]}
    with pytest.raises(ValueError, match="page_schema.unknown_asset"):
        save_app_schema_module.save_app_schema(manifest=_base_manifest(), pages=[page], context_variables=_Context())
    assert not (tmp_path / "ui/pages/Dashboard.yaml").exists()
    assets = {"version": "1.0", "assets": [
        {"asset_id": "hero", "kind": "illustration", "source": "generated", "brief": "Brand art"},
    ]}
    if manifest_source == "existing":
        (tmp_path / "config").mkdir(exist_ok=True)
        (tmp_path / "config/asset_manifest.json").write_text(json.dumps(assets), encoding="utf-8")
    context = _Context()
    result = save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[page], context_variables=context,
        asset_manifest=assets if manifest_source == "emitted" else None,
    )
    assert "rejected" not in result
    assert context.get("app_schema_ready") is True


@pytest.mark.parametrize("shared", [False, True])
def test_save_app_schema_writes_data_contract_from_context(monkeypatch, tmp_path: Path, shared: bool) -> None:
    from mozaiksai.core.workflow.agents.factory import _workflow_tool_invocation
    from mozaiksai.core.workflow.context.authority import build_context_authority_policy
    from mozaiksai.core.workflow.context.schema import load_context_variables_config

    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    root = Path(__file__).resolve().parents[1]
    config = load_context_variables_config(yaml.safe_load(
        (root / "factory_app/workflows/AppGenerator/context_variables.yaml").read_text(encoding="utf-8"),
    ))
    policy = build_context_authority_policy(workflow_name="AppGenerator", definitions=config.definitions)
    approved = _data_contract()
    if shared:
        approved["shared_collections"] = approved["surfaces"][0]["collections"]
        approved["surfaces"] = []
    context = ContextVariablesBridge(factory_context({"data_contract": approved}), authority_policy=policy)
    context._bind_run(("AppGenerator", "test-app", "test-chat"), policy)
    with _workflow_tool_invocation(context):
        result = save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            context_variables=context,
        )

    from mozaiksai.core.workflow.generator_support.code_files import compile_data_contract

    data_contract = json.loads((tmp_path / "data" / "contract.json").read_text(encoding="utf-8"))
    # Written as assembly compiles the approved contract, so the overlay copy equals the assembled one.
    assert data_contract == compile_data_contract(approved)
    assert context.get("data_contract")["policies"]["default_scope_field"] == "app_id"
    assert context.get("app_data_contract") is None
    assert context.get("app_schema_ready") is True
    assert "data/contract.json" in result


def test_save_app_schema_rejects_shared_collection_with_undeclared_owner_field(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    approved = _data_contract()
    approved["shared_collections"] = approved["surfaces"][0]["collections"]
    approved["surfaces"] = []
    approved["shared_collections"][0]["owner_field"] = "undeclared_owner"
    context = ContextVariablesBridge(factory_context({"data_contract": approved}))
    with pytest.raises(ValueError, match="declared fields"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(), pages=[_base_page()], context_variables=context,
        )
    assert not (tmp_path / "data" / "contract.json").exists()


def test_save_app_schema_rejects_invalid_asset_manifest(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)

    with pytest.raises(ValueError, match="asset_manifest.assets"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            asset_manifest={"version": "1.0", "assets": {}},
            context_variables=_Context(),
        )


def test_save_app_schema_writes_to_generated_artifact_root(monkeypatch, tmp_path: Path) -> None:
    generated_root = tmp_path / "generated"
    monkeypatch.setenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", str(generated_root))
    monkeypatch.delenv("MOZAIKS_APP_ID", raising=False)
    context = _Context({"app_id": "app-one", "build_id": "build-one"})

    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(),
        pages=[_base_page()],
        context_variables=context,
    )

    output_dir = generated_root / "apps" / "app-one" / "build-one" / "app"
    assert (output_dir / "app.json").exists()
    provenance = yaml.safe_load((output_dir / "provenance.yaml").read_text(encoding="utf-8"))
    assert provenance["schema_version"] == "mozaiks.provenance.v1"
    assert provenance["created_with"]["workflow"] == "AppGenerator"
    assert provenance["created_with"]["build_id"] == "build-one"
    assert (output_dir / "ui" / "pages" / "Dashboard.yaml").exists()
    assert context.data["generated_app_dir"] == str(output_dir)


def test_save_app_schema_defaults_generated_root_to_repo_generated(monkeypatch) -> None:
    workspace = Path(__file__).resolve().parents[1]
    monkeypatch.delenv("MOZAIKS_GENERATED_ARTIFACTS_PATH", raising=False)

    assert save_app_schema_module._resolve_generated_artifacts_root() == (workspace / "generated").resolve()


def test_save_app_schema_propagates_filesystem_failure(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    monkeypatch.setattr(
        save_app_schema_module,
        "_persist_to_filesystem",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk unavailable")),
    )

    with pytest.raises(RuntimeError, match="Could not write schema files to disk"):
        save_app_schema_module.save_app_schema(
            manifest=_base_manifest(),
            pages=[_base_page()],
            context_variables=_Context(),
        )
