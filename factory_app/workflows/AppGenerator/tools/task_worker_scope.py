"""Project a single assigned AppGenerator job from the registered worker contract."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.execution.middleware import TaskWorkerScope
from mozaiksai.core.workflow.generator_support.code_files import (
    APP_SCHEMA_JSON_OUTPUTS,
    planned_page_path,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    SHARED_UI_OUTPUT_PATHS,
    is_initial_app_build,
    pack_owned_output_paths,
)
from mozaiksai.core.workflow.outputs.structured import task_response_model

from .app_backend_admin_contract import APP_SERVICE_ADMIN_PATHS


def _assigned_mode(agent_name: str, task: dict[str, Any]) -> str | None:
    if (task.get("initial_agent") != agent_name
            or task.get("current_build_task_id", task.get("task_id")) != task.get("task_id")
            or task.get("current_build_task_type", task.get("task_type")) != task.get("task_type")):
        return None
    pack = task.get("capability_pack_id")
    if pack is not None and (not isinstance(pack, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", pack)):
        return None
    paths = task.get("owned_paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return None
    owned = set(paths)
    kind = task.get("task_type")
    if agent_name == "ConfigMiddlewareAgent":
        if kind == "module_contract" and pack and all(p.startswith(f"modules/{pack}/") for p in owned):
            return "module_contract_bundle"
        if (kind == "service_foundation" and not pack and owned.isdisjoint(APP_SERVICE_ADMIN_PATHS)
                and all(p.startswith("services/") or p == "security/secrets.yaml" for p in owned)):
            return "service_foundation"
    if agent_name == "ControllerAgent" and kind == "api_surface":
        managed = task.get("surface_kind") == "external_integration"
        if not pack and not managed and owned == APP_SERVICE_ADMIN_PATHS:
            return "app_backend_admin_surface"
        target = f"services/integrations/{pack}_client.py" if managed else f"modules/{pack}/backend/api.py"
        if pack and owned == {target}:
            return "module_api_adapter"
    return None


_INACTIVE_FIELD = {
    "service_foundation": "module_contract",
    "module_contract_bundle": "service_foundation_bundle",
    "module_api_adapter": "app_backend_admin_config",
    "app_backend_admin_surface": None,
}
_SECTION_OWNERS = {*_INACTIVE_FIELD, "full", "repair", "managed_client", "module_route"}
_PAGE_NULLS = ("manifest", "journeys", "custom_route_bundle")
_PAGE_JSON_PATHS = {"manifest": "app.json", **APP_SCHEMA_JSON_OUTPUTS}
_ASSIGNMENT_KEYS = ("task_id", "task_type", "initial_agent", "owned_paths", "capability_pack_id", "surface_kind")


def inactive_page_outputs(model: type[BaseModel]) -> set[str]:
    """Keep the file catalog in sync with the worker's null-only fields."""
    inactive = {key for key, field in model.model_fields.items() if field.annotation is type(None)}
    paths = {path for key, path in _PAGE_JSON_PATHS.items() if key in inactive}
    if "manifest" in inactive:
        paths.add("provenance.yaml")
    if "custom_route_bundle" in inactive:
        paths.update((*SHARED_UI_OUTPUT_PATHS, "ui/pages/custom/*.jsx"))
    return paths


def _reviewed_page_paths(task: dict[str, Any], context: dict[str, Any]) -> set[str] | None:
    """Only a matching dispatch can exclude another worker's optional outputs."""
    from .reviewed_result_module_task import require_reviewed_build_task
    from .task_integrity import approved_task_inventory, task_allowed_paths

    items = context.get("app_task_batch_items")
    if context.get("app_plan_ready") is not True or not isinstance(items, list) or not items:
        return None
    if any(not isinstance(item, dict) or not isinstance(item.get("owned_paths"), list) for item in items):
        return None
    try:
        require_reviewed_build_task(task, context)
        return task_allowed_paths(task, approved_task_inventory(context))
    except (TypeError, ValueError):
        # A prompt optimization cannot resolve conflicting evidence for admission.
        return None


def _page_assignment_view(display: dict[str, Any], invocation: dict[str, Any]) -> dict[str, Any]:
    """Point only an exact duplicate plan row at the assignment already in this message."""
    from mozaiksai.core.workflow.task_batches import task_evidence_digest

    from .app_build_plan import batch_item_for_plan_task

    plan = display.get("app_build_plan")
    task = invocation["current_build_task"]
    if not isinstance(plan, dict):
        return display
    rows = plan.get("build_tasks")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return display
    matches = [i for i, row in enumerate(rows) if row.get("task_id") == task.get("task_id")]
    if len(matches) != 1:
        return display
    index = matches[0]
    if task_evidence_digest(batch_item_for_plan_task(rows[index])) != task_evidence_digest(task):
        return display
    reference = {"task_id": task["task_id"], "assignment": "See current_task and [initial_message] in the task envelope."}
    return {**display, "app_build_plan": {**plan, "build_tasks": [*rows[:index], reference, *rows[index + 1:]]}}


