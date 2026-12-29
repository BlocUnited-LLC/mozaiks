"""Factory task ownership, repair admission, and final artifact completeness."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping
from typing import Any, NoReturn

import yaml

from factory_app.workflows._shared.theme_background import theme_background_reference
from factory_app.workflows.AppGenerator.tools.hydrate_app_revision_context import (
    revision_baseline_required,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import planned_page_path, safe_relpath
from mozaiksai.core.workflow.generator_support.design_access_policy import reviewed_page_read_grants
from mozaiksai.core.workflow.generator_support.page_action_bindings import (
    page_input_binding_errors,
    planned_page_writes,
    reachable_page_action_keys,
    validate_required_page_writes,
)
from mozaiksai.core.workflow.generator_support.page_data_bindings import (
    iter_data_bound_sections,
    page_data_binding_errors,
    page_query_binding_errors,
)
from mozaiksai.core.workflow.generator_support.page_plan_utils import validate_planned_page
from mozaiksai.core.workflow.task_batches import (
    optional_task_output_paths,
    task_evidence_digest,
    task_inventory_digest,
)


class RepairOwnershipError(ValueError):
    """The entire repair candidate was rejected before artifact mutation."""


#: AppGenerator cannot authorize a change to app-owned (``owner: workspace``)
#: pack code; only an authorized Studio backend refinement can.
WORKSPACE_PACK_CHANGE_DIAGNOSTIC = {
    "code": "WORKSPACE_PACK_OUTPUT_CHANGE_UNSUPPORTED",
    "missing_capability": "authorized_backend_refinement",
    # A bounded repair cannot authorize this change either.
    "block_reason": "authorized_backend_refinement_required",
}
WORKSPACE_PACK_CHANGE_REMEDY = (
    "It needs an authorized backend refinement: a Studio selected-file patch refinement of this exact path."
)


class WorkspacePackOutputChangeRejected(RepairOwnershipError):
    """A saved candidate changes app-owned pack code that AppGenerator cannot admit."""

    def __init__(self, *, paths: list[str], task_id: str) -> None:
        owner = f"task {task_id!r}" if task_id else "this output"
        super().__init__(
            f"{', '.join(paths)}: {owner} changes app-owned capability pack code, which AppGenerator "
            f"cannot admit. {WORKSPACE_PACK_CHANGE_REMEDY}"
        )
        self.diagnostic = {**WORKSPACE_PACK_CHANGE_DIAGNOSTIC, "paths": paths, "task_id": task_id}


def _get(context: Any, key: str, default: Any = None) -> Any:
    return detach(context.get(key, default)) if context is not None else default


def _set(context: Any, key: str, value: Any) -> None:
    if isinstance(context, dict):
        context[key] = value
    else:
        context.set(key, value)


def _task_contract(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "task_type": task.get("task_type"),
        "initial_agent": task.get("initial_agent"),
        "owned_paths": sorted(safe_relpath(str(path)) for path in task.get("owned_paths", [])),
        "depends_on": sorted(task.get("depends_on") or []),
    }


def approved_task_inventory(context: Any) -> list[dict[str, Any]]:
    """Read the approved plan and verify its execution projection has not drifted."""
    plan = _get(context, "app_build_plan") or {}
    planned = plan.get("build_tasks") if isinstance(plan, dict) else None
    factory_bound = (
        _get(context, "workflow_name") == "AppGenerator"
        or bool(_get(context, "app_plan_ready"))
        or _get(context, "app_task_batch_status") is not None
        or bool(_get(context, "run_build_binding"))
    )
    if factory_bound and not isinstance(planned, list):
        raise ValueError("Factory generation requires approved app_build_plan.build_tasks")
    projected = _get(context, "app_task_batch_items")
    tasks = planned if isinstance(planned, list) else projected
    if tasks is None:
        return []
    if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
        raise ValueError("approved task inventory is invalid")
    if isinstance(planned, list) and isinstance(projected, list):
        if [_task_contract(task) for task in planned] != [_task_contract(task) for task in projected]:
            raise ValueError("approved plan differs from the task execution inventory")
    results = _get(context, "app_task_batch_results") or {}
    meta = (results.get("_meta") or {}) if isinstance(results, dict) else {}
    expected_inventory = meta.get("task_inventory_digest")
    if expected_inventory and expected_inventory != task_inventory_digest(projected if isinstance(projected, list) else tasks):
        raise ValueError("approved task inventory differs from its original execution evidence")
    expected_plan = (meta.get("input_digests") or {}).get("app_build_plan")
    if expected_plan and expected_plan != task_evidence_digest(_get(context, "app_build_plan")):
        raise ValueError("approved build plan differs from its original execution evidence")
    ids: set[str] = set()
    owners: dict[str, str] = {}
    for task in tasks:
        task_id = str(task.get("task_id") or "")
        if not task_id or task_id in ids:
            raise ValueError("approved task inventory has missing or duplicate task identities")
        ids.add(task_id)
        for raw in task.get("owned_paths") or []:
            path = safe_relpath(str(raw))
            if not path or path in owners:
                raise ValueError(f"approved task ownership is invalid or ambiguous for {raw!r}")
            owners[path] = task_id
    return tasks


def task_allowed_paths(task: dict[str, Any], tasks: list[dict[str, Any]]) -> set[str]:
    """Use the batch's optionality rules without overriding another explicit owner."""
    own = {
        path for raw in task.get("owned_paths") or []
        if (path := safe_relpath(str(raw))) is not None
    }
    foreign = {
        path
        for other in tasks if other.get("task_id") != task.get("task_id")
        for raw in other.get("owned_paths") or []
        if (path := safe_relpath(str(raw))) is not None
    }
    return (own | optional_task_output_paths(task)) - foreign - {""}


