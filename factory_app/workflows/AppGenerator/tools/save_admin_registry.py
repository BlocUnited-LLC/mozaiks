"""
Tool: Save Admin Registry

Called automatically after AdminRegistryAgent speaks (auto_tool_call: true).

New apps stage explicit page choices until assembly has verified pack panels.
Repairs and scoped revisions retain their complete, path-owned registry.
"""

from __future__ import annotations

import logging
import re
from typing import Annotated, Any

import yaml
from pydantic import Field

from factory_app.workflows._shared.generated_ui_contract import audit_app_ui_bundle_integrity
from factory_app.workflows._shared.revision_app_source import revision_baseline_required
from mozaiksai.core.admin.contract import STANDARD_ADMIN_PAGE_IDS, STANDARD_ADMIN_PAGES
from mozaiksai.core.admin.registry import (
    ADMIN_REGISTRY_SCHEMA_VERSION,
    AdminRegistry,
    AdminRegistryPage,
)
from mozaiksai.core.workflow.context.frozen import detach

from .task_integrity import mark_repair_responded, validate_repair_candidate

logger = logging.getLogger(__name__)
REGISTRY_PATH = "admin/admin_registry.yaml"


def _check_pages(registry: AdminRegistry) -> None:
    if registry.schema_version != ADMIN_REGISTRY_SCHEMA_VERSION:
        raise ValueError(f"{REGISTRY_PATH}: expected {ADMIN_REGISTRY_SCHEMA_VERSION}")
    if len({page.id for page in registry.pages}) != len(registry.pages):
        raise ValueError(f"{REGISTRY_PATH}: duplicate admin page id")
    enabled = registry.enabled_pages()
    if len({page.path.rstrip("/").casefold() for page in enabled}) != len(enabled):
        raise ValueError(f"{REGISTRY_PATH}: duplicate enabled admin route")


def materialize_admin_registry(
    files: dict[str, str], *, overrides: dict[str, Any] | None, auth_strategy: str | None,
    backend_sections: set[str], pack_paths: frozenset[str],
) -> dict[str, Any]:
    """Use actual assembled panel references. Only a verified pack can introduce
    a new page implicitly. App-specific ids require an explicit page definition.
    """
    required = set(backend_sections)
    pack_pages: set[str] = set()
    for path, content in files.items():
        if not re.fullmatch(r"modules/[^/]+/contracts/admin[.]yaml", path):
            continue
        contract = yaml.safe_load(content)
        if not isinstance(contract, dict) or not isinstance(contract.get("panels", []), list):
            raise ValueError(f"{path}: expected an admin contract with a panels list")
        for panel in contract.get("panels", []):
            page = panel.get("page") if isinstance(panel, dict) else None
            if not isinstance(page, str) or not page.strip():
                raise ValueError(f"{path}: missing admin panel page")
            required.add(page)
            if path in pack_paths:
                pack_pages.add(page)

    if overrides is None:
        # Validate an explicit edit or repair without filling deleted pages,
        # reordering a retained registry, or serializing the file a second time.
        registry = AdminRegistry.model_validate(yaml.safe_load(files[REGISTRY_PATH]))
    else:
        registry = _with_defaults(overrides, required, pack_pages, auth_strategy)
    _check_pages(registry)
    if required:
        from mozaiksai.core.admin.router import is_app_admin_path

        # Match the staff projection in build_admin_config. A workspace-only or
        # Studio-only page cannot satisfy a generated app panel's destination.
        missing = required - {
            page.id for page in registry.enabled_pages(scope="app")
            if is_app_admin_path(page.path) and (page.surfaces is None or "platform" in page.surfaces)
        }
        if missing:
            raise ValueError(f"{REGISTRY_PATH}: missing enabled platform admin pages for panels: {sorted(missing)}")
    return registry.model_dump(mode="json", exclude_none=True)


def _with_defaults(
    overrides: dict[str, Any], required: set[str], pack_pages: set[str], auth_strategy: str | None,
) -> AdminRegistry:
    submitted = AdminRegistry.model_validate(overrides)
    _check_pages(submitted)
    pages = {page.id: page for page in submitted.pages}
    included = required | {"overview", "usage", "operations", "settings"}
    if auth_strategy and auth_strategy != "public":
        included.add("access")
    for standard in STANDARD_ADMIN_PAGES:
        if standard["id"] in included and standard["id"] not in pages:
            pages[standard["id"]] = AdminRegistryPage.model_validate(standard)
    order = max(page["order"] for page in STANDARD_ADMIN_PAGES)
    for page_id in sorted(pack_pages.difference(STANDARD_ADMIN_PAGE_IDS, pages)):
        if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", page_id):
            raise ValueError(f"{REGISTRY_PATH}: invalid pack admin page id {page_id!r}")
        order += 10
        pages[page_id] = AdminRegistryPage(
            id=page_id, label=page_id.replace("-", " ").title(), path=f"/admin/{page_id}", order=order,
        )
    return AdminRegistry(pages=sorted(pages.values(), key=lambda page: (page.order, page.id)))