def _owns_custom_bundle(owned: set[str], pages: list[dict[str, Any]], context: dict[str, Any]) -> bool:
    """The reviewed worker must own the whole route registry and every authored React file."""
    if context.get("app_plan_ready") is not True or not SHARED_UI_OUTPUT_PATHS <= owned:
        return False
    custom = [p for p in pages if p.get("ui_surface") == "custom_react_page"]
    if not custom or any(not p.get("name") or not isinstance(p.get("route"), str) or not p["route"].startswith("/") for p in custom):
        return False
    if len({p["route"] for p in custom}) != len(custom):
        return False
    paths = {planned_page_path(p) for p in custom}
    authored = owned - SHARED_UI_OUTPUT_PATHS - set(_PAGE_JSON_PATHS.values())
    return len(paths) == len(custom) and paths == authored and paths.isdisjoint(pack_owned_output_paths(context))


@lru_cache(maxsize=1)
def _shipped_page_sections() -> list[dict[str, Any]] | None:
    """Workspace prompt overrides may depend on the full declarative reference."""
    from .hook_file_contract_context import _load_yaml

    roster = _load_yaml(Path(__file__).parents[1] / "agents.yaml")
    agents = (roster or {}).get("agents")
    if not isinstance(agents, list):
        return None
    matches = [a for a in agents if isinstance(a, dict) and a.get("name") == "AppSchemaAgent"]
    return matches[0].get("prompt_sections") if len(matches) == 1 else None


def _page_scope(
    canonical: type[BaseModel], sections: list[dict[str, Any]], task: dict[str, Any], context: dict[str, Any],
) -> TaskWorkerScope | None:
    """Narrow only fresh assignments that agree with the reviewed plan and dispatch."""
    paths = task.get("owned_paths")
    plan = context.get("app_build_plan") or {}
    if (
        canonical.__name__ != "AppSchemaOutput" or task.get("initial_agent") != "AppSchemaAgent"
        or task.get("task_type") != "page_bundle" or not task.get("task_id")
        or not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths)
        or not isinstance(plan, dict) or not is_initial_app_build(plan, context)
        or task.get("current_build_task_id", task["task_id"]) != task["task_id"]
        or task.get("current_build_task_type", task["task_type"]) != task["task_type"]
        or context.get("current_task_id", task["task_id"]) != task["task_id"]
        or context.get("current_build_task_id") != task["task_id"]
        or context.get("current_build_task_type") != task["task_type"]
    ):
        return None
    owned = set(paths)
    tasks = plan.get("build_tasks")
    pages = plan.get("pages")
    if (
        len(owned) != len(paths) or not isinstance(tasks, list) or not isinstance(pages, list)
        or not all(isinstance(p, dict) for p in pages)
        or not all(isinstance(row, dict) and isinstance(row.get("owned_paths"), list) for row in tasks)
    ):
        return None
    owners = [
        row for row in tasks if row.get("task_id") == task["task_id"] or any(path in row["owned_paths"] for path in paths)
    ]
    if len(owners) != 1 or any(
        not isinstance(row, dict) or any(row.get(k) != task.get(k) for k in _ASSIGNMENT_KEYS)
        for row in (owners[0], context.get("current_task"), context.get("current_build_task"))
    ):
        return None
    custom = _owns_custom_bundle(owned, pages, context)
    assigned = [p for p in pages if planned_page_path(p) in owned]
    allowed = _reviewed_page_paths(task, context)
    if not custom:
        authored = owned - set(_PAGE_JSON_PATHS.values())
        if (
            not assigned or (allowed is None and len(paths) != 1) or len(assigned) != len(authored)
            or any(p.get("ui_surface") != "declarative_page" for p in assigned)
            or {planned_page_path(p) for p in assigned} != authored
            or not authored.isdisjoint(pack_owned_output_paths(context))
        ):
            return None
    # Absence from owned_paths alone does not prohibit theme, shell or asset patches.
    inactive = tuple(
        key for key, path in _PAGE_JSON_PATHS.items() if allowed is not None and path not in allowed
    )

    # Only the first-party example opts in. Keep the registered worker unchanged.
    examples = [s for s in sections if s.get("id") == "app_schema__example"]
    if len(examples) != 1:
        return None
    try:
        example = json.loads(examples[0].get("content") or "")
    except json.JSONDecodeError:
        return None
    if not isinstance(example, dict) or set(example) != set(canonical.model_fields) or not example.get("pages"):
        return None
    # Filter only the registered pair. Preserve shared guidance and workspace
    # sections, including overlays with incomplete or ambiguous section IDs.
    assignment_view = _page_assignment_view if allowed is not None else None
    if custom and assignment_view and sections != _shipped_page_sections():
        assignment_view = None
    if allowed is not None:
        ids = [s.get("id") for s in sections]
        if ids.count("app_schema__declarative") == ids.count("app_schema__react") == 1:
            unused = "app_schema__declarative" if custom else "app_schema__react"
            sections = [s for s in sections if s.get("id") != unused]
    if custom:
        if example.get("custom_route_bundle") is not None:
            return None
        # The Activity example illustrates a declarative page.
        boundary = {
            "heading": "[ASSIGNED CUSTOM ROUTES]",
            "content": (
                "Emit complete React source and route entries in custom_route_bundle for the assigned paths. "
                "Omit the top-level pages field. Factory supplies the empty declarative list. "
                "If you own app.json, still include manifest.pages for the full app's declarative pages "
                "and manifest.custom_routes for its custom route IDs."
            ),
        }
        scoped = [boundary if s is examples[0] else s for s in sections]
        model = task_response_model(canonical, omit_list="pages", required_nulls=inactive)
        return TaskWorkerScope(_compose_prompt_sections(scoped), model, omitted_list="pages", assignment_view=assignment_view)

    inactive = (*inactive, "custom_route_bundle") if allowed is not None else _PAGE_NULLS
    if "manifest" in inactive:
        example["agent_message"] = "Generated the assigned page."
    example.update(dict.fromkeys(inactive))
    scoped = [
        {**s, "content": json.dumps(example, separators=(",", ":"))} if s is examples[0] else s for s in sections
    ]
    model = task_response_model(canonical, required_nulls=inactive)
    return TaskWorkerScope(_compose_prompt_sections(scoped), model, assignment_view=assignment_view)