def initial_fixture_owner(task: dict[str, Any], context: dict[str, Any]) -> str | None:
    """Allow deterministic test inputs only on the reviewed owner's first build."""
    from mozaiksai.core.workflow.generator_support.module_action_inventory import (
        is_initial_app_build,
        pack_owned_output_paths,
    )

    from .reviewed_result_module_task import require_reviewed_build_task

    module = task.get("capability_pack_id")
    plan = context.get("app_build_plan") or {}
    meta = (context.get("app_task_batch_results") or {}).get("_meta") or {}
    if (
        not isinstance(module, str) or not module or task.get("task_type") != "module_contract"
        or task.get("initial_agent") != "ConfigMiddlewareAgent"
        or context.get("app_plan_ready") is not True or context.get("bundle_repair_target")
        or not meta.get("task_inventory_digest") or not (meta.get("input_digests") or {}).get("app_build_plan")
        or not is_initial_app_build(plan, context)
    ):
        return None
    path = f"modules/{module}/contracts/fixtures.yaml"
    try:
        require_reviewed_build_task(task, context)
        tasks = approved_task_inventory(context)
    except (TypeError, ValueError):
        return None
    if (f"modules/{module}/module.yaml" not in task["owned_paths"]
            or path not in task_allowed_paths(task, tasks) or path in pack_owned_output_paths(context)):
        return None
    return module


def repair_inventory(context: Any) -> list[dict[str, Any]]:
    """Repair authority includes the registry's existing workflow owner, outside build tasks."""
    tasks = approved_task_inventory(context)
    registry = {
        "task_id": "AdminRegistryAgent", "initial_agent": "AdminRegistryAgent",
        "owned_paths": ["admin/admin_registry.yaml"], "depends_on": [],
    }
    if any(task.get("task_id") == registry["task_id"] or "admin/admin_registry.yaml" in task.get("owned_paths", []) for task in tasks):
        raise ValueError("admin/admin_registry.yaml belongs to the workflow's AdminRegistryAgent")
    return [*tasks, registry]


def accepted_task_matches(task: dict[str, Any], output: Any, digest: str | None) -> bool:
    """Verify one completed owner, including when a different task still needs repair."""
    return (
        isinstance(output, dict)
        and output.get("_task_id") == output.get("task_id") == task["task_id"]
        and output.get("_worker_agent") == task.get("initial_agent")
        and output.get("_owned_paths") == task.get("owned_paths")
        and digest == task_evidence_digest(output)
    )


