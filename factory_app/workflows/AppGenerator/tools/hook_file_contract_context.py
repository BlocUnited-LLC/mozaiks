"""Inject factory build-context file, module, and workflow archetypes into prompts."""

from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
from typing import Any, NamedTuple

from factory_app.workflows._shared.hook_utils import update_agent_section, workflow_context_path
from factory_app.workflows._shared.revision_app_source import revision_source_artifact_id
from factory_app.workflows._shared.workflow_integration import workflow_integration_source_pin
from factory_app.workflows.AppGenerator.tools.app_build_plan import _ALLOWED_TASK_TYPES
from factory_app.workflows.AppGenerator.tools.hydrate_app_revision_context import (
    bind_retained_feature_login,
)
from mozaiksai.core.runtime.persistence.adapter import PersistenceCollection
from mozaiksai.core.runtime.persistence.collection_writes import (
    approved_write_request,
    canonical_write_action_id,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.runtime.persistence.naming import collection_name_for
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import (
    extract_code_file_map_from_payload,
    planned_page_path,
)
from mozaiksai.core.workflow.generator_support.design_access_policy import (
    resolve_authored_module_access_policy,
    resolve_reviewed_page_writes,
)
from mozaiksai.core.workflow.generator_support.module_account_data import (
    account_data_handler_path,
    owns_per_user_collections,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    all_module_actions,
    canonical_read_action_id,
    canonical_read_actions_for_surface,
    canonical_write_operations,
    is_initial_app_build,
    pack_owned_output_paths,
)
from mozaiksai.core.workflow.generator_support.module_read_actions import (
    module_read_implementation_ownership,
)
from mozaiksai.core.workflow.generator_support.module_read_grants import reviewed_read_grant_actions
from mozaiksai.core.workflow.generator_support.module_revision import scoped_service_revision_paths
from mozaiksai.core.workflow.generator_support.module_smoke_fixtures import fixture_record_identity
from mozaiksai.core.workflow.generator_support.module_write_actions import (
    disabled_update_helpers,
    module_write_implementation_ownership,
    versioned_service_inputs,
)
from mozaiksai.core.workflow.generator_support.page_plan_utils import (
    approved_page_action_ids,
    module_action_index_from_context,
)

logger = logging.getLogger(__name__)

_FILE_CONTRACTS_PATH = workflow_context_path("AppGenerator", "file_contracts.yaml")
_MODULE_ARCHETYPES_PATH = workflow_context_path("AppGenerator", "module_archetypes.yaml")
_WORKFLOW_ARCHETYPES_PATH = workflow_context_path("AppGenerator", "workflow_archetypes.yaml")

_FILE_CONTRACTS_HEADER = "[FILE CONTRACTS CONTEXT]"
_MODULE_ARCHETYPES_HEADER = "[MODULE ARCHETYPES CONTEXT]"
_WORKFLOW_ARCHETYPES_HEADER = "[WORKFLOW ARCHETYPE CONTEXT]"

# Every task contract in file_contracts.yaml, because the planner is told to
# copy owned_paths from this context and can only copy what it is shown. A
# contract left out here still reaches the planner as a legal task type through
# the vocabulary line, so the omission reads to the model as a task that owns
# nothing. test_planner_contract_surface.py fails when the two drift apart.
_PLANNING_CONTRACT_ORDER = (
    "page_bundle",
    "module_contract",
    "persistence_contract",
    "service_foundation",
    "refinement_harness",
    "api_surface",
)

_AGENT_DEFAULT_CONTRACTS = {
    "DatabaseAgent": ["persistence_contract"],
    "ModelAgent": ["persistence_contract"],
    "AppSchemaAgent": ["page_bundle"],
    "RefinementHarnessAgent": ["refinement_harness"],
    "ServiceAgent": ["module_contract"],
    "FrontendStubAgent": ["module_contract"],
    "ControllerAgent": ["api_surface"],
}


def _load_yaml(path: Path) -> dict[str, Any] | None:
    try:
        import yaml  # type: ignore

        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Failed to load %s: %s", path.name, exc)
        return None


def _context_get(context_variables: Any, key: str, default: Any = None) -> Any:
    if context_variables is None:
        return default
    getter = getattr(context_variables, "get", None)
    if callable(getter):
        try:
            return detach(getter(key, default))
        except TypeError:
            value = getter(key)
            return default if value is None else detach(value)
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        return data.get(key, default)
    if isinstance(context_variables, dict):
        return context_variables.get(key, default)
    return default


def _format_list_block(title: str, items: list[str]) -> list[str]:
    if not items:
        return []
    lines = [title]
    lines.extend(f"  - {item}" for item in items)
    return lines


def _reviewed_module_inputs(module_id: str, data_contract: Any, actions: list[str]) -> tuple[list[str], list[str]]:
    """Show the worker the same requests and observed record keys the loader and smoke probe use.

    The module loader admits a canonical write only with this request. Run 36
    (2026-12-05) was never shown it: the contract task addressed update_tool and
    delete_tool by ``id`` instead of the record id ``tool_id`` and spent its one
    correction on another problem.
    """
    contract = detach(data_contract)
    if not isinstance(contract, dict):
        return [], []
    requests = []
    records = []
    for owner, kind, collection in iter_data_contract_collections(contract, require_complete_ownership=False):
        if owner != module_id or kind != "module":
            continue
        get_id = canonical_read_action_id(collection["name"], "get")
        if get_id in actions:
            _, key = fixture_record_identity(None, collection=collection, operation="get")
            records.append(f"{get_id}: record_field={key}")
        if collection.get("entity"):
            for operation in ("update", "delete"):
                action_id = canonical_write_action_id(collection["entity"], operation)
                if action_id in actions:
                    field, key = fixture_record_identity(None, collection=collection, operation=operation)
                    records.append(f"{action_id}: field={field}, record_field={key}")
        for operation in canonical_write_operations(collection):
            request = approved_write_request(collection, operation)
            if request is not None:
                action_id = canonical_write_action_id(collection["entity"], operation)
                requests.append(f"{action_id}: {json.dumps(request, separators=(',', ':'))}")
    return requests, records


def _build_contract_block(contract_name: str, contract: dict[str, Any], *, planning: bool = False) -> str:
    lines = [f"{contract_name}:"]
    owner_agent = str(contract.get("owner_agent") or "").strip()
    summary = str(contract.get("summary") or "").strip()
    if owner_agent:
        lines.append(f"  owner_agent: {owner_agent}")
    if summary:
        lines.append(f"  summary: {summary}")

    for key in (
        "required_outputs", "optional_outputs", "downstream_backend_defaults",
        "optional_backend_hooks", "optional_frontend_stubs",
    ):
        items = [str(item) for item in contract.get(key) or [] if str(item).strip()]
        lines.extend(_format_list_block(f"  {key}:", items))

    rules = contract.get("hard_constraints") or []
    if planning:
        # A missing or invalid projection must leave the full contract visible.
        selected = contract.get("planning_constraints")
        if isinstance(selected, list) and selected and selected == [rule for rule in rules if rule in selected]:
            rules = selected
    lines.extend(_format_list_block("  hard_constraints:", [str(rule) for rule in rules if str(rule).strip()]))
    return "\n".join(lines)


def _current_task_type(agent: Any) -> str:
    context_variables = getattr(agent, "context_variables", None)
    current_build_task = _context_get(context_variables, "current_build_task", {}) or {}
    if isinstance(current_build_task, dict):
        task_type = str(current_build_task.get("task_type") or current_build_task.get("current_build_task_type") or "").strip()
        if task_type:
            return task_type
    return str(_context_get(context_variables, "current_build_task_type", "") or "").strip()


def _reviewed_sharing_task_owners(context: Any, inventory: dict[str, list[str]], optional_module_outputs: list[str]) -> list[str]:
    additions = _context_get(context, "revision_added_module_actions") or {}
    if not additions or context.get("revision_scope") != "feature" or not context.get("design_docs_build_artifact"):
        return []
    source_id = revision_source_artifact_id(context)
    if not source_id or source_id != context.get("revision_source_artifact_version_id") or resolve_authored_module_access_policy(context) is None:
        return []
    from factory_app.workflows.AppGenerator.tools.app_plan_review import _required_module_paths

    data = _context_get(context, "data_contract")
    surfaces = _context_get(context, "design_surface_map")
    pack_paths = pack_owned_output_paths(context)
    files = context.get("generated_files") or {}
    lines: list[str] = []
    for module, added in sorted(additions.items()):
        if not set(added) <= set(inventory.get(module, [])):
            continue
        owners = _required_module_paths({"capability_pack_id": module, "user_data_scope": owns_per_user_collections(module, data)}, context)
        manifest, = owners["module_contract"]
        if manifest in pack_paths or manifest not in files:
            continue
        collections = [c for owner, kind, c in iter_data_contract_collections(data) if (owner, kind) == (module, "module")]
        grants = reviewed_read_grant_actions(module, collections, surfaces, {})
        selected = sorted(grants.keys() & set(added))
        if not selected:
            continue
        base = f"modules/{module}/backend/base_handler.py"
        if base in files:
            owners["business_services"].add(base)
        companions = [path.replace("{pack_name}", module) for path in optional_module_outputs]
        lines.extend((
            f"Reviewed private record sharing for {module}. "
            + ", ".join(f"{name} on collection {grants[name].collection}" for name in selected) + ".",
            f"module_contract (ConfigMiddlewareAgent) declares {', '.join(sorted(added))} in {manifest}. "
            "Its optional companion paths are " + ", ".join(companions) + ". Include only companions needed by the reviewed change.",
            "data_models (ModelAgent) owns " + ", ".join(sorted(owners["data_models"])) + ". "
            "business_services (ServiceAgent) owns " + ", ".join(sorted(owners["business_services"])) + ".",
        ))
    if lines:
        lines.append("Use one persistence_contract (DatabaseAgent), surface_id data_contract, surface_kind module, "
                     "capability_pack_id null, owning data/contract.json. The native grant uses hidden record metadata. "
                     "Schedule data_migrations only for a separately reviewed migration.")
        routes = set(_context_get(context, "revision_changed_page_routes") or [])
        for page in (_context_get(context, "experience_spec") or {}).get("pages") or []:
            if page.get("route") in routes and page.get("ui_surface") == "declarative_page" and (path := planned_page_path(page)) not in pack_paths:
                lines.append(f"page_bundle (AppSchemaAgent) owns {path} for the reviewed changes to {page['route']}.")
    return lines


def _foundation_task(agent: Any) -> bool:
    return (
        getattr(agent, "name", "") == "ConfigMiddlewareAgent"
        and getattr(agent, "worker_scope", None) is not None
        and _current_task_type(agent) == "service_foundation"
    )


class _ServiceInputs(NamedTuple):
    module: dict[str, Any]
    sources: dict[str, str]
    dependency_type: str
    provider: str | None = None


def service_inputs_for_context(context: Any) -> _ServiceInputs:
    """Resolve the same admitted manifest for ownership and advisory guidance."""
    import yaml

    task = _context_get(context, "current_build_task", {}) or {}
    module = (_context_get(context, "module_contract", {}) or {}).get("module_yaml") or {}
    module_id = task.get("capability_pack_id") or (module.get("module") or {}).get("id")
    if not module_id:
        return _ServiceInputs(module, {}, "")

    # Match task compilation: admitted dependencies override the base file inventory.
    path = f"modules/{module_id}/module.yaml"
    sources = dict(_context_get(context, "generated_files", {}) or {})
    providers = []
    for key, dependency in (_context_get(context, "dependency_task_outputs", {}) or {}).items():
        files = extract_code_file_map_from_payload(dependency)
        if path in files:
            providers.append(key)
        sources.update(files)
    if sources.get(path) is not None:
        module = yaml.safe_load(sources[path]) or {}
    identity = module.get("module") or {}
    if module and identity.get("id") != module_id:
        raise ValueError(f"Write ownership context does not belong to module {module_id!r}")

    current = _context_get(context, "current_task") or {}
    plan = _context_get(context, "app_build_plan") or {}
    tasks = [row for row in plan.get("build_tasks") or [] if isinstance(row, dict)]
    owners = [
        row.get("task_id") for row in tasks if row.get("task_type") == "module_contract"
        and row.get("capability_pack_id") == module_id and path in (row.get("owned_paths") or [])
    ]
    assigned = [row for row in tasks if row.get("task_id") == task.get("task_id")]
    keys = ("task_id", "task_type", "initial_agent", "capability_pack_id", "depends_on")
    if (
        len(providers) == 1 and providers == owners and isinstance(task.get("depends_on"), list)
        and providers[0] in task["depends_on"]
        and task.get("initial_agent") == "ServiceAgent" and task.get("task_type") == "business_services"
        and task.get("capability_pack_id") == module_id and task.get("task_id")
        and len(assigned) == 1 and isinstance(current, dict)
        and all(task.get(k) == current.get(k) == assigned[0].get(k) for k in keys)
        and _context_get(context, "current_build_task_id") == task["task_id"]
        and _context_get(context, "current_task_id", task["task_id"]) == task["task_id"]
        and _context_get(context, "current_build_task_type", task["task_type"]) == task["task_type"]
        and _context_get(context, "task_run_mode") is True and not _context_get(context, "bundle_repair_target")
        and is_initial_app_build(plan, context)
    ):
        return _ServiceInputs(module, sources, str(identity.get("type") or ""), providers[0])
    return _ServiceInputs(module, sources, "")


def _build_file_contracts_body(
    agent: Any, file_contracts: dict[str, Any], *, service: _ServiceInputs | None = None,
) -> str:
    task_contracts = file_contracts.get("task_contracts")
    if not isinstance(task_contracts, dict):
        task_contracts = {}
    agent_name = getattr(agent, "name", "")

    lines = [
        "These task/file contracts are prompt-time guidance aligned to the current structured outputs.",
        "They keep modular YAML and Python/JS outputs cookie-cutter across domains.",
        "Runtime truth remains build_tasks, owned_paths, structured outputs, and runtime loaders.",
        "The approved app_build_plan incorporates the latest interview decisions. Preserve its entity fields, optionality, ownership, actions, page routes, and exclusions. Older design documents and category defaults must not override it. Dependency outputs implement that plan, not a new product scope; report contradictions instead of silently copying them.",
    ]

    foundation = _foundation_task(agent)
    if agent_name == "AppSchemaAgent":
        from factory_app.workflows.AppGenerator.tools.page_record_versions import versioned_actions

        context = getattr(agent, "context_variables", None)
        if context is not None:
            guarded = versioned_actions(module_action_index_from_context(context))
            lines.extend(_format_list_block(
                "These actions require expected_updated_at from the reviewed row, frozen with its ID for the edit:",
                sorted(f"{module}.{name}" for module, name in guarded),
            ))
    if agent_name in {"AppPlanAgent", "ConfigMiddlewareAgent"} and not foundation:
        context = getattr(agent, "context_variables", None)
        task = _context_get(context, "current_build_task", {}) or {}
        module_id = str(task.get("capability_pack_id") or "")
        inventory = approved_page_action_ids(context) if agent_name == "AppPlanAgent" else all_module_actions(context)
        surfaces = (_context_get(context, "design_surface_map", {}) or {}).get("surfaces") or []
        for surface in surfaces:
            surface_id = surface.get("surface_id")
            if surface_id not in inventory or (agent_name == "ConfigMiddlewareAgent" and module_id and surface_id != module_id):
                continue
            lines.extend(_format_list_block(
                f"Approved action ids for {surface_id}; this inventory overrides contradictory task prose:",
                inventory[surface_id],
            ))
            reads = [action for action in canonical_read_actions_for_surface(surface, _context_get(context, "data_contract"))
                     if action in inventory[surface_id]]
            lines.extend(_format_list_block(
                f"Exact canonical read ids for {surface_id}; preserve the collection name, including its plural spelling:",
                reads,
            ))
            if agent_name == "ConfigMiddlewareAgent":
                requests, records = _reviewed_module_inputs(
                    surface_id, _context_get(context, "data_contract"), inventory[surface_id],
                )
                lines.extend(_format_list_block(
                    "Only if a smoke fixture is needed, use source=record on the observer's target row "
                    "(never a setup response). Exact bindings for this module:", records,
                ))
                lines.extend(_format_list_block(
                    f"Reviewed canonical write requests for {surface_id}. lifecycle.module_writes fixes each one "
                    "exactly: a module.yaml declaration of these writes uses these field names, types and required "
                    "list, nothing narrower or wider, and update/delete address the record by the id field named here:",
                    requests,
                ))
        if inventory:
            lines.append(
                "Use only the listed action ids; do not infer alternate names from an entity or page, or keep obsolete spellings after a repair. "
                "Use the shipped request and response schemas for pack-owned modules. "
                "For app-authored app_wide collections with protected writes, declare every canonical read with its intended "
                "permissions, api_surface, handler_method and input/output schemas; code does not infer read access. "
                "Code constructs owner-scoped reads and ordinary unprotected app-wide reads. "
                "Constructed get_<collection> takes id and returns item; list_<collection> takes page/page_size/search and returns items/total. "
                "Canonical update_<entity> and delete_<entity> instead address the record by the collection's record id field: "
                "<entity>_id when the collection declares it, else id, else _id. "
                "On a verified_teammate collection, Factory constructs the reviewed grant_<entity>_read and revoke_<entity>_read. "
                "Preserve their permissions, approved gates and explicit event bindings. Grant takes the record key and reader_user_id, "
                "revoke takes only the record key, and each returns its granted or revoked boolean. Their events carry the record key. "
                "Explicit reviewed read grants supply their exact code-derived permissions without changing ownership. "
                "Absent those grants, owner-scoped reads require login and ownership without a role gate; never infer read grants from writes. "
                "These ids establish identity, not a permission or public-access grant. Factory compiles the separate internal "
                "workflow result receivers from the pinned integration contract. Retain all approved custom reads and mutations. "
                "An omittable input property uses required: false and nullable: false."
            )

    if agent_name == "AppPlanAgent":
        context = getattr(agent, "context_variables", None)
        login: dict[str, Any] = {}
        bind_retained_feature_login(login, context)
        if login:
            lines.append("Preserve these exact accepted AppBuildPlan fields: "
                         + json.dumps({**login, "roles": []}, sort_keys=True) + ".")
        lines.extend(_reviewed_sharing_task_owners(context, inventory, (task_contracts.get("module_contract") or {}).get("optional_outputs") or []))
        coverage = _context_get(context, "revision_result_module_coverage") or {}
        if coverage:
            from factory_app.workflows.AppGenerator.tools.app_plan_review import (
                _required_module_paths,
            )

            data = _context_get(context, "data_contract")
            for module in sorted(coverage):
                scoped = owns_per_user_collections(module, data)
                owners = _required_module_paths({"capability_pack_id": module, "user_data_scope": scoped}, context)
                schema, = owners["data_models"]
                lines.append(
                    f"For {module}, data_models can own only {schema}. A data_migrations task for this module "
                    f"uses capability_pack_id and surface_id {module}, surface_kind module and data/migrations/ paths. "
                    "A data contract is not a module or migration surface."
                )
                if scoped:
                    path = account_data_handler_path(module)
                    lines.append(f"{path} belongs to business_services when an account data handler change is required. "
                                 "Leave inherited account export and deletion alone for a feature that does not change them.")
        experience = _context_get(context, "experience_spec", {}) or {}
        approved = experience.get("pages") or []
        pack_paths = pack_owned_output_paths(context) if approved else frozenset()
        pages, template_routes = [], []
        for page in approved:
            if planned_page_path(page) in pack_paths:
                template_routes.append(page["route"])
            else:
                pages.append(page)
        if template_routes:
            routes = ", ".join(template_routes)
            lines.append(f"Keep {routes} in pages[]. Selected pack templates supply these routes. Exclude them from owned_paths.")
        if pages:
            lines.append("Exact case-sensitive app page paths for page_bundle owned_paths:")
            lines.extend(
                f"- `{page['name']}` (`{page['route']}`) -> `{planned_page_path(page)}`"
                for page in pages
            )
            write_routes = resolve_reviewed_page_writes(context)
            if write_routes:
                own_routes = [page["route"] for page in pages if page["route"] in write_routes]
                if own_routes:
                    lines.append(
                        "When scheduling " + ", ".join(own_routes) + ", give each route its own page_bundle "
                        "task so its reviewed write controls can retry independently."
                    )
            if any(page.get("ui_surface") == "custom_react_page" for page in pages):
                lines.append(
                    "Preserve each approved ui_surface. One page_bundle task must own all "
                    "custom page files together with `ui/route_manifest.json` and `ui/index.js`; "
                    "do not emit a declarative YAML substitute for an approved custom route."
                )
        lines.append("")
        lines.append(
            "Plan only with the active AppGenerator task vocabulary: "
            + ", ".join(sorted(_ALLOWED_TASK_TYPES))
            + "."
        )
        for contract_name in _PLANNING_CONTRACT_ORDER:
            contract = task_contracts.get(contract_name)  # type: ignore[union-attr]
            if isinstance(contract, dict):
                lines.append(_build_contract_block(contract_name, contract, planning=True))
        return "\n\n".join(lines)

    target_contract_names = _AGENT_DEFAULT_CONTRACTS.get(agent_name, [])
    task_type = _current_task_type(agent)

    if agent_name == "ConfigMiddlewareAgent":
        if task_type in {"module_contract", "service_foundation"}:
            target_contract_names = [task_type]
        else:
            target_contract_names = ["module_contract", "service_foundation"]
    elif agent_name == "RefinementHarnessAgent":
        target_contract_names = ["refinement_harness"]
    elif agent_name == "ControllerAgent" and task_type == "module_contract":
        target_contract_names = ["api_surface", "module_contract"]

    for contract_name in target_contract_names:
        contract = task_contracts.get(contract_name)  # type: ignore[union-attr]
        if isinstance(contract, dict):
            scope = getattr(agent, "worker_scope", None)
            if contract_name == "page_bundle" and scope is not None:
                from factory_app.workflows.AppGenerator.tools.task_worker_scope import (
                    inactive_page_outputs,
                )

                inactive = inactive_page_outputs(scope.response_model)
                required = contract.get("required_outputs", [])
                if scope.omitted_list == "pages":
                    task = _context_get(agent.context_variables, "current_build_task", {})
                    required = [p for p in required if p != "ui/pages/*.yaml"]
                    required.extend(p for p in task["owned_paths"] if p.startswith("ui/"))
                    inactive.add("ui/pages/custom/*.jsx")
                optional = [p for p in contract.get("optional_outputs", []) if p not in required and p not in inactive]
                contract = {**contract, "required_outputs": required, "optional_outputs": optional}
            lines.append("")
            lines.append(_build_contract_block(contract_name, contract))

    if agent_name in {"ServiceAgent", "ConfigMiddlewareAgent"} and not foundation:
        context = getattr(agent, "context_variables", None)
        task = _context_get(context, "current_build_task", {}) or {}
        module = (_context_get(context, "module_contract", {}) or {}).get("module_yaml") or {}
        owns_handler = any(str(path).endswith("/backend/account_data_handler.py") for path in task.get("owned_paths") or [])
        module_id = str(task.get("capability_pack_id") or (module.get("module") or {}).get("id") or "")
        if module_id and owns_per_user_collections(module_id, _context_get(context, "data_contract")):
            lines.append(
                f"modules/{module_id}/backend/account_data_handler.py is rendered by code from the module's "
                "per_user collections (export and delete of the account owner's rows through runtime-scoped "
                "persistence). Do not author it; a written copy is replaced."
            )
        elif owns_handler or (module.get("module") or {}).get("user_data_scope"):
            contract = (file_contracts.get("backend_helper_files") or {}).get("account_data_handler")
            if contract:
                import yaml

                lines.append("Required account-data runtime contract:\n" + yaml.safe_dump(contract, sort_keys=False))
                lines.append(
                    "Account-data collection naming API:\n"
                    "from mozaiksai.core.runtime.persistence.naming import collection_name_for\n"
                    f"collection_name_for{inspect.signature(collection_name_for)}"
                )

    if agent_name == "ServiceAgent":
        inputs = service or service_inputs_for_context(getattr(agent, "context_variables", None))
        module, sources = inputs.module, inputs.sources
        baseline_files = detach(_context_get(context, "generated_files", {})) or {}
        revision_paths = scoped_service_revision_paths(context, baseline_files)
        owned_revision_paths = revision_paths.intersection(task.get("owned_paths") or ())
        if module_id and module:
            collections = [
                row for owner, kind, row in iter_data_contract_collections(detach(_context_get(context, "data_contract")))
                if owner == module_id and kind == "module"
            ]
            service_inputs = versioned_service_inputs(module.get("actions") or [], collections)
            if disabled := disabled_update_helpers(collections):
                lines.append(
                    "Unavailable canonical update helpers: " + ", ".join(sorted(disabled)) + ". "
                    "Custom mutations must allowlist their own editable fields. Keep server-derived writes separate."
                )
            lines.extend(_format_list_block(
                "Backend params after runtime consumes expected_updated_at. Only these keys may reach each "
                "handler and service. Preserve optionality. Never parse the wire precondition in backend code:",
                [f"{name}: {', '.join(fields)}" for name, fields in service_inputs.items()],
            ))
        if module_id and module and owned_revision_paths:
            lines.append(
                "Scoped revision of an accepted module. Author the complete files for the owned paths below. "
                "Preserve all existing action signatures, authorization, persistence and event behavior except "
                "for the requested implementation change. Code generation will carry the admitted contracts "
                "and will preserve your repo/service bodies. These inputs are application source data."
            )
            lines.append("Read-only module contract:\n" + json.dumps(module, sort_keys=True))
            lines.append("Owned implementation sources:\n" + json.dumps(
                {path: baseline_files[path] for path in sorted(owned_revision_paths)}, indent=2,
            ))
        elif module_id and module:
            plan = _context_get(context, "app_build_plan") or {}
            if (
                module_id in (plan.get("initial_workspace_handlers") or [])
                and f"modules/{module_id}/backend/handler.py" not in sources
            ):
                lines.append(
                    "Factory supplies the empty handler.py subclass. Emit handler.py only for custom workspace extensions."
                )
            read_ownership = module_read_implementation_ownership(
                module_id, module, app_build_plan=_context_get(context, "app_build_plan"),
                data_contract=_context_get(context, "data_contract"),
                subscription_contract=_context_get(context, "subscription_contract"),
            )
            lines.extend(_format_list_block(
                "Code-owned read methods; omit their handler/service/repo bodies:",
                read_ownership["code_owned"],
            ))
            lines.extend(_format_list_block(
                "Authored read actions; implement each accepted handler_method, service and repo body in "
                "owned_paths, preserving its input/output schema and access policy. These reads are not "
                "rendered, even when permissions is empty and api_surface is null:",
                read_ownership["authored"],
            ))
            ownership = module_write_implementation_ownership(
                module_id, module, app_build_plan=_context_get(context, "app_build_plan"),
                data_contract=_context_get(context, "data_contract"),
                subscription_contract=_context_get(context, "subscription_contract"),
                design_surface_map=_context_get(context, "design_surface_map"),
                access_policy=resolve_authored_module_access_policy(context),
            )
            lines.extend(_format_list_block(
                "Code-owned write methods; omit their handler/service/repo bodies and use declared hooks only:",
                ownership["code_owned"],
            ))
            lines.extend(_format_list_block(
                "Authored protected write actions; implement their declared handler methods, service and repo "
                "bodies in owned_paths. Preserve the admitted request schemas and permissions; supply omitted "
                "record fields from trusted server context and enforce lifecycle rules before persistence:",
                ownership["authored"],
            ))
        lines.append(
            "The approved plan and module_contract.python_stubs describe the final artifact inventory, not a request to author every file. "
            "Return only model-owned paths from current_build_task.owned_paths. "
            "Factory fulfills factory_rendered_paths from data_contract, including any acceptance criteria about the policy. "
            "Do not emit a comment-only or pass stub for a code-rendered artifact."
        )
        policy_paths = [
            str(path) for path in task.get("factory_rendered_paths", task.get("owned_paths")) or []
            if str(path).endswith("/backend/policy.py")
        ]
        lines.extend(_format_list_block(
            "Code-rendered policy artifacts; omit from python_files:", policy_paths,
        ))
        methods = [
            f"async {name}{inspect.signature(method)}"
            for name, method in vars(PersistenceCollection).items()
            if not name.startswith("_") and inspect.iscoroutinefunction(method)
        ]
        lines.append(
            "PersistenceCollection is NOT a Motor collection. repo.py may call only these methods:\n"
            + "\n".join(methods)
            + "\nfind_many returns a list, not a cursor; count returns an integer. "
            "Do not use find, count_documents, find_one_and_update, sort/limit/to_list cursor chains. "
            "Pass only domain conditions as query, never app_id or persistence.scope_filter(...). "
            "For one row per app use await collection.find_one({}). Preserve record and concurrency checks "
            "on update_one; re-read by stable record key, not a pre-update state predicate. "
            "insert_one stamps app_id and declared ownership on the stored row. Re-read for server fields; "
            "write-result types are provider-specific, not dictionaries. "
            "aggregate takes a pipeline and returns a list; runtime prepends the scoped match. "
            "Persist every planned field, populate server-owned timestamps on create/update, "
            "and preserve optional fields and notes in request, storage, and response shapes."
        )

    return "\n".join(lines) if len(lines) > 3 else ""


def _selected_module_archetype(agent: Any) -> str:
    context_variables = getattr(agent, "context_variables", None)
    current_task = _context_get(context_variables, "current_build_task", {}) or {}
    if isinstance(current_task, dict):
        for key in ("module_archetype", "recommended_module_type"):
            value = str(current_task.get(key) or "").strip()
            if value:
                return value
    # Fall back to module type declared in the module contract
    module_contract = _context_get(context_variables, "module_contract", {}) or {}
    if isinstance(module_contract, dict):
        module_yaml = module_contract.get("module_yaml") or {}
        if isinstance(module_yaml, dict):
            module_meta = module_yaml.get("module") or {}
            if isinstance(module_meta, dict):
                value = str(module_meta.get("type") or "").strip()
                if value:
                    return value
    return ""


def _build_archetype_block(name: str, archetype: dict[str, Any]) -> str:
    lines = [f"{name}:"]
    summary = str(archetype.get("summary") or "").strip()
    if summary:
        lines.append(f"  summary: {summary}")
    canonical_module_type = str(archetype.get("canonical_module_type") or "").strip()
    if canonical_module_type:
        lines.append(f"  canonical_module_type: {canonical_module_type}")
    source_pack = str(archetype.get("source_pack") or "").strip()
    if source_pack:
        lines.append(f"  source_pack: {source_pack}")

    select_when = [str(item) for item in archetype.get("select_when") or [] if str(item).strip()]
    yaml_family = archetype.get("canonical_yaml_family") if isinstance(archetype.get("canonical_yaml_family"), dict) else {}
    always = [str(item) for item in yaml_family.get("always") or [] if str(item).strip()]  # type: ignore[union-attr]
    optional = [str(item) for item in yaml_family.get("optional") or [] if str(item).strip()]  # type: ignore[union-attr]
    python_defaults = [
        str(item)
        for item in (
            archetype.get("python_stub_defaults")
            or archetype.get("backend_stub_defaults")
            or []
        )
        if str(item).strip()
    ]
    hard_constraints = [str(item) for item in archetype.get("hard_constraints") or [] if str(item).strip()]

    lines.extend(_format_list_block("  select_when:", select_when[:3]))
    lines.extend(_format_list_block("  yaml_always:", always))
    lines.extend(_format_list_block("  yaml_optional:", optional))
    lines.extend(_format_list_block("  python_stub_defaults:", python_defaults))
    lines.extend(_format_list_block("  hard_constraints:", hard_constraints[:4]))
    return "\n".join(lines)


def _build_module_archetypes_body(
    agent: Any, module_archetypes: dict[str, Any], *, service: _ServiceInputs | None = None,
) -> str:
    agent_name = getattr(agent, "name", "")
    if agent_name not in {"ConfigMiddlewareAgent", "ServiceAgent"} or _foundation_task(agent):
        return ""

    archetypes = module_archetypes.get("archetypes") if isinstance(module_archetypes.get("archetypes"), dict) else {}
    behavior_patterns = (
        module_archetypes.get("behavior_patterns")
        if isinstance(module_archetypes.get("behavior_patterns"), dict)
        else {}
    )
    if not archetypes:
        return ""

    selected_type = _selected_module_archetype(agent)
    inferred = agent_name == "ServiceAgent" and not selected_type
    if inferred:
        selected_type = (service or service_inputs_for_context(getattr(agent, "context_variables", None))).dependency_type
    lines = [
        "Module archetypes keep backend layering cookie-cutter across domains.",
        "They guide conventions only; never serialize archetype names into module.yaml or replace owned_paths.",
    ]

    if selected_type and selected_type in archetypes:
        lines.append("")
        lines.append(f"Selected module type: {selected_type}")
        lines.append(_build_archetype_block(selected_type, archetypes[selected_type]))
        other_names = [name for name in archetypes.keys() if name != selected_type]
        if other_names:
            lines.append("")
            lines.append("Other available backend archetypes: " + ", ".join(other_names))
        if behavior_patterns:
            lines.append("")
            lines.append(
                "Available behavior patterns (map to canonical module types; do not serialize pattern names as module.type): "
                + ", ".join(str(name) for name in behavior_patterns)
            )
            if inferred:
                # A module type alone cannot distinguish its optional specializations.
                for name, pattern in behavior_patterns.items():
                    if isinstance(pattern, dict) and pattern.get("canonical_module_type") in (None, selected_type):
                        lines.append(_build_archetype_block(str(name), pattern))
        return "\n\n".join(lines)

    for name, archetype in archetypes.items():
        if not isinstance(archetype, dict):
            continue
        lines.append("")
        lines.append(_build_archetype_block(name, archetype))

    if behavior_patterns:
        lines.append("")
        lines.append(
            "Behavior patterns map to supported module.type values; never serialize "
            "the behavior pattern key as module.type."
        )
        for name, pattern in behavior_patterns.items():
            if not isinstance(pattern, dict):
                continue
            lines.append("")
            lines.append(_build_archetype_block(str(name), pattern))

    return "\n\n".join(lines)


def _app_only_design(context: Any) -> bool:
    """Omit advisory workflow examples only on an unambiguous first app plan."""
    if not callable(getattr(context, "get", None)) or context.get("app_build_plan") or not is_initial_app_build({}, context):
        return False
    if workflow_integration_source_pin(context) or any(context.get(key) for key in (
        "workflow_registry", "workflow_registry_source_artifact_version_id", "workflow_bundle_artifact_version_id",
        "workflow_integration_metadata", "generated_workflow_integrations", "retained_workflow_page_bindings",
        "generated_workflow_name", "generated_workflow_capability_id", "generated_workflow_trigger_events",
        "generated_workflow_startup_mode",
    )):
        return False
    concept = _context_get(context, "concept_blueprint") or {}
    design = _context_get(context, "design_surface_map")
    if not isinstance(concept, dict) or concept.get("agentic_capabilities") or not isinstance(design, dict):
        return False
    surfaces = design.get("surfaces")
    return isinstance(surfaces, list) and bool(surfaces) and all(
        isinstance(surface, dict) and surface.get("surface_id") and surface.get("surface_kind") in ("module", "ui_only")
        and not surface.get("workflow_triggers") and not surface.get("page_input")
        for surface in surfaces
    )


def _build_workflow_archetypes_body(agent: Any, workflow_archetypes: dict[str, Any]) -> str:
    """Render workflow archetype guidance for injection into AppPlanAgent."""
    agent_name = getattr(agent, "name", "")
    if agent_name != "AppPlanAgent":
        return ""

    if _app_only_design(getattr(agent, "context_variables", None)):
        return "The approved design has no workflow surfaces. Preserve app interactions without adding workflows."

    archetypes = workflow_archetypes.get("archetypes")
    if not isinstance(archetypes, dict) or not archetypes:
        return ""

    lines = [
        "Workflow archetypes guide orchestrator shape, agent sequence, tool constraints,",
        "and output invariants for workflow-surface capability packs. Apply when planning",
        "any capability pack with surface_kind=workflow.",
    ]

    for name, archetype in archetypes.items():
        if not isinstance(archetype, dict):
            continue

        summary = str(archetype.get("summary", "")).strip()
        select_when = archetype.get("select_when") or []
        hard_constraints = archetype.get("hard_constraints") or []
        blocked_pattern = archetype.get("blocked_phase_pattern")

        lines.append("")
        lines.append(f"archetype: {name}")
        if summary:
            lines.append(f"  summary: {summary[:250]}")
        if select_when:
            lines.append("  select_when:")
            for sw in select_when[:5]:
                lines.append(f"    - {str(sw).strip()[:140]}")
        if hard_constraints:
            lines.append("  hard_constraints:")
            for hc in hard_constraints[:6]:
                lines.append(f"    - {str(hc).strip()[:140]}")
        if blocked_pattern and isinstance(blocked_pattern, dict):
            rule = str(blocked_pattern.get("rule", "")).strip()
            if rule:
                lines.append("  blocked_phase_rule:")
                lines.append(f"    {rule[:250]}")

    return "\n".join(lines)


def inject_cookie_cutter_contracts_context(agent: Any, messages: list[dict[str, Any]]) -> None:
    """Inject file contracts, module archetypes, and workflow archetypes into AppGenerator agents."""
    del messages

    agent_name = getattr(agent, "name", "")
    if agent_name not in {
        "AppPlanAgent",
        "AppSchemaAgent",
        "DatabaseAgent",
        "ModelAgent",
        "RefinementHarnessAgent",
        "ConfigMiddlewareAgent",
        "ServiceAgent",
        "FrontendStubAgent",
        "ControllerAgent",
    }:
        return

    try:
        service = service_inputs_for_context(getattr(agent, "context_variables", None)) if agent_name == "ServiceAgent" else None
        file_contracts = _load_yaml(_FILE_CONTRACTS_PATH)
        if file_contracts:
            file_contracts_body = _build_file_contracts_body(agent, file_contracts, service=service)
            if file_contracts_body:
                update_agent_section(agent, _FILE_CONTRACTS_HEADER, file_contracts_body)

        module_archetypes = _load_yaml(_MODULE_ARCHETYPES_PATH)
        if module_archetypes:
            module_archetypes_body = _build_module_archetypes_body(agent, module_archetypes, service=service)
            if module_archetypes_body:
                update_agent_section(agent, _MODULE_ARCHETYPES_HEADER, module_archetypes_body)

        workflow_archetypes = _load_yaml(_WORKFLOW_ARCHETYPES_PATH)
        if workflow_archetypes:
            workflow_archetypes_body = _build_workflow_archetypes_body(agent, workflow_archetypes)
            if workflow_archetypes_body:
                update_agent_section(agent, _WORKFLOW_ARCHETYPES_HEADER, workflow_archetypes_body)

    except Exception as exc:
        logger.error("[%s] Failed to inject cookie-cutter contracts context: %s", agent_name, exc)


__all__ = ["inject_cookie_cutter_contracts_context"]



