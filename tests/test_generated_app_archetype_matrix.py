from __future__ import annotations

import ast
import json
import textwrap
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from factory_app.workflows._shared.subscription_contract_context import (
    subscription_assignment_store,
)
from factory_app.workflows.AppGenerator.tools.app_build_plan import app_build_plan
from factory_app.workflows.AppGenerator.tools.app_validation import run_app_bundle_acceptance_gate
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from factory_app.workflows.AppGenerator.tools.render_auth_scaffold import save_auth_scaffold
from mozaiksai.core.adapters.ag2_task_batch_runner import AG2TaskBatchRunnerResult
from mozaiksai.core.admin.registry import AdminRegistry, build_admin_shell_routes
from mozaiksai.core.auth.adapters import registry as auth_registry
from mozaiksai.core.auth.adapters.base import BaseAuthAdapter, UserClaims
from mozaiksai.core.auth.adapters.registry import register_adapter, reset_auth_adapter
from mozaiksai.core.billing.fulfillment import (
    BillingFulfillmentCommandStore,
    BillingFulfillmentService,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.app.loader import AppLoader
from mozaiksai.core.runtime.composition import module_executor as module_executor_mod
from mozaiksai.core.runtime.composition.executor_registry import ExecutorRegistry
from mozaiksai.core.runtime.composition.module_executor import ModuleExecutor
from mozaiksai.core.startup import validation as startup_validation
from mozaiksai.core.tokens.wallet import TokenWalletLedger
from mozaiksai.core.validation import GeneratedAppValidationRequest, scan_functional_generated_app
from mozaiksai.core.validation.generated_app import validate_generated_app_bundle
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.generator_support.page_plan_utils import (
    _page_stem_from_path,
)
from mozaiksai.core.workflow.task_batches import (
    execute_task_batches_for_trigger,
    load_task_batches_config,
)
from mozaiksai.hosts import platform
from mozaiksai.hosts import runtime as runtime_host
from tests.factory_context import factory_context
from tests.page_plan_fixtures import _page_from_plan
from tests.reviewed_pack_fixture import reviewed_pack_fixture

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_ROOT = ROOT / "factory_app" / "workflows"


class _MatrixAuthAdapter(BaseAuthAdapter):
    name = "matrix"
    app_id: str | None = None

    async def validate_token(self, token: str) -> UserClaims:  # noqa: ARG002
        assert self.app_id is not None, "Matrix auth adapter needs the generated app identity"
        return UserClaims(
            user_id="matrix-user",
            email="matrix-user@example.test",
            name="Matrix User",
            roles=["user", "admin"],
            scopes=["access_as_user"],
            raw_claims={},
            provider=self.name,
            app_id=self.app_id,
        )

    def is_enabled(self) -> bool:
        return True


class _FakeMongoAdmin:
    async def command(self, *_args: Any, **_kwargs: Any) -> dict[str, int]:
        return {"ok": 1}


class _FakeMongoClient:
    def __init__(self) -> None:
        self.admin = _FakeMongoAdmin()

    def __getitem__(self, _name: str) -> _FakeMongoClient:
        return self

    def close(self) -> None:
        return None


class _PersistenceCollection:
    def __init__(self, *, app_id: str, module_id: str, entity_name: str, rows: list[dict[str, Any]]) -> None:
        self.app_id = app_id
        self.module_id = module_id
        self.entity_name = entity_name
        self.rows = rows

    async def insert_one(self, document: Mapping[str, Any]) -> dict[str, Any]:
        row = {"app_id": self.app_id, **dict(document)}
        self.rows.append(row)
        return {"inserted_id": row.get("_id") or row.get("id")}

    async def find_many(
        self,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int = 50,
        sort: Any = None,
        projection: Any = None,
    ) -> list[dict[str, Any]]:
        criteria = {"app_id": self.app_id, **dict(query or {})}
        rows = [
            dict(row)
            for row in self.rows
            if all(row.get(key) == value for key, value in criteria.items())
        ]
        return rows[:limit]

    async def count(self, query: Mapping[str, Any]) -> int:
        return len(await self.find_many(query, limit=len(self.rows)))

    async def find_one(self, query: Mapping[str, Any]) -> dict[str, Any] | None:
        rows = await self.find_many(query, limit=1)
        return rows[0] if rows else None

    async def aggregate(self, pipeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = await self.find_many({}, limit=len(self.rows))
        for stage in pipeline:
            if "$match" in stage:
                rows = [row for row in rows if all(row.get(key) == value for key, value in stage["$match"].items())]
            elif "$sort" in stage:
                for key, direction in reversed(list(stage["$sort"].items())):
                    rows.sort(key=lambda row: str(row.get(key, "")), reverse=direction == -1)
            elif "$skip" in stage:
                rows = rows[stage["$skip"]:]
            elif "$limit" in stage:
                rows = rows[:stage["$limit"]]
            else:
                raise AssertionError(f"Unsupported test aggregation stage: {stage}")
        return rows


class _PersistenceContext:
    stores: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def __init__(
        self,
        *,
        app_id: str,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        user_id: str | None = None,
        principal: Any | None = None,
        **_kwargs: Any,
    ) -> None:
        self.app_id = app_id
        self.tenant_id = tenant_id
        self.workspace_id = workspace_id
        self.user_id = user_id
        self._principal = principal

    @property
    def principal(self):
        return self._principal() if callable(self._principal) else self._principal

    def collection(self, module_id: str, entity_name: str) -> _PersistenceCollection:
        rows = self.stores.setdefault((module_id, entity_name), [])
        return _PersistenceCollection(
            app_id=self.app_id,
            module_id=module_id,
            entity_name=entity_name,
            rows=rows,
        )

    @classmethod
    def reset(cls) -> None:
        cls.stores = {}


class _RuntimeAcceptanceCollection:
    async def find_one(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def update_one(self, *args: Any, **kwargs: Any) -> None:
        return None


class _RuntimeAcceptancePersistence:
    def __init__(self) -> None:
        self.created_sessions: list[dict[str, Any]] = []

    async def create_chat_session(self, **kwargs: Any) -> None:
        self.created_sessions.append(dict(kwargs))

    async def get_or_assign_cache_seed(self, chat_id: str, app_id: str | None = None) -> int:
        return 12345

    async def load_run_history(self, chat_id: str, app_id: str | None = None) -> list[dict[str, Any]]:
        return []


@dataclass(frozen=True)
class _ArchetypeSpec:
    archetype_id: str
    app_id: str
    app_name: str
    plan: dict[str, Any]
    modules: tuple[str, ...]
    data_contract: dict[str, Any]
    pages: tuple[str, ...]
    runtime_checks: Callable[[TestClient, dict[str, str], Any], None]
    extra_files: dict[str, str] = field(default_factory=dict)
    workspace_files: dict[str, str] = field(default_factory=dict)
    auth_enabled: bool = False


def _fixture_plan(name: str) -> dict[str, Any]:
    raw = json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
    return raw.get("AppBuildPlan", raw)


def _file_map(assembled: Mapping[str, Any]) -> dict[str, str]:
    return {
        str(item["filename"]): str(item["content"])
        for item in assembled.get("code_files") or []
        if isinstance(item, Mapping) and item.get("filename")
    }


def _write_files(root: Path, files: Mapping[str, str]) -> None:
    for rel_path, content in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _validation_pages(plan: Mapping[str, Any], files: Mapping[str, str]) -> list[dict[str, Any]]:
    if files:
        return [
            yaml.safe_load(content)
            for path, content in files.items()
            if _page_stem_from_path(path)
        ]
    pages: list[dict[str, Any]] = []
    for page in plan.get("pages") or []:
        if not isinstance(page, Mapping):
            continue
        stem = None
        for rel_path in files:
            candidate = _page_stem_from_path(rel_path)
            if candidate and candidate == _page_stem_from_path(f"ui/pages/{page.get('name')}.yaml"):
                stem = candidate
                break
        if stem is None:
            route = str(page.get("route") or "").strip()
            stem = route.strip("/").split("/")[-1] if route and route != "/" else str(page.get("name") or "page")
        document = _page_from_plan(dict(page), stem=stem)
        for section, hint in zip(document["sections"], page.get("sections_hint") or [], strict=False):
            config = section["config"]
            source = config.get("data_source") or {}
            if section["primitive"] in {"DataTable", "ResourceTable"}:
                if not hint.get("config_hint"):
                    config["columns"] = ["id", "name", "status"]
                config["data_key"] = "reports" if source.get("action_id") == "view_report" else "items"
        pages.append(document)
    return pages


def _assert_not_missing_or_placeholder(response: Any, *, surface: str) -> None:
    body = response.text.lower()
    assert response.status_code != 404, f"ROUTE_GAP surface={surface} body={response.text}"
    assert response.status_code != 501, f"RUNTIME_GAP surface={surface} body={response.text}"
    assert "not implemented" not in body, f"MATERIALIZATION_GAP surface={surface} body={response.text}"
    assert "not_implemented" not in body, f"MATERIALIZATION_GAP surface={surface} body={response.text}"


def _module_contract(module_id: str, actions: list[tuple[str, str]]) -> str:
    action_entries = []
    for action_id, description in actions:
        entry: dict[str, Any] = {
            "id": action_id,
            "description": description,
            "handler_method": action_id,
            "input_schema": {"type": "object"},
            "output_schema": {"type": "object"},
        }
        entry["permissions"] = []
        entry["api_surface"] = None
        if action_id.startswith("list_") or action_id == "view_report":
            rows_key = "reports" if action_id == "view_report" else "items"
            entry["output_schema"] = {"type": "object", "properties": {
                rows_key: {"type": "array", "items": {"type": "object", "properties": {
                    name: {"type": "string"} for name in ("id", "name", "title", "status", "created_at", "project_id")
                }}},
                "count": {"type": "integer"},
            }}
        action_entries.append(entry)
    return yaml.safe_dump(
        {
            "schema_version": "mozaiks.module.v1",
            "module": {
                "id": module_id,
                "display_name": module_id.replace("_", " ").title(),
                "version": "1.0.0",
                "handler": "backend.handler:GeneratedHandler",
            },
            "actions": action_entries,
        },
        sort_keys=False,
    )


def _plan_actions(spec: _ArchetypeSpec, module_id: str) -> list[str]:
    for pack in spec.plan.get("capability_packs") or []:
        if not isinstance(pack, Mapping):
            continue
        if str(pack.get("capability_pack_id") or pack.get("surface_id") or "") != module_id:
            continue
        actions = [str(action) for action in pack.get("operations") or [] if str(action).strip()]
        if actions:
            return actions
    return []


def _simple_backend(module_id: str, actions: list[str]) -> dict[str, str]:
    methods = []
    for action in actions:
        if action.startswith("list_"):
            payload = '{"items": [], "count": 0}'
        elif action == "view_report":
            payload = '{"reports": [{"id": "report-1", "title": "Matrix Report", "created_at": "2026-08-01"}], "count": 1}'
        elif action.startswith("create_"):
            payload = '{"created": True, "payload": params}'
        elif action.startswith("export_"):
            payload = '{"exported": True, "download_url": "/exports/matrix.csv"}'
        elif action.startswith("publish_"):
            payload = '{"published": True}'
        elif action == "summarize_source":
            payload = '{"summary": str(params.get("source_text") or "")[:32]}'
        else:
            payload = '{"ok": True, "action": "' + action + '"}'
        methods.append(
            textwrap.dedent(
                f"""
                async def {action}(self, ctx, **params):
                    return {payload}
                """
            ).strip()
        )
    return {
        f"modules/{module_id}/backend/handler.py": (
            "class GeneratedHandler:\n"
            + "\n\n".join(textwrap.indent(method, "    ") for method in methods)
            + "\n"
        ),
        f"modules/{module_id}/backend/repo.py": (
            "class GeneratedRepo:\n"
            "    async def list(self):\n"
            "        return []\n"
        ),
        f"modules/{module_id}/backend/service.py": (
            "class GeneratedService:\n"
            "    async def health(self):\n"
            "        return {\"ok\": True}\n"
        ),
    }


def _persistent_backend(module_id: str, singular: str, title_field: str) -> dict[str, str]:
    return {
        f"modules/{module_id}/backend/handler.py": textwrap.dedent(
            f"""
            from .repo import Repo


            class GeneratedHandler:
                async def create_{singular}(self, ctx, **params):
                    record = {{
                        "id": str(params.get("{singular}_id") or params.get("id") or "{singular}-1"),
                        "{title_field}": str(params.get("{title_field}") or params.get("name") or params.get("title") or "Untitled"),
                        "status": str(params.get("status") or "open"),
                    }}
                    if params.get("project_id"):
                        record["project_id"] = params["project_id"]
                    return await Repo("{module_id}").create(ctx, record)

                async def list_{module_id}(self, ctx, **params):
                    return {{"items": await Repo("{module_id}").list(ctx, params), "count": 0}}
            """
        ).strip()
        + "\n",
        f"modules/{module_id}/backend/repo.py": textwrap.dedent(
            f"""
            from .policy import scoped_query, scope_record


            class Repo:
                def __init__(self, entity_name):
                    self.entity_name = entity_name

                async def create(self, ctx, record):
                    collection = ctx.persistence.collection("{module_id}", self.entity_name)
                    record = scope_record(ctx, record, entity_name=self.entity_name)
                    await collection.insert_one(record)
                    return record

                async def list(self, ctx, query):
                    collection = ctx.persistence.collection("{module_id}", self.entity_name)
                    return await collection.find_many(scoped_query(ctx, query, entity_name=self.entity_name), limit=50)
            """
        ).strip()
        + "\n",
        f"modules/{module_id}/backend/service.py": (
            "class GeneratedService:\n"
            "    async def health(self):\n"
            "        return {\"ok\": True}\n"
        ),
    }


def _data_contract(modules: tuple[str, ...]) -> dict[str, Any]:
    return {"version": "1", "surfaces": [
        {
            "surface_id": module_id,
            "surface_kind": "module",
            "collections": [{
                "name": module_id, "scope": "app", "tenancy": "per_user",
                "owner_field": "user_id", "entity": module_id.title(),
                "ownership": {"surface_id": module_id, "surface_kind": "module"},
                "fields": [{"name": name, "type": "string", "required": True}
                           for name in ("id", "user_id", "name", "title", "status", "project_id")],
            }],
        }
        for module_id in modules
    ]}


def _database_files(contract: dict[str, Any], *, migration_path: str) -> dict[str, str]:
    return {
        migration_path: json.dumps(
            {
                "migration_id": "001_indexes",
                "version": "1",
                "operations": [
                    {"type": "ensure_collection", "module_id": surface["surface_id"], "entity_name": collection["name"]}
                    for surface in contract["surfaces"] for collection in surface["collections"]
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
    }


def _base_plan(
    *,
    app_kind: str,
    pages: list[dict[str, Any]],
    modules: dict[str, list[str]],
    auth_strategy: str = "public",
    extra_tasks: list[dict[str, Any]] | None = None,
    capability_packs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = [
        {
            "task_id": "task_persistence",
            "task_type": "persistence_contract",
            "capability_pack_id": None,
            "surface_id": "database",
            "surface_kind": None,
            "execution_target": "AppGenerator",
            "initial_agent": "DatabaseAgent",
            "description": "Stage deterministic data contract.",
            "initial_message": "Generate data/contract.json and data/migrations/001_indexes.json.",
            "owned_paths": ["data/contract.json", "data/migrations/001_indexes.json"],
            "depends_on": [],
        }
    ]
    packs = list(capability_packs or [])
    for module_id, actions in modules.items():
        if not any(pack.get("capability_pack_id") == module_id for pack in packs):
            packs.append(
                {
                    "capability_pack_id": module_id,
                    "surface_id": module_id,
                    "surface_kind": "module",
                    "pack_type": "crud_pack",
                    "label": module_id.replace("_", " ").title(),
                    "summary": f"{module_id} module.",
                    "implementation_mode": "deterministic",
                    "primary_entities": [module_id.title()],
                    "primary_pages": [page["name"] for page in pages],
                    "operations": actions,
                    "required_integrations": [],
                    "agentic_extensions": [],
                }
            )
        tasks.extend(
            [
                {
                    "task_id": f"task_{module_id}_module",
                    "task_type": "module_contract",
                    "capability_pack_id": module_id,
                    "surface_id": module_id,
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ConfigMiddlewareAgent",
                    "description": f"Generate the {module_id} module contract.",
                    "initial_message": f"Generate modules/{module_id}/module.yaml.",
                    "owned_paths": [f"modules/{module_id}/module.yaml"],
                    "depends_on": ["task_persistence"],
                },
                {
                    "task_id": f"task_{module_id}_models",
                    "task_type": "data_models",
                    "capability_pack_id": module_id,
                    "surface_id": module_id,
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ModelAgent",
                    "description": f"Generate the {module_id} data shape contract.",
                    "initial_message": f"Generate modules/{module_id}/backend/schemas.py.",
                    "owned_paths": [f"modules/{module_id}/backend/schemas.py"],
                    "depends_on": [f"task_{module_id}_module"],
                },
                {
                    "task_id": f"task_{module_id}_services",
                    "task_type": "business_services",
                    "capability_pack_id": module_id,
                    "surface_id": module_id,
                    "surface_kind": "module",
                    "execution_target": "AppGenerator",
                    "initial_agent": "ServiceAgent",
                    "description": f"Generate the {module_id} backend service files.",
                    "initial_message": f"Generate backend files for {module_id}.",
                    "owned_paths": [
                        f"modules/{module_id}/backend/handler.py",
                        f"modules/{module_id}/backend/service.py",
                        f"modules/{module_id}/backend/repo.py",
                        f"modules/{module_id}/backend/policy.py",
                    ],
                    "depends_on": [f"task_{module_id}_models"],
                },
            ]
        )
    page_paths = [f"ui/pages/{str(page['name']).lower().replace(' ', '_')}.yaml" for page in pages]
    tasks.append(
        {
            "task_id": "task_pages",
            "task_type": "page_bundle",
            "capability_pack_id": None,
            "surface_id": "pages",
            "surface_kind": "ui_only",
            "execution_target": "AppGenerator",
            "initial_agent": "AppSchemaAgent",
            "description": "Generate declarative page schemas.",
            "initial_message": "Generate app.json and ui/pages/*.yaml files from AppBuildPlan pages.",
            "owned_paths": ["app.json", *page_paths],
            "depends_on": [f"task_{module_id}_services" for module_id in modules],
        }
    )
    tasks.extend(extra_tasks or [])
    return {
        "agent_message": f"Captured {app_kind} AppBuildPlan.",
        "app_kind": app_kind,
        "pages": pages,
        "entities": [{"name": module_id.title()} for module_id in modules],
        "roles": ["user"] if auth_strategy != "public" else [],
        "auth_strategy": auth_strategy,
        "service_scope": list(modules),
        "frontend_scope": [str(page["name"]) for page in pages],
        "capability_packs": packs,
        "external_integrations": [],
        "agent_backend_required": False,
                "build_tasks": tasks,
        "generation_order": [task["task_id"] for task in tasks],
    }


# The approved contract's runtime file; assembly writes config/subscriptions.yaml from it.
_MONETIZED_SUBSCRIPTION_CONFIG = {
    "schema_version": "mozaiks.subscriptions.v1",
    "label": "Matrix SaaS",
    "default_plan_id": "free",
    "assignment_store": subscription_assignment_store(),
    "plans": [
        {"plan_id": "free", "label": "Free", "capabilities": ["feature.module.reports.view_report"]},
        {"plan_id": "pro", "label": "Pro", "capabilities": [
            "feature.module.reports.view_report", "feature.module.reports.export_report",
        ]},
    ],
}


def _app_task_output(spec: _ArchetypeSpec, *, task_type: str, task: Mapping[str, Any]) -> dict[str, Any]:
    module_id = str(task.get("capability_pack_id") or "")
    if task_type == "persistence_contract":
        owned_paths = [str(path) for path in task.get("owned_paths") or []]
        migration_path = next(
            (path for path in owned_paths if path.startswith("data/migrations/")),
            "data/migrations/001_indexes.json",
        )
        return {"code_files": [{"filename": path, "content": content} for path, content in _database_files(spec.data_contract, migration_path=migration_path).items()]}
    if task_type == "module_contract":
        owned_paths = [str(path) for path in task.get("owned_paths") or []]
        if module_id == "reports":
            actions = [("view_report", "View reports."), ("export_report", "Export reports."),
                       ("list_reports", "List reports with explicit authenticated read access."),
                       ("get_reports", "Get a report with explicit authenticated read access.")]
            files = [{"filename": "modules/reports/module.yaml", "content": _module_contract("reports", actions)}]
            files.extend(
                {"filename": path, "content": "schema_version: mozaiks.events.v1\nevents: []\n"}
                for path in owned_paths
                if path.endswith("/contracts/events.yaml")
            )
            return {"code_files": files}
        if module_id == "entitlement_dispatch":
            actions = [(action, action.replace("_", " ").capitalize()) for action in _plan_actions(spec, module_id)]
            return {"code_files": [{"filename": "modules/entitlement_dispatch/module.yaml", "content": _module_contract("entitlement_dispatch", actions)}]}
        actions = {
            "projects": [("create_project", "Create project."), ("list_projects", "List projects.")],
            "tasks": [("create_task", "Create task."), ("list_tasks", "List tasks.")],
            "research": [("summarize_source", "Summarize source."), ("start_research", "Start research workflow.")],
            "incidents": [("create_incident", "Create incident."), ("list_incidents", "List incidents.")],
            "posts": [("create_post", "Create post."), ("list_posts", "List posts.")],
            "comments": [("create_comment", "Create comment."), ("list_comments", "List comments.")],
        }.get(module_id)
        if actions is None:
            actions = [(action, f"{action.replace('_', ' ').title()}.") for action in _plan_actions(spec, module_id)]
        files = [{"filename": f"modules/{module_id}/module.yaml", "content": _module_contract(module_id, actions)}]
        files.extend(
            {"filename": path, "content": "schema_version: mozaiks.events.v1\nevents: []\n"}
            for path in owned_paths
            if path.endswith("/contracts/events.yaml")
        )
        return {"code_files": files}
    if task_type == "business_services":
        owned_paths = {str(path) for path in task.get("owned_paths") or []}
        if module_id == "entitlement_dispatch":
            backend_files = _simple_backend(
                "entitlement_dispatch",
                _plan_actions(spec, module_id),
            )
            return {
                "code_files": [
                    {"filename": path, "content": content}
                    for path, content in backend_files.items()
                    if not owned_paths or path in owned_paths
                ]
            }
        if module_id in {"projects", "tasks"}:
            singular = module_id[:-1]
            title_field = "name" if module_id == "projects" else "title"
            return {"code_files": [{"filename": path, "content": content} for path, content in _persistent_backend(module_id, singular, title_field).items()]}
        actions = {
            "reports": ["view_report", "export_report", "list_reports", "get_reports"],
            "research": ["summarize_source", "start_research"],
            "incidents": ["create_incident", "list_incidents"],
            "posts": ["create_post", "list_posts"],
            "comments": ["create_comment", "list_comments"],
        }.get(module_id)
        if actions is None:
            actions = _plan_actions(spec, module_id)
        backend_files = _simple_backend(module_id, actions)
        return {
            "code_files": [
                {"filename": path, "content": content}
                for path, content in backend_files.items()
                if not owned_paths or path in owned_paths
            ]
        }
    if task_type == "data_models":
        owned_paths = [str(path) for path in task.get("owned_paths") or []]
        return {
            "code_files": [
                {"filename": path, "content": "from typing import TypedDict\n\n\nclass MatrixRecord(TypedDict, total=False):\n    id: str\n"}
                for path in owned_paths
                if path.endswith(".py")
            ]
        }
    if task_type == "page_bundle":
        return {
            "manifest": {
                "app_name": spec.app_name,
                "default_route": spec.plan["pages"][0]["route"],
                "auth_strategy": "third-party" if spec.auth_enabled else "public",
            },
            "pages": _validation_pages(spec.plan, {}),
            "code_files": [
                {
                    "filename": "app.json",
                    "content": json.dumps(
                        {
                            "appId": spec.app_id,
                            "appName": spec.app_name,
                            "version": "1.0.0",
                            "authRequired": spec.auth_enabled,
                            "startup": {"landing_spot": spec.plan["pages"][0]["route"]},
                        },
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                }
            ]
        }
    raise AssertionError(f"Unhandled matrix task: {task_type} {task}")


async def _materialize_spec(spec: _ArchetypeSpec, tmp_path: Path) -> tuple[dict[str, str], Path, Any]:
    plan = deepcopy(spec.plan)
    ctx = ContextVariablesBridge(factory_context(
        {
            "app_id": spec.app_id,
            "app_name": spec.app_name,
            "app_slug": spec.app_id,
            "chat_id": f"{spec.app_id}-chat",
            "build_timestamp": "2026-09-12T00:00:00Z",
            "build_task_model": "AppBuildTask",
            "app_validation_strategy_used": "skip",
            "app_validation_status": "skipped",
            "data_contract": spec.data_contract,
            "design_surface_map": {"surfaces": [
                {"surface_id": pack.get("surface_id") or pack["capability_pack_id"], "surface_kind": "module", "owner": "app",
                 "primary_entities": pack.get("primary_entities", []), "custom_reads": [],
                 "owned_mutations": pack.get("operations", [])}
                for pack in spec.plan["capability_packs"]
            ]},
        }
    ))
    if spec.archetype_id == "monetized_saas_reports":
        ctx.set("subscription_contract", {
            "contract_required": True,
            "subscription_config_file": deepcopy(_MONETIZED_SUBSCRIPTION_CONFIG),
            "selected_features_by_plan": {
                "free": ["module.reports.view_report"],
                "pro": ["module.reports.view_report", "module.reports.export_report"],
            },
            "module_contract_updates": [
                {"module_id": "reports", "action_id": "export_report",
                 "entitlement_gate": "feature.module.reports.export_report"},
            ],
        })
        reviewed = reviewed_pack_fixture(ctx.snapshot(), ["entitlement_dispatch"])
        ctx.set("design_docs_artifact", reviewed["design_docs_artifact"])
        ctx.set("workflow_name", "AppGenerator")
        identity = reviewed["design_docs_artifact"]["commit_metadata"]["metadata"]["summary_payload"]["access_policy_review"]["pack_identities"][0]
        for pack in plan["capability_packs"]:
            if pack["capability_pack_id"] == "entitlement_dispatch":
                pack.update(pack_source_path=str(ROOT / "factory_app/build_context/entitlement_dispatch"),
                            **{key: identity[key] for key in ("version", "digest")})
    app_build_plan(AppBuildPlan=plan, context_variables=ctx)
    assert ctx.get("app_plan_ready") is True, f"PLAN_LOSS archetype={spec.archetype_id}"

    task_batches = load_task_batches_config("AppGenerator", workflows_root=WORKFLOWS_ROOT)
    assert task_batches is not None
    checkpoints: list[dict[str, Any]] = []

    async def checkpoint(updates: dict[str, Any]) -> None:
        checkpoints.append(deepcopy(updates))
        for key, value in updates.items():
            ctx.set(key, value)

    async def _fake_run(self: Any, request: Any) -> AG2TaskBatchRunnerResult:
        assert checkpoints[-1]["app_task_batch_results"]["_meta"]["in_flight"][request.task_id]
        task = dict(request.context_variables.get("current_build_task") or {})
        output = _app_task_output(
            spec,
            task_type=str(request.context_variables.get("current_build_task_type") or task.get("task_type")),
            task=task,
        )
        return AG2TaskBatchRunnerResult(
            status=RunStatus.COMPLETED,
            output=output,
            channel_id=f"{request.batch_id}:{request.task_id}",
            close_reason="deterministic_archetype_matrix",
        )

    import mozaiksai.core.adapters.ag2_task_batch_runner as ag2_task_batch_runner

    original_run = ag2_task_batch_runner.AG2TaskBatchRunner.run
    ag2_task_batch_runner.AG2TaskBatchRunner.run = _fake_run
    try:
        await execute_task_batches_for_trigger(
            workflow_name="AppGenerator",
            trigger_agent="AppPlanAgent",
            batches_config=task_batches,
            agents={
                "ConfigMiddlewareAgent": object(),
                "DatabaseAgent": object(),
                "ModelAgent": object(),
                "ServiceAgent": object(),
                "AppSchemaAgent": object(),
            },
            context_variables=ctx.snapshot(),
            chat_id=ctx.get("chat_id"),
            app_id=ctx.get("app_id"),
            user_id="matrix-user",
            fresh_agents_per_task=False,
            checkpoint=checkpoint,
            parent_channel_id=f"{spec.app_id}-matrix-parent",
        )
    finally:
        ag2_task_batch_runner.AG2TaskBatchRunner.run = original_run

    assert checkpoints[-1]["app_task_batch_results"]["_meta"]["in_flight"] == {}
    assert ctx.get("app_task_batch_status") == "completed", {
        task: failure.get("error") for task, failure in (ctx.get("app_task_batch_results").get("_failed") or {}).items()
    }

    assembled = await assemble_app_tasks(context_variables=ctx)
    files = _file_map(assembled)
    assert json.loads(files["app.json"])["appId"] == spec.app_id
    if spec.auth_enabled:
        auth_scaffold = await save_auth_scaffold(
            context_variables=ctx,
        )
        files.update(_file_map(auth_scaffold))
    files.update(spec.extra_files)

    # This fixture stops before export; apply the same final route composition
    # that generate_and_download performs before its acceptance gate.
    from factory_app.workflows.AppGenerator.tools.code_file_utils import compose_bundle_auth_routes

    compose_bundle_auth_routes(files)

    validation = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files=files,
            pages=_validation_pages(spec.plan, files),
            build_tasks=spec.plan.get("build_tasks", []),
            capability_packs=spec.plan.get("capability_packs", []),
        )
    )
    assert validation.passed is True, f"MATERIALIZATION_GAP {spec.archetype_id}: {validation.diagnostics}"
    assert scan_functional_generated_app(files, capability_packs=spec.plan.get("capability_packs", [])) == []
    # This deterministic corpus proves static admission; configured CI Mongo must
    # not silently turn it into a separate runtime-smoke integration suite.
    with pytest.MonkeyPatch.context() as offline:
        offline.setattr(
            run_app_bundle_acceptance_gate.__globals__["app_runtime_smoke"],
            "resolve_smoke_mongo_uri", lambda: None,
        )
        gate = await run_app_bundle_acceptance_gate(
            files=files,
            context_variables=ctx,
            capability_packs=spec.plan.get("capability_packs", []),
        )
    assert gate["status"] == "pending", f"MATERIALIZATION_GAP {spec.archetype_id}: {gate}"
    assert gate["validation_evidence"]["failed"] == []
    assert gate["validation_evidence"]["skipped"] == ["app_runtime_load_worker", "app_runtime_smoke"]

    for page in spec.plan.get("pages", []):
        route = str(page.get("route") or "")
        if route:
            assert any(f"route: {route}" in content for path, content in files.items() if path.startswith("ui/pages/")), (
                f"PLAN_LOSS archetype={spec.archetype_id} route={route}"
            )
    for module_id in spec.modules:
        assert f"modules/{module_id}/module.yaml" in files, f"MODULE_GAP archetype={spec.archetype_id} module={module_id}"

    app_root = tmp_path / spec.archetype_id / "app"
    _write_files(app_root, files)
    if spec.workspace_files:
        _write_files(app_root.parent, spec.workspace_files)
    loaded = await AppLoader.load(str(app_root))
    assert {module.name for module in loaded.modules} == set(spec.modules)
    for page_name in spec.pages:
        assert page_name in {page.name for page in loaded.definition.pages}
    return files, app_root, loaded


def _configure_platform(
    *,
    app_root: Path,
    loaded: Any,
    spec: _ArchetypeSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PLATFORM_PATH", str(app_root))
    monkeypatch.setenv("AUTH_ENABLED", "true" if spec.auth_enabled else "false")
    monkeypatch.setenv("AUTH_PROVIDER", "matrix")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("MOZAIKS_DATABASE_STARTUP_POLICY", "best_effort")
    if spec.workspace_files:
        monkeypatch.setenv("MOZAIKS_WORKFLOWS_PATH", str(app_root.parent / "workflows"))
    fake_mongo = _FakeMongoClient()
    monkeypatch.setattr(runtime_host, "get_mongo_client", lambda: fake_mongo)
    monkeypatch.setattr(startup_validation, "get_mongo_client", lambda: fake_mongo)
    monkeypatch.setattr(module_executor_mod, "MongoPersistenceContext", _PersistenceContext)
    reset_auth_adapter()
    if spec.auth_enabled:
        monkeypatch.setattr(_MatrixAuthAdapter, "app_id", spec.app_id)
        register_adapter("matrix", _MatrixAuthAdapter)

    # Monetized archetypes get the REAL entitlement chain, not a no-op: the
    # ConfiguredEntitlementAdapter reads the bundle's own subscriptions.yaml
    # and an in-memory assignment store, and the platform's billing
    # fulfillment endpoint is wired so runtime checks can flip entitlement
    # by applying verified-provider commands over HTTP — the same loop a
    # deployed generated app runs.
    entitlement_checker = None
    platform.app.state.billing_fulfillment_command_store = None
    platform.app.state.billing_fulfillment_service_factory = None
    if loaded.subscriptions_config is not None:
        from tests.test_generated_saas_subscription_runtime_acceptance import (
            _Collection as _SaasCollection,
        )
        from tests.test_generated_saas_subscription_runtime_acceptance import (
            _Database as _SaasDatabase,
        )
        from tests.test_generated_saas_subscription_runtime_acceptance import (
            _NoopAuditLogger as _SaasNoopAuditLogger,
        )

        assignments = _SaasCollection([])
        fulfillment_db = _SaasDatabase()
        ledger = TokenWalletLedger(database=fulfillment_db)
        command_store = BillingFulfillmentCommandStore(database=fulfillment_db)
        entitlement_checker = ConfiguredEntitlementAdapter(
            config=loaded.subscriptions_config,
            collection_resolver=lambda alias: assignments,
        )
        monkeypatch.setenv("INTERNAL_API_KEY", "matrix-internal-key")
        monkeypatch.setattr(
            "mozaiksai.hosts.routers.billing.get_audit_logger",
            lambda: _SaasNoopAuditLogger(),
        )
        monkeypatch.setattr(
            "mozaiksai.core.runtime.composition.module_executor.get_audit_logger",
            lambda: _SaasNoopAuditLogger(),
        )
        platform.app.state.billing_fulfillment_command_store = command_store
        platform.app.state.billing_fulfillment_service_factory = (
            lambda request: BillingFulfillmentService(
                config=loaded.subscriptions_config,
                ledger=ledger,
                collection_resolver=lambda alias: assignments,
                command_store=command_store,
            )
        )

    executor = ModuleExecutor(
        entitlement_checker=entitlement_checker,
        data_contract=loaded.data_contract,
    )
    for module in loaded.modules:
        executor.register(
            module.name,
            module.handler,
            action_method_map=module.action_method_map,
            action_permissions=module.action_permissions_map,
            action_schemas=module.action_schemas_map,
            action_entitlements=module.action_entitlement_map,
        )
    registry = ExecutorRegistry()
    registry.register(executor)
    platform.app.state.executor_registry = registry
    assert loaded.definition.config["appId"] == spec.app_id
    platform.app.state.loaded_app_id = spec.app_id
    platform.app.state.subscriptions_config = loaded.subscriptions_config
    platform.app.state.failed_module_names = []
    platform.app.state.startup_degraded = False
    platform.app.state.startup_degraded_reason = None
    platform.app.state.module_action_surfaces = {
        module.name: module.action_api_surface_map for module in loaded.modules
    }


def _admin_registry_file() -> dict[str, str]:
    return {
        "admin/admin_registry.yaml": textwrap.dedent(
            """
            schema_version: mozaiks.admin.registry.v1
            pages:
              - id: operations
                label: Operations
                path: /admin/operations
                order: 10
                enabled: true
                scope: app
                surfaces: [platform]
            """
        ).lstrip()
    }


def _workflow_files() -> dict[str, str]:
    return {
        "workflows/ResearchWorkflow/orchestrator.yaml": textwrap.dedent(
            """
            schema_version: mozaiks.orchestrator.v1
            workflow_name: ResearchWorkflow
            max_turns: 3
            human_in_the_loop: false
            workflow_startup_mode: AgentDriven
            orchestration_pattern: ag2_network
            initial_message: ResearchAgent, summarize the supplied local source text.
            initial_agent: ResearchAgent
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/agents.yaml": textwrap.dedent(
            """
            agents:
              - name: ResearchAgent
                prompt_sections:
                  - id: role
                    heading: '[ROLE]'
                    content: Deterministically summarize local source text.
                  - id: output
                    heading: '[OUTPUT]'
                    content: Return valid JSON matching ResearchSummary.
                max_consecutive_auto_reply: 2
                structured_outputs_required: true
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/context_variables.yaml": textwrap.dedent(
            """
            definitions:
              source_text:
                source:
                  type: state
                  default: Local deterministic source
            agents:
              ResearchAgent:
                variables: [source_text]
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/structured_outputs.yaml": textwrap.dedent(
            """
            schema_version: mozaiks.structured_outputs.v1
            registry:
              ResearchAgent: ResearchSummary
            models:
              ResearchSummary:
                type: model
                fields:
                  summary:
                    type: str
                    description: Source summary.
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/tools.yaml": textwrap.dedent(
            """
            tools:
              - agent: ResearchAgent
                file: summarize.py
                function: summarize_source
                tool_type: Agent_Tool
                auto_tool_call: false
            lifecycle_tools: []
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/tools/__init__.py": "",
        "workflows/ResearchWorkflow/tools/summarize.py": "async def summarize_source(source_text: str):\n    return {'summary': source_text[:32]}\n",
        "workflows/ResearchWorkflow/transition_graph.yaml": textwrap.dedent(
            """
            transition_rules:
              - source_agent: ResearchAgent
                target_agent: terminate
                transition_type: after_turn
            """
        ).lstrip(),
        "workflows/ResearchWorkflow/ui_config.yaml": "visual_agents:\n  - ResearchAgent\n",
    }


def _crud_checks(client: TestClient, _files: dict[str, str], _loaded: Any) -> None:
    headers = {"Authorization": "Bearer matrix-token"}
    for name, route in (("projects", "/projects"), ("tasks", "/tasks")):
        page = client.get(f"/api/pages/{name}", headers=headers)
        _assert_not_missing_or_placeholder(page, surface=f"/api/pages/{name}")
        assert page.status_code == 200
        assert page.json()["route"] == route
    create_project = client.post(
        "/api/modules/projects/create_project",
        json={"params": {"name": "Matrix Project"}},
        headers=headers,
    )
    _assert_not_missing_or_placeholder(create_project, surface="/api/modules/projects/create_project")
    assert create_project.status_code == 200
    list_projects = client.post("/api/modules/projects/list_projects", json={"params": {}}, headers=headers)
    _assert_not_missing_or_placeholder(list_projects, surface="/api/modules/projects/list_projects")
    assert list_projects.status_code == 200
    assert list_projects.json()["items"][0]["name"] == "Matrix Project"


def _saas_checks(client: TestClient, _files: dict[str, str], loaded: Any) -> None:
    """Prove the subscription → entitlement → gate chain, not just page serving.

    The gated action must be DENIED on the free default plan, GRANTED after a
    verified-provider fulfillment command upgrades the user to pro through the
    app's own /api/billing/fulfillment/apply endpoint, and DENIED again after
    cancellation — the exact loop a deployed monetized app runs.
    """
    headers = {"Authorization": "Bearer matrix-token"}
    page = client.get("/api/pages/reports", headers=headers)
    _assert_not_missing_or_placeholder(page, surface="/api/pages/reports")
    assert page.status_code == 200

    # The free default plan grants the approved report-view feature.
    list_reports = client.post("/api/modules/reports/view_report", json={"params": {}}, headers=headers)
    _assert_not_missing_or_placeholder(list_reports, surface="/api/modules/reports/view_report")
    assert list_reports.status_code == 200

    # Export is pro-only: denied before any subscription exists.
    denied = client.post("/api/modules/reports/export_report", json={"params": {}}, headers=headers)
    assert denied.status_code == 402, (
        f"ENTITLEMENT_GATE_INERT: expected 402 before fulfillment, got {denied.status_code}"
    )
    assert denied.json()["detail"]["error_code"] == "ENTITLEMENT_REQUIRED"
    gate = denied.json()["detail"]
    assert gate["capability_id"] and len(gate["scope_key"]) == 64
    access_path = "/api/subscriptions/access/reports/export_report"
    expected = {"scope_key": gate["scope_key"], "capability_id": gate["capability_id"]}
    assert client.post(access_path, headers=headers).json() == {**expected, "granted": False}

    fulfillment_headers = {"x-internal-api-key": "matrix-internal-key"}

    def _apply(command_id: str, event_type: str) -> None:
        response = client.post(
            "/api/billing/fulfillment/apply",
            json={
                "command_id": command_id,
                "event_type": event_type,
                "source": "mozaikspay",
                "app_id": loaded.definition.config["appId"],
                "user_id": "matrix-user",
                "plan_id": "pro",
                "occurred_at": "2026-08-01T00:00:00+00:00",
            },
            headers=fulfillment_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "applied"

    _apply("cmd_matrix_saas_activate_1", "subscription_activated")
    assert client.post(access_path, headers=headers).json() == {**expected, "granted": True}
    granted = client.post("/api/modules/reports/export_report", json={"params": {}}, headers=headers)
    assert granted.status_code == 200, (
        f"ENTITLEMENT_NOT_GRANTED after fulfillment: {granted.status_code} {granted.text[:200]}"
    )

    _apply("cmd_matrix_saas_cancel_1", "subscription_cancelled")
    assert client.post(access_path, headers=headers).json() == {**expected, "granted": False}
    denied_again = client.post("/api/modules/reports/export_report", json={"params": {}}, headers=headers)
    assert denied_again.status_code == 402, (
        f"ENTITLEMENT_NOT_REVOKED after cancellation: {denied_again.status_code}"
    )


def _workflow_checks(client: TestClient, _files: dict[str, str], _loaded: Any) -> None:
    import os

    from mozaiksai.core.workflow.workflow_manager import initialize_workflows, workflow_manager

    workflow_root = Path(os.environ["MOZAIKS_WORKFLOWS_PATH"])
    initialize_workflows(str(workflow_root))
    assert "ResearchWorkflow" in workflow_manager.get_all_workflow_names(), "WORKFLOW_GAP workflow=ResearchWorkflow"
    headers = {"Authorization": "Bearer matrix-token"}
    workflows = client.get("/api/workflows", headers=headers)
    _assert_not_missing_or_placeholder(workflows, surface="/api/workflows")
    assert workflows.status_code in {200, 401, 403}
    summarize = client.post(
        "/api/modules/research/summarize_source",
        json={"params": {"source_text": "Deterministic local research source"}},
        headers=headers,
    )
    _assert_not_missing_or_placeholder(summarize, surface="/api/modules/research/summarize_source")
    assert summarize.status_code == 200
    assert summarize.json()["summary"] == "Deterministic local research sou"


def _admin_checks(client: TestClient, _files: dict[str, str], _loaded: Any) -> None:
    shell = client.get("/api/shell-config?surface=platform")
    _assert_not_missing_or_placeholder(shell, surface="/api/shell-config")
    assert shell.status_code == 200
    paths = {page.get("path") for page in shell.json().get("pages", [])}
    assert "/operations" in paths
    admin_registry = AdminRegistry.model_validate(yaml.safe_load(_files["admin/admin_registry.yaml"]) or {})
    admin_routes = {route["path"] for route in build_admin_shell_routes(admin_registry)}
    assert "/admin/operations" in admin_routes
    denied = client.post("/api/modules/incidents/list_incidents", json={"params": {}})
    _assert_not_missing_or_placeholder(denied, surface="/api/modules/incidents/list_incidents")
    assert denied.status_code in {401, 403}
    incidents = client.post(
        "/api/modules/incidents/list_incidents",
        json={"params": {}},
        headers={"Authorization": "Bearer matrix-token"},
    )
    _assert_not_missing_or_placeholder(incidents, surface="/api/modules/incidents/list_incidents")
    assert incidents.status_code == 200


def _community_checks(client: TestClient, _files: dict[str, str], _loaded: Any) -> None:
    for name in ("posts", "comments"):
        page = client.get(f"/api/pages/{name}")
        _assert_not_missing_or_placeholder(page, surface=f"/api/pages/{name}")
        assert page.status_code == 200
    denied = client.post("/api/modules/posts/create_post", json={"params": {"title": "Hello"}})
    _assert_not_missing_or_placeholder(denied, surface="/api/modules/posts/create_post")
    assert denied.status_code in {401, 403}
    headers = {"Authorization": "Bearer matrix-token"}
    post = client.post("/api/modules/posts/create_post", json={"params": {"title": "Hello"}}, headers=headers)
    _assert_not_missing_or_placeholder(post, surface="/api/modules/posts/create_post")
    assert post.status_code == 200
    comments = client.post("/api/modules/comments/list_comments", json={"params": {}}, headers=headers)
    _assert_not_missing_or_placeholder(comments, surface="/api/modules/comments/list_comments")
    assert comments.status_code == 200


def _matrix_specs() -> list[_ArchetypeSpec]:
    saas_plan = _fixture_plan("appplan_saas_entitlement_dispatch_output.json")
    projects_plan = _base_plan(
        app_kind="authenticated_crud_projects",
        pages=[
            {
                "name": "projects",
                "route": "/projects",
                "title": "Projects",
                "page_type_hint": "record_list",
                "sections_hint": [
                    {
                        "primitive": "DataTable",
                        "section_id_hint": "projects",
                        "title_hint": "Projects",
                        "data_source": {"module_id": "projects", "action_id": "list_projects"},
                    }
                ],
            },
            {
                "name": "tasks",
                "route": "/tasks",
                "title": "Tasks",
                "page_type_hint": "record_list",
                "sections_hint": [
                    {
                        "primitive": "DataTable",
                        "section_id_hint": "tasks",
                        "title_hint": "Tasks",
                        "data_source": {"module_id": "tasks", "action_id": "list_tasks"},
                    }
                ],
            },
        ],
        modules={"projects": ["create_project", "list_projects"], "tasks": ["create_task", "list_tasks"]},
        auth_strategy="role-based",
    )
    workflow_plan = _base_plan(
        app_kind="workflow_agent",
        pages=[
            {
                "name": "research",
                "route": "/research",
                "title": "Research",
                "page_type_hint": "workflow_board",
                "sections_hint": [
                    {
                        "primitive": "ActionButton",
                        "section_id_hint": "start-research",
                        "title_hint": "Start Research",
                        "config_hint": json.dumps({"actions": [{
                            "label": "Start Research",
                            "action_type": "submit",
                            "data_source": {"module_id": "research", "action_id": "start_research"},
                        }]}),
                    }
                ],
            }
        ],
        modules={"research": ["summarize_source", "start_research"]},
    )
    workflow_plan["agent_backend_required"] = True
    workflow_plan["workflow_touchpoints"] = [
        {
            "page_name": "research",
            "workflow_id": "ResearchWorkflow",
            "label": "Start research",
            "context_variables": {"source_text": "Local deterministic source"},
        }
    ]
    admin_plan = _base_plan(
        app_kind="admin_operations_dashboard",
        pages=[
            {
                "name": "operations",
                "route": "/operations",
                "title": "Operations",
                "page_type_hint": "analytics_dashboard",
                "sections_hint": [
                    {
                        "primitive": "DataTable",
                        "section_id_hint": "incidents",
                        "title_hint": "Incidents",
                        "data_source": {"module_id": "incidents", "action_id": "list_incidents"},
                    }
                ],
            }
        ],
        modules={"incidents": ["create_incident", "list_incidents"]},
    )
    community_plan = _base_plan(
        app_kind="community_content",
        pages=[
            {
                "name": "posts",
                "route": "/posts",
                "title": "Posts",
                "page_type_hint": "activity_feed",
                "sections_hint": [
                    {
                        "primitive": "ResourceTable",
                        "section_id_hint": "posts",
                        "title_hint": "Posts",
                        "data_source": {"module_id": "posts", "action_id": "list_posts"},
                    }
                ],
            },
            {
                "name": "comments",
                "route": "/comments",
                "title": "Comments",
                "page_type_hint": "record_list",
                "sections_hint": [
                    {
                        "primitive": "DataTable",
                        "section_id_hint": "comments",
                        "title_hint": "Comments",
                        "data_source": {"module_id": "comments", "action_id": "list_comments"},
                    }
                ],
            },
        ],
        modules={"posts": ["create_post", "list_posts"], "comments": ["create_comment", "list_comments"]},
    )
    return [
        _ArchetypeSpec(
            archetype_id="authenticated_crud_projects",
            app_id="project_management",
            app_name="Project Management",
            plan=projects_plan,
            modules=("projects", "tasks"),
            data_contract=_data_contract(("projects", "tasks")),
            pages=("projects", "tasks"),
            runtime_checks=_crud_checks,
            auth_enabled=True,
        ),
        _ArchetypeSpec(
            archetype_id="monetized_saas_reports",
            app_id="generated-saas-plan",
            app_name="Generated SaaS Plan",
            plan=saas_plan,
            modules=("entitlement_dispatch", "reports"),
            data_contract=json.loads((ROOT / "tests/fixtures/appplan_saas_entitlement_dispatch_output.json").read_text(encoding="utf-8"))["context"]["data_contract"],
            pages=("reports",),
            runtime_checks=_saas_checks,
            auth_enabled=True,
        ),
        _ArchetypeSpec(
            archetype_id="workflow_agent_research",
            app_id="workflow-agent-matrix",
            app_name="Workflow Agent Matrix",
            plan=workflow_plan,
            modules=("research",),
            data_contract=_data_contract(("research",)),
            pages=("research",),
            runtime_checks=_workflow_checks,
            workspace_files=_workflow_files(),
            auth_enabled=True,
        ),
        _ArchetypeSpec(
            archetype_id="admin_operations_dashboard",
            app_id="ops-dashboard",
            app_name="Operations Dashboard",
            plan=admin_plan,
            modules=("incidents",),
            data_contract=_data_contract(("incidents",)),
            pages=("operations",),
            runtime_checks=_admin_checks,
            extra_files=_admin_registry_file(),
            auth_enabled=True,
        ),
        _ArchetypeSpec(
            archetype_id="community_content",
            app_id="community-content",
            app_name="Community Content",
            plan=community_plan,
            modules=("posts", "comments"),
            data_contract=_data_contract(("posts", "comments")),
            pages=("posts", "comments"),
            runtime_checks=_community_checks,
            auth_enabled=True,
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("spec", _matrix_specs(), ids=lambda spec: spec.archetype_id)
async def test_appbuildplan_archetype_matrix_materializes_deterministically_and_boots(
    spec: _ArchetypeSpec,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous_state = {
        "executor_registry": getattr(platform.app.state, "executor_registry", None),
        "loaded_app_id": getattr(platform.app.state, "loaded_app_id", None),
        "subscriptions_config": getattr(platform.app.state, "subscriptions_config", None),
        "failed_module_names": list(getattr(platform.app.state, "failed_module_names", [])),
        "startup_degraded": getattr(platform.app.state, "startup_degraded", False),
        "startup_degraded_reason": getattr(platform.app.state, "startup_degraded_reason", None),
        "module_action_surfaces": deepcopy(getattr(platform.app.state, "module_action_surfaces", {})),
    }
    _PersistenceContext.reset()
    try:
        files_one, app_root, loaded = await _materialize_spec(spec, tmp_path / "run1")
        files_two, _, _ = await _materialize_spec(spec, tmp_path / "run2")
        assert files_one == files_two, f"MATERIALIZATION_GAP nondeterministic file map for {spec.archetype_id}"

        _configure_platform(app_root=app_root, loaded=loaded, spec=spec, monkeypatch=monkeypatch)
        fake_persistence = _RuntimeAcceptancePersistence()
        fake_chat_collection = _RuntimeAcceptanceCollection()

        async def _fake_chat_coll() -> _RuntimeAcceptanceCollection:
            return fake_chat_collection

        monkeypatch.setattr(platform, "persistence_manager", fake_persistence)
        monkeypatch.setattr(platform.runtime_app, "persistence_manager", fake_persistence)
        monkeypatch.setattr(platform.runtime_app, "_chat_coll", _fake_chat_coll)
        monkeypatch.setattr(platform.runtime_app, "simple_transport", None)
        monkeypatch.setattr(platform.runtime_app, "mongo_client", _FakeMongoClient())

        with TestClient(platform.app, raise_server_exceptions=False) as client:
            health = client.get("/health")
            assert health.status_code == 200, health.text
            shell = client.get("/api/shell-config?surface=platform")
            _assert_not_missing_or_placeholder(shell, surface="/api/shell-config")
            assert shell.status_code == 200, shell.text
            spec.runtime_checks(client, files_one, loaded)
    finally:
        from mozaiksai.core.workflow.workflow_manager import initialize_workflows

        initialize_workflows(str(WORKFLOWS_ROOT))
        platform.app.state.executor_registry = previous_state["executor_registry"]
        platform.app.state.loaded_app_id = previous_state["loaded_app_id"]
        platform.app.state.subscriptions_config = previous_state["subscriptions_config"]
        platform.app.state.failed_module_names = previous_state["failed_module_names"]
        platform.app.state.startup_degraded = previous_state["startup_degraded"]
        platform.app.state.startup_degraded_reason = previous_state["startup_degraded_reason"]
        platform.app.state.module_action_surfaces = previous_state["module_action_surfaces"]
        auth_registry._adapter_registry.clear()
        reset_auth_adapter()


@pytest.mark.asyncio
async def test_archetype_matrix_acceptance_fails_when_declared_surface_is_dropped(tmp_path: Path) -> None:
    spec = next(item for item in _matrix_specs() if item.archetype_id == "community_content")
    files, _, _ = await _materialize_spec(spec, tmp_path / "run")
    mutated = dict(files)
    handler_path = "modules/comments/backend/handler.py"
    source = mutated[handler_path]
    handler = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == "GeneratedHandler")
    method = next(node for node in handler.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "list_comments")
    lines = source.splitlines(keepends=True)
    del lines[method.lineno - 1:method.end_lineno]
    mutated[handler_path] = "".join(lines)
    assert mutated[handler_path] != source

    validation = validate_generated_app_bundle(
        GeneratedAppValidationRequest(
            files=mutated,
            pages=_validation_pages(spec.plan, mutated),
            build_tasks=spec.plan.get("build_tasks", []),
            capability_packs=spec.plan.get("capability_packs", []),
        )
    )
    diagnostics = scan_functional_generated_app(mutated)

    assert validation.passed is False
    assert any(item.code == "MISSING_MODULE_ACTION" and "list_comments" in item.message for item in diagnostics)
