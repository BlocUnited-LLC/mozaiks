"""Let service workers inherit file descriptions from a verified module dependency."""

from __future__ import annotations

import json
from functools import partial
from typing import Any, get_args, get_origin

import yaml
from pydantic import BaseModel

from mozaiksai.core.workflow.agents.factory import _compose_prompt_sections
from mozaiksai.core.workflow.execution.middleware import TaskWorkerScope
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    pack_owned_output_paths,
)
from mozaiksai.core.workflow.generator_support.module_write_actions import _BACKEND_STUBS
from mozaiksai.core.workflow.outputs.structured import task_response_model

from .hook_file_contract_context import service_inputs_for_context
from .reviewed_result_module_task import require_reviewed_build_task
from .task_integrity import accepted_task_matches, approved_task_inventory


def _service_metadata(task: dict[str, Any], context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The manifest owner and registered dispatch must agree before inheriting any fields."""
    if context.get("app_plan_ready") is not True or task.get("task_type") != "business_services":
        return {}
    meta = context["app_task_batch_results"]["_meta"]
    if not meta.get("task_inventory_digest") or not meta["input_digests"].get("app_build_plan"):
        return {}
    tasks = approved_task_inventory(context)
    require_reviewed_build_task(task, context)
    module = task["capability_pack_id"]
    sources = [pack["capability_source"] for pack in context["app_build_plan"]["capability_packs"]
               if pack["capability_pack_id"] == module]
    if sources != ["generated_module"] or not pack_owned_output_paths(context).isdisjoint(task["owned_paths"]):
        return {}
    provider = service_inputs_for_context(context).provider
    if not provider:
        return {}
    owner, = [row for row in tasks if row["task_id"] == provider]
    output = context["dependency_task_outputs"][provider]
    digest = meta["accepted_output_digests"][provider]
    if owner["initial_agent"] != "ConfigMiddlewareAgent" or not accepted_task_matches(owner, output, digest):
        return {}
    contract = output["module_contract"]
    if contract["module_id"] != module or contract["module_yaml"]["module"]["id"] != module:
        return {}
    # The runner removes policy.py only from the authoring inventory.
    prefix = f"modules/{module}/"
    paths = [path for path in task["owned_paths"] if path != prefix + "backend/policy.py"]
    if any(context[key]["owned_paths"] != paths for key in ("current_build_task", "current_task")):
        return {}
    metadata: dict[str, dict[str, Any]] = {}
    for stub in contract["python_stubs"]:
        relative = stub["path"]
        path = prefix + relative
        if path not in paths:
            continue
        if relative not in _BACKEND_STUBS:
            return {}
        kind, _ = _BACKEND_STUBS[relative]
        if kind not in {"handler", "service", "repo"} or stub["kind"] != kind or path in metadata:
            return {}
        purpose, refs = stub["purpose"], stub["contract_refs"]
        if not isinstance(purpose, str) or not purpose.strip() or not isinstance(refs, list) or not all(
            isinstance(ref, str) and ref.strip() for ref in refs
        ):
            return {}
        metadata[path] = {"kind": kind, "purpose": purpose, "contract_refs": refs.copy()}
    return metadata if metadata.keys() == set(paths) else {}


def _restore(metadata: dict[str, dict[str, Any]], reply: dict[str, Any]) -> dict[str, Any]:
    files = []
    seen: set[str] = set()
    for entry in reply["python_files"]:
        path = entry["path"]
        if path not in metadata or path in seen:
            raise ValueError(f"Expected a unique assigned python_files path, got {path!r}")
        seen.add(path)
        stub = metadata[path]
        if entry.get("kind", stub["kind"]) != stub["kind"]:
            raise ValueError(f"File kind must match the approved stub for {path!r}")
        files.append({**stub, **entry} if set(entry) == {"path", "content"} else entry)
    return {**reply, "python_files": files}


def service_worker_scope(
    canonical: type[BaseModel], sections: list[dict[str, Any]], task: dict[str, Any], context: dict[str, Any],
) -> TaskWorkerScope | None:
    if canonical.__name__ != "ServiceOutput" or "python_files" not in canonical.model_fields:
        return None
    try:
        metadata = _service_metadata(task, context)
        if not metadata:
            return None
        field = canonical.model_fields["python_files"]
        if not field.is_required() or get_origin(field.annotation) is not list or canonical.model_config.get("extra") != "forbid":
            return None
        item, = get_args(field.annotation)
        keys = {"path", "kind", "purpose", "contract_refs", "content"}
        if set(item.model_fields) != keys or item.model_config.get("extra") != "forbid":
            return None
        section, = [s for s in sections if s.get("id") == "output_format"]
        before, example = section["content"].split("```json")
        body, after = example.split("```")
        sample = json.loads(body)
        canonical.model_validate(sample)
        files = sample["python_files"]
        if not isinstance(files, list) or not files or not all(isinstance(file, dict) and set(file) == keys for file in files):
            return None
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError):
        # An incomplete dependency or a different workspace example keeps the full contract.
        return None

    sample["python_files"] = [{"content": file["content"], "path": file["path"]} for file in files]
    instructions = (
        "Use path and content to inherit kind, purpose and contract_refs from the accepted module stub. "
        "For custom descriptions or references, supply all five fields with the same kind."
    )
    content = before + instructions + "\n```json\n" + json.dumps(sample, separators=(",", ":")) + "\n```" + after
    scoped = [{**s, "content": content} if s is section else s for s in sections]
    model = task_response_model(canonical, compact_files="python_files")
    return TaskWorkerScope(_compose_prompt_sections(scoped), model, restore_reply=partial(_restore, metadata))