def settled_task_snapshot(context: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate and detach original settled execution evidence for artifact capture."""
    items = _get(context, "app_task_batch_items")
    results = _get(context, "app_task_batch_results")
    if results and (
        not isinstance(results, dict) or not isinstance(results.get("_meta"), dict)
        or not isinstance(results["_meta"].get("input_digests"), dict)
    ):
        raise ValueError("Approved compilation task execution metadata is invalid")
    tasks = approved_task_inventory(context)
    if not tasks and not results:
        if items not in (None, []):
            raise ValueError("Approved compilation has unexpected task execution inventory")
        return [], {}
    if not isinstance(items, list) or not isinstance(results, dict):
        raise ValueError("Approved compilation requires original settled task execution evidence")
    meta = results.get("_meta")
    if not isinstance(meta, dict) or (
        _get(context, "app_task_batch_status") != "completed"
        or meta.get("status") != "completed" or meta.get("evidence_version") != 1
        or meta.get("batch_id") != "app_build_tasks"
        or meta.get("result_context_key") != "app_task_batch_results"
        or results.get("_failed") or meta.get("failed_tasks")
        or meta.get("pending_tasks") or meta.get("in_flight")
    ):
        raise ValueError("Approved compilation task execution is not settled and completed")
    ids = {str(task["task_id"]) for task in tasks}
    completed = meta.get("completed_tasks")
    digests = meta.get("accepted_output_digests")
    if (
        not isinstance(completed, list) or not all(isinstance(item, str) for item in completed)
        or len(completed) != len(ids) or set(completed) != ids
        or meta.get("task_count") != len(ids)
        or set(results) - {"_meta", "_failed"} != ids
        or not isinstance(digests, dict) or set(digests) != ids
        or meta.get("task_inventory_digest") != task_inventory_digest(items)
        or not isinstance(meta.get("input_digests"), dict)
        or meta["input_digests"].get("app_build_plan") != task_evidence_digest(_get(context, "app_build_plan"))
    ):
        raise ValueError("Approved compilation task evidence differs from its complete original inventory")
    for task in tasks:
        task_id = str(task["task_id"])
        output = results[task_id]
        if not accepted_task_matches(task, output, digests[task_id]) or any(
            dependency not in ids for dependency in task.get("depends_on") or []
        ):
            raise ValueError(f"Approved compilation accepted task evidence is missing or changed for {task_id}")
    return items, results


def planned_artifact_diagnostics(context: Any, files: dict[str, str]) -> list[dict[str, Any]]:
    """Require accepted task evidence and all required artifacts in the final snapshot."""
    diagnostics: list[dict[str, Any]] = []

    def add(code: str, path: str = "", task: dict[str, Any] | None = None,
            reason: str = "", blocked_by: list[str] | None = None, *, error: str | None = None) -> None:
        task = task or {}
        diagnostics.append({
            "code": code, "path": path, "task_id": str(task.get("task_id") or ""),
            "owner_agent": str(task.get("initial_agent") or ""),
            "blocked_by": blocked_by or [], "block_reason": reason,
            "error": error or f"{path or task.get('task_id') or 'approved plan'}: {reason}",
        })

    try:
        tasks = approved_task_inventory(context)
    except (TypeError, ValueError) as exc:
        add("PLAN_INVENTORY_INVALID", reason=str(exc))
        return diagnostics
    results = _get(context, "app_task_batch_results") or {}
    if not isinstance(results, dict):
        add("TASK_EVIDENCE_UNAVAILABLE", reason="task execution results are invalid")
        results = {}
    if not tasks and results:
        add("PLAN_INVENTORY_UNAVAILABLE", reason="task results have no approved task inventory")
    failed = results.get("_failed") or {}
    meta = results.get("_meta") or {}
    in_flight = meta.get("in_flight") or {}
    failed_ids = set(failed) | set(meta.get("failed_tasks") or [])
    by_id = {str(task["task_id"]): task for task in tasks}
    owners = {
        path: task
        for task in tasks for raw in task.get("owned_paths") or []
        if (path := safe_relpath(str(raw))) is not None
    }
    for task in tasks:
        task_id = str(task["task_id"])
        blocked = [str(dep) for dep in task.get("depends_on") or [] if dep in failed_ids or dep in in_flight]
        if task_id in in_flight:
            add("TASK_EXECUTION_UNCERTAIN", task=task, reason="task attempt has no settled execution result")
        elif task_id in failed_ids:
            evidence = failed.get(task_id) or {}
            reason = str(evidence.get("error") or "original task failure diagnostic unavailable")
            blocked = list(evidence.get("blocked_by") or blocked)
            add("TASK_DEPENDENCY_BLOCKED" if blocked else "TASK_FAILED", task=task,
                reason=reason, blocked_by=blocked)
        elif not isinstance(results.get(task_id), dict) or not results[task_id]:
            history = (meta.get("failure_history") or {}).get(task_id) or []
            prior = history[-1] if history else {}
            if blocked:
                add("TASK_DEPENDENCY_BLOCKED", task=task, blocked_by=blocked,
                    reason=str(prior.get("error") or "prerequisite has no accepted execution result"))
            else:
                add("TASK_EVIDENCE_UNAVAILABLE", task=task, reason="accepted task output unavailable")
        elif meta.get("evidence_version") == 1 and (
            (meta.get("accepted_output_digests") or {}).get(task_id) != task_evidence_digest(results[task_id])
        ):
            add("TASK_EVIDENCE_INVALID", task=task, reason="accepted task output differs from its execution evidence")
        for path in sorted(set(task.get("owned_paths") or []) - optional_task_output_paths(task)):
            normalized_path = safe_relpath(str(path))
            assert normalized_path is not None  # Approved inventory already validated every owned path.
            if normalized_path not in files:
                add("PLANNED_ARTIFACT_MISSING", normalized_path, task, "required planned artifact is missing", blocked)

    plan = _get(context, "app_build_plan") or {}
    if not isinstance(plan, dict) or not (tasks or plan.get("pages") or plan.get("modules")):
        return diagnostics
    if "app.json" not in files and not any(item["path"] == "app.json" for item in diagnostics):
        add("PLANNED_ARTIFACT_MISSING", "app.json", owners.get("app.json"), "required app manifest is missing")
    pages = [page for page in plan.get("pages") or [] if isinstance(page, dict)]
    try:
        required_writes = planned_page_writes(pages, context)
        read_grants = reviewed_page_read_grants(context)
    except ValueError as exc:
        add("PLAN_INVENTORY_INVALID", reason=str(exc))
        return diagnostics
    for page in pages:
        path = planned_page_path(page)
        if path not in files and not any(item["path"] == path for item in diagnostics):
            add("PLANNED_ARTIFACT_MISSING", path, owners.get(path), "required planned page is missing")
        elif path in files and (page.get("route") in required_writes or
                                (read_grants.known_actions and page.get("ui_surface") != "custom_react_page")):
            try:
                retained_ask = "retained_ask_context" in page
                if retained_ask:
                    validate_planned_page(files[path], page, path)
                validate_required_page_writes(files[path], page["route"], required_writes, path,
                                              identity_validated=retained_ask, read_grants=read_grants)
            except ValueError as exc:
                add("PLANNED_PAGE_WRITE_UNSATISFIED", path, owners.get(path), error=str(exc))
    for module in plan.get("modules") or []:
        if not isinstance(module, dict) or not module.get("module_id"):
            continue
        path = f"modules/{module['module_id']}/module.yaml"
        if path not in files and not any(item["path"] == path for item in diagnostics):
            add("PLANNED_ARTIFACT_MISSING", path, owners.get(path), "required planned module is missing")
    for task_id in failed_ids - by_id.keys():
        add("PLAN_INVENTORY_INVALID", reason=f"failed task {task_id!r} is absent from the approved inventory")
    return diagnostics


def artifact_snapshot_digest(
    context: Any, files: dict[str, str], *, binary_assets: dict[str, bytes] | None = None,
) -> str:
    """Bind acceptance to its approved inputs and the exact exported contents."""
    revision = revision_baseline_required(context)
    snapshot = {
        "plan": _get(context, "app_build_plan"),
        "tasks": _get(context, "app_task_batch_items"),
        "results": _get(context, "app_task_batch_results"),
        "binding": _get(context, "run_build_binding"),
        "files": files,
    }
    theme_background = theme_background_reference(context, files)
    if theme_background is not None and _get(context, "theme_capture_artifact_version_id"):
        snapshot["theme_capture_artifact_version_id"] = _get(context, "theme_capture_artifact_version_id")
    if binary_assets:
        snapshot["binary_assets"] = {
            path: hashlib.sha256(content).hexdigest() for path, content in binary_assets.items()
        }
    elif theme_background is not None:
        path, digest = theme_background
        snapshot["binary_assets"] = {path: digest}
    if _get(context, "revision_first_generation") is True:
        snapshot["revision_first_generation"] = True
    if revision:
        snapshot["revision_source_artifact_version_id"] = (
            _get(context, "revision_source_artifact_version_id") or _get(context, "artifact_version_id")
        )
        snapshot["revision_asset_evidence"] = _get(context, "revision_asset_evidence")
        snapshot["deleted_files"] = _get(context, "deleted_files")
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _settle_repair(context: Any, status: str, error: str = "") -> None:
    result = _get(context, "bundle_repair_result") or {}
    active = result.get("active")
    if not isinstance(active, dict):
        return
    result["active"] = {**active, "status": status, "error": error}
    _set(context, "bundle_repair_result", result)


def mark_repair_responded(context: Any, saved_paths: Iterable[str] = ()) -> None:
    """Settle a saved repair, recording what it saved: those paths are now newer than its task's output."""
    result = _get(context, "bundle_repair_result") or {}
    active = result.get("active")
    if not isinstance(active, dict):
        return
    result["active"] = {**active, "status": "responded", "error": "", "saved_paths": sorted(set(saved_paths))}
    _set(context, "bundle_repair_result", result)


def mark_repair_rejected(context: Any, error: str) -> bool:
    """Settle a pending repair's invalid candidate; infrastructure failures stay uncertain."""
    active = (_get(context, "bundle_repair_result") or {}).get("active")
    if not isinstance(active, dict) or active.get("status") != "selected":
        return False
    _settle_repair(context, "rejected", error)
    return True


def validate_repair_candidate(
    context: Any, incoming: dict[str, str], deleted: Iterable[str] = (),
    *, existing: dict[str, str] | None = None, protected: Collection[str] = (),
) -> dict[str, str]:
    """Admit one owned repair atomically; foreign identical readback is omitted.

    ``protected`` paths are app-owned pack code: a candidate that changes or
    deletes one is rejected whole, repair or not, because owning the path in
    the plan is not authority to change it. Identical bytes are not a change.
    """
    result = _get(context, "bundle_repair_result") or {}
    active = result.get("active")
    deleted = list(deleted)
    changed = sorted(
        {path for path, content in incoming.items() if path in protected and (existing or {}).get(path) != content}
        | {path for path in deleted if path in protected}
    )
    if changed:
        task = _get(context, "current_build_task") or {}
        rejection = WorkspacePackOutputChangeRejected(
            paths=changed,
            task_id=str((active or {}).get("task_id") or task.get("task_id") or ""),
        )
        if isinstance(active, dict) and active.get("status") == "selected":
            _settle_repair(context, "rejected", str(rejection))
        raise rejection
    if not isinstance(active, dict):
        if _get(context, "bundle_repair_target"):
            raise RepairOwnershipError("repair has no approved task ownership request")
        return incoming

    def reject(reason: str) -> NoReturn:
        _settle_repair(context, "rejected", reason)
        raise RepairOwnershipError(reason)

    if active.get("status") != "selected" or not active.get("request_id"):
        reject("repair request is not pending; replay or interrupted dispatch is blocked")
    try:
        tasks = repair_inventory(context)
    except (TypeError, ValueError) as exc:
        reject(str(exc))
    task = next((task for task in tasks if task.get("task_id") == active.get("task_id")), None)
    if task is None or task.get("initial_agent") != active.get("target_agent"):
        reject("repair task owner does not match the approved task inventory")
    allowed = {safe_relpath(str(path)) for path in active.get("allowed_paths") or []}
    if not allowed or not allowed.issubset(task_allowed_paths(task, tasks)):
        reject("repair allowed_paths extend beyond the approved task owner")
    existing = existing or {}
    unauthorized = sorted(
        path for path, content in incoming.items()
        if safe_relpath(path) != path or (path not in allowed and existing.get(path) != content)
    )
    unauthorized.extend(path for path in deleted if path not in allowed or safe_relpath(path) != path)
    if unauthorized:
        reject(f"repair emitted changes outside owned_paths: {sorted(set(unauthorized))}")
    admitted = {path: content for path, content in incoming.items() if path in allowed}
    if broken := foreign_page_binding_regressions(existing, admitted, deleted, allowed):
        reject(
            "repair breaks accepted pages outside its owned paths. Keep every action, row field and query "
            "input those pages bind; add fields if the fix needs them, but do not remove or rename bound ones:\n- "
            + "\n- ".join(broken)
        )
    return admitted


def _section_binding_failures(
    page: dict[str, Any], contracts: dict[str, dict[str, Any]],
) -> dict[tuple[int, str], list[str]]:
    """Each data-bound section's data and query failures, the section checked on its own.

    Both checks can stop at a section's first problem (a missing array skips
    its columns; server paging reports one incompatibility), so a section is the
    unit that passes or fails a check. Checking it alone, at its own location
    and with the contract it reads (inherited or its own), keeps one section's
    failures from standing in for another's.
    """
    checks: dict[tuple[int, str], list[str]] = {}
    for index, (section, key, location) in enumerate(iter_data_bound_sections(page)):
        config = {name: value for name, value in section["config"].items() if name != "children"}
        alone = {"name": location.rsplit("/", 1)[0], "sections": [{**section, "config": config}]}
        checks[(index, "input")] = page_input_binding_errors(alone, contracts)
        if not key:
            continue
        config["api_endpoint"] = f"/api/modules/{key}"
        checks[(index, "data")] = page_data_binding_errors(alone, contracts)
        checks[(index, "query")] = [failure["error"] for failure in page_query_binding_errors(alone, contracts)]
    return checks


def foreign_page_binding_regressions(
    existing: Mapping[str, str], admitted: Mapping[str, str], deleted: Iterable[str],
    allowed: Collection[str | None],
) -> list[str]:
    """Bindings of accepted pages outside a repair that held before its module changes and fail after.

    The repair request already says to preserve public contracts; this makes it
    binding (mozaiks#1198 run 42: a contract repair dropped two read fields that
    accepted page tables showed, and the page task spent its own repair on it).
    Only a check a section passed before is charged: a section that already
    failed it stays with its page owner, whose repair sees every failure, and a
    repair that fixes one of its problems is not blamed for the next one shown.
    An action the page reads or posts to that the repair removes is charged too.
    """
    from .validate_wiring import _generated_module_action_contracts

    deleted = list(deleted)
    if not any(path.startswith("modules/") and path.endswith("/module.yaml") for path in (*admitted, *deleted)):
        return []
    after = {**existing, **admitted}
    for path in deleted:
        after.pop(path, None)
    before_contracts = _generated_module_action_contracts(dict(existing))
    after_contracts = _generated_module_action_contracts(after)
    if before_contracts == after_contracts:
        return []
    regressions: list[str] = []
    for path, content in sorted(existing.items()):
        if path in allowed or not path.startswith("ui/pages/") or not path.endswith((".yaml", ".yml")):
            continue
        try:
            page = yaml.safe_load(content)
        except yaml.YAMLError:
            continue  # The page's own gate reports unparseable YAML.
        if not isinstance(page, dict):
            continue
        passed = {check for check, failures in _section_binding_failures(page, before_contracts).items() if not failures}
        for check, failures in _section_binding_failures(page, after_contracts).items():
            if check in passed:
                regressions.extend(f"{path}: {failure}" for failure in failures)
        bound = reachable_page_action_keys([page]) | {key for _, key, _ in iter_data_bound_sections(page) if key}
        regressions.extend(
            f"{path}: binds '{key}', which this repair's module contract no longer declares"
            for key in sorted(bound) if key in before_contracts and key not in after_contracts
        )
    return regressions