def _context_get(context_variables: Any | None, key: str, default: Any = None) -> Any:
    if context_variables is None:
        return default
    if hasattr(context_variables, "get"):
        try:
            value = context_variables.get(key)
            # Live containers freeze reads; a tuple of code files failed the
            # list test below and every earlier file was dropped from the merge.
            return default if value is None else detach(value)
        except Exception:
            pass
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        return data.get(key, default)
    if isinstance(context_variables, dict):
        return context_variables.get(key, default)
    return default


def _context_set(context_variables: Any | None, key: str, value: Any) -> None:
    if context_variables is None:
        return
    if hasattr(context_variables, "set"):
        try:
            context_variables.set(key, value)
            return
        except Exception:
            pass
    data = getattr(context_variables, "data", None)
    if isinstance(data, dict):
        data[key] = value
        return
    if isinstance(context_variables, dict):
        context_variables[key] = value


def save_admin_registry(
    *,
    admin_registry: Annotated[
        dict[str, Any] | None,
        Field(description="AdminRegistry object produced by AdminRegistryAgent."),
    ] = None,
    code_files: Annotated[
        list[dict[str, Any]] | None,
        Field(description="Supplemental files passed directly to the save tool, subject to repair ownership."),
    ] = None,
    agent_message: Annotated[
        str | None,
        Field(description="Short summary from AdminRegistryAgent."),
    ] = None,
    context_variables: Annotated[
        Any | None,
        Field(description="AG2-injected workflow context variables."),
    ] = None,
) -> str:
    """Stage new-app choices or admit a complete existing registry through its owner."""
    submitted_registry = detach(admin_registry) or {}
    registry_path = REGISTRY_PATH
    new_files = [
        item for item in detach(code_files or [])
        if isinstance(item, dict) and str(item.get("filename") or item.get("path") or "") != registry_path
    ]
    new_files.append({"filename": registry_path, "content": yaml.safe_dump(submitted_registry, sort_keys=False)})
    registry_warnings = audit_app_ui_bundle_integrity(
        new_files,
        source_label="admin registry output",
    )
    if registry_warnings:
        raise ValueError(
            "Admin registry output failed route/component boundary validation:\n- "
            + "\n- ".join(registry_warnings)
        )

    model = AdminRegistry.model_validate(submitted_registry)
    _check_pages(model)
    registry = model.model_dump(mode="json", exclude_none=True)
    repairing = _context_get(context_variables, "bundle_repair_target") == "AdminRegistryAgent"
    if not repairing and _context_get(context_variables, "app_build_plan") is not None:
        if not revision_baseline_required(context_variables):
            if len(new_files) != 1:
                raise ValueError("AdminRegistryAgent may only supply page choices for a new app")
            _context_set(context_variables, "admin_page_overrides", registry)
            return f"Staged {len(model.pages)} admin page overrides for assembly."
        if not model.pages:
            return "Kept the existing admin registry unchanged."
    if repairing and not model.pages:
        raise ValueError("Admin registry repair requires the complete corrected page list")
    new_files[-1] = {"filename": registry_path, "content": yaml.safe_dump(registry, sort_keys=False)}

    existing = _context_get(context_variables, "code_files", []) or []
    if not isinstance(existing, list):
        existing = []
    if repairing:
        baseline = _context_get(context_variables, "generated_files", {}) or {}
        baseline.update({item["filename"]: item["content"] for item in existing if isinstance(item, dict) and item.get("filename")})
        admitted = validate_repair_candidate(
            context_variables,
            {item["filename"]: item["content"] for item in new_files},
            existing=baseline,
        )
        new_files = [{"filename": name, "content": content} for name, content in admitted.items()]

    merged = [item for item in existing if isinstance(item, dict) and item.get("filename") != registry_path]
    existing_names = {str(item.get("filename") or "") for item in merged}
    added = 0
    for f in new_files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        if fname and fname not in existing_names:
            merged.append(f)
            existing_names.add(fname)
            added += 1

    _context_set(context_variables, "admin_page_overrides", None)
    _context_set(context_variables, "admin_registry", registry)
    _context_set(context_variables, "code_files", merged)
    if repairing:
        mark_repair_responded(context_variables, [item["filename"] for item in new_files])

    page_count = len(registry.get("pages") or [])
    logger.info(
        "[save_admin_registry] registry saved (%d pages); %d file(s) merged into code_files",
        page_count,
        added,
    )
    return (
        f"Admin registry saved ({page_count} pages). "
        f"{added} file(s) merged into code_files."
    )


__all__ = ["REGISTRY_PATH", "materialize_admin_registry", "save_admin_registry"]

