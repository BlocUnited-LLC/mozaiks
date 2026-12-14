"""Project a single assigned AppGenerator job from the registered worker contract."""

from __future__ import annotations

import json
import re
from enum import Enum
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, create_model

from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.execution.middleware import TaskWorkerScope
from mozaiksai.core.workflow.outputs.structured import _build_literal_enum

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


@lru_cache(maxsize=16)
def _worker_model(canonical: type[BaseModel], mode: str) -> type[BaseModel]:
    """Keep active nested models intact. Only omit a field with a canonical null default."""
    inactive = _INACTIVE_FIELD[mode]
    if inactive and canonical.model_fields[inactive].default is not None:
        raise ValueError(f"{canonical.__name__}.{inactive} no longer defaults to null")
    allowed = canonical.model_fields["mode"].annotation
    if not isinstance(allowed, type) or not issubclass(allowed, Enum) or mode not in {v.value for v in allowed}:
        raise ValueError(f"Undeclared {canonical.__name__} mode {mode}")
    selected = _build_literal_enum("Literal", [mode])
    fields = {
        name: (selected if name == "mode" else field.annotation, field)
        for name, field in canonical.model_fields.items() if name != inactive
    }
    model: type[BaseModel] = create_model(canonical.__name__, __config__=canonical.model_config, **fields)  # type: ignore[call-overload]
    return model


def app_worker_scope(
    agent: Any, agent_name: str, canonical: type[BaseModel] | None, task: dict[str, Any], context: dict[str, Any],
) -> TaskWorkerScope | None:
    if canonical is None or context.get("bundle_repair_target") or context.get("task_run_mode") is not True:
        return None
    if agent_name not in {"ConfigMiddlewareAgent", "ControllerAgent"}:
        return None
    # Reviewed dispatch may also carry the original task. Preserve conflicting
    # evidence for ordinary validation rather than choosing one interpretation.
    original = task.get("current_build_task")
    if original is not None and (not isinstance(original, dict) or any(
        original.get(key) != task.get(key)
        for key in ("task_id", "task_type", "initial_agent", "owned_paths", "capability_pack_id", "surface_kind")
    )):
        return None
    mode = _assigned_mode(agent_name, task)
    sections = getattr(agent, "_mozaiks_prompt_sections", None)
    if not mode or not isinstance(sections, list) or not callable(getattr(agent, "_mozaiks_prepare_response_schema", None)):
        return None

    # Unprefixed sections are shared. An overlay without a matching example keeps
    # the entire worker contract, including its original instructions.
    if not any(s.get("id") == f"{mode}__example" for s in sections):
        return None
    model = _worker_model(canonical, mode)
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
