"""Project a single assigned AppGenerator job from the registered worker contract."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.execution.middleware import TaskWorkerScope
from mozaiksai.core.workflow.generator_support.code_files import planned_page_path
from mozaiksai.core.workflow.generator_support.module_action_inventory import is_initial_app_build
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
_ASSIGNMENT_KEYS = ("task_id", "task_type", "initial_agent", "owned_paths", "capability_pack_id", "surface_kind")


def _page_scope(
    canonical: type[BaseModel], sections: list[dict[str, Any]], task: dict[str, Any], context: dict[str, Any],
) -> TaskWorkerScope | None:
    """Limit only a fresh, single declarative page with matching reviewed ownership."""
    paths = task.get("owned_paths")
    plan = context.get("app_build_plan") or {}
    if (
        canonical.__name__ != "AppSchemaOutput" or task.get("initial_agent") != "AppSchemaAgent"
        or task.get("task_type") != "page_bundle" or not task.get("task_id")
        or not isinstance(paths, list) or len(paths) != 1 or not isinstance(paths[0], str)
        or not isinstance(plan, dict) or not is_initial_app_build(plan, context)
        or task.get("current_build_task_id", task["task_id"]) != task["task_id"]
        or task.get("current_build_task_type", task["task_type"]) != task["task_type"]
        or context.get("current_task_id", task["task_id"]) != task["task_id"]
        or context.get("current_build_task_id") != task["task_id"]
        or context.get("current_build_task_type") != task["task_type"]
    ):
        return None
    owners = [row for row in plan.get("build_tasks") or [] if isinstance(row, dict) and (
        row.get("task_id") == task["task_id"] or paths[0] in (row.get("owned_paths") or [])
    )]
    if len(owners) != 1 or any(
        not isinstance(row, dict) or any(row.get(k) != task.get(k) for k in _ASSIGNMENT_KEYS)
        for row in (owners[0], context.get("current_task"), context.get("current_build_task"))
    ):
        return None
    pages = [p for p in plan.get("pages") or [] if isinstance(p, dict) and planned_page_path(p) == paths[0]]
    if len(pages) != 1 or pages[0].get("ui_surface") != "declarative_page":
        return None

    # Only the first-party example opts in. Keep the other prompt sections and
    # all page, theme, shell and asset definitions from the registered worker.
    examples = [s for s in sections if s.get("id") == "app_schema__example"]
    if len(examples) != 1:
        return None
    try:
        example = json.loads(examples[0].get("content") or "")
    except json.JSONDecodeError:
        return None
    if not isinstance(example, dict) or set(example) != set(canonical.model_fields) or not example.get("pages"):
        return None
    example["agent_message"] = "Generated the assigned page."
    example.update(dict.fromkeys(_PAGE_NULLS))
    scoped = [
        {**s, "content": json.dumps(example, separators=(",", ":"))} if s is examples[0] else s for s in sections
    ]
    model = task_response_model(canonical, required_nulls=_PAGE_NULLS)
    return TaskWorkerScope(_compose_prompt_sections(scoped), model)


def app_worker_scope(
    agent: Any, agent_name: str, canonical: type[BaseModel] | None, task: dict[str, Any], context: dict[str, Any],
) -> TaskWorkerScope | None:
    if canonical is None or context.get("bundle_repair_target") or context.get("task_run_mode") is not True:
        return None
    if agent_name not in {"ConfigMiddlewareAgent", "ControllerAgent", "AppSchemaAgent"}:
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