def app_worker_scope(
    agent: Any, agent_name: str, canonical: type[BaseModel] | None, task: dict[str, Any], context: dict[str, Any],
    *, recovering: bool = False,
) -> TaskWorkerScope | None:
    if canonical is None or context.get("bundle_repair_target") or context.get("task_run_mode") is not True:
        return None
    if agent_name not in {"ConfigMiddlewareAgent", "ControllerAgent", "AppSchemaAgent", "ServiceAgent"}:
        return None
    # Reviewed dispatch may also carry the original task. Preserve conflicting
    # evidence for ordinary validation rather than choosing one interpretation.
    original = task.get("current_build_task")
    if original is not None and (not isinstance(original, dict) or any(
        original.get(key) != task.get(key)
        for key in _ASSIGNMENT_KEYS
    )):
        return None
    sections = getattr(agent, "_mozaiks_prompt_sections", None)
    if not isinstance(sections, list) or not callable(getattr(agent, "_mozaiks_prepare_response_schema", None)):
        return None
    if agent_name == "AppSchemaAgent":
        return _page_scope(canonical, sections, task, context)
    if agent_name == "ServiceAgent":
        from .service_worker_scope import service_worker_scope

        return None if recovering else service_worker_scope(canonical, sections, task, context)
    mode = _assigned_mode(agent_name, task)
    if not mode:
        return None

    # Unprefixed sections are shared. An overlay without a matching example keeps
    # the entire worker contract, including its original instructions.
    if not any(s.get("id") == f"{mode}__example" for s in sections):
        return None
    model = task_response_model(canonical, mode=mode, inactive=_INACTIVE_FIELD[mode])
    active = {mode}
    if mode == "module_api_adapter":
        active.add("managed_client" if task.get("surface_kind") == "external_integration" else "module_route")
    scoped = []
    for section in sections:
        owner, separator, part = (section.get("id") or "").partition("__")
        if separator and owner in _SECTION_OWNERS and owner not in active:
            continue
        if owner == mode and part == "example":
            example = json.loads(section["content"])
            inactive = _INACTIVE_FIELD[mode]
            if inactive and example.pop(inactive) is not None:
                raise ValueError(f"Unexpected {inactive} in {mode} example")
            if mode == "module_api_adapter":
                example["code_files"][0]["filename"] = task["owned_paths"][0]
            section = {**section, "content": json.dumps(example, separators=(",", ":"))}
        scoped.append(section)
    return TaskWorkerScope(_compose_prompt_sections(scoped), model)
