"""Planned page hints bind only to actions that exist."""

from __future__ import annotations

from typing import Any

from factory_app.workflows.AppGenerator.tools.app_build_plan import (
    _managed_facade_route_rules,
    _normalized_owned_paths,
)
from mozaiksai.core.workflow.generator_support.code_files import planned_page_path
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    pack_owned_output_paths,
)
from mozaiksai.core.workflow.generator_support.page_plan_utils import approved_page_action_ids
from mozaiksai.core.workflow.ui_primitives import (
    get_page_ui_primitives_reading_module_data,
    get_page_ui_primitives_without_module_bindings,
)


def validate_realizable_page_data_sources(plan: dict[str, Any], context: Any) -> None:
    """Refuse a section hint whose primitive can neither load nor run its bound action.

    The live traversal of 2026-12-04 planned a notes list as a Timeline bound to
    ``note_storage/list_notes``. Timeline renders only static items, so the page
    worker could do nothing but write placeholder entries: the app saved notes
    and never showed them, and validation still passed it. Choosing the
    primitive is the planner's decision, so review names the sections and the
    primitives that load module data instead of rewriting the plan.
    Pages a selected pack writes keep the bindings its template fixes, and a
    custom React page loads records itself, so only declarative pages are checked.
    """
    static = get_page_ui_primitives_without_module_bindings()
    if not static:
        return
    pack_paths = pack_owned_output_paths(context) if context is not None else frozenset()
    errors = []
    for page in plan.get("pages") or []:
        if page.get("ui_surface") != "declarative_page" or planned_page_path(page) in pack_paths:
            continue
        for index, hint in enumerate(page.get("sections_hint") or []):
            source = hint.get("data_source")
            primitive = hint.get("primitive")
            if not isinstance(source, dict) or primitive not in static:
                continue
            section_id = hint.get("section_id_hint") or f"sections_hint[{index}]"
            errors.append(
                f"{page.get('name')} section {section_id!r} binds "
                f"{source.get('module_id')}/{source.get('action_id')} on {primitive}, which renders only static content"
            )
    if errors:
        readers = ", ".join(sorted(get_page_ui_primitives_reading_module_data()))
        raise ValueError(
            "; ".join(errors) + f". Show module records with a primitive that loads them ({readers}), "
            "or set data_source to null when the section is static."
        )


_STATUS_COMPANIONS = frozenset({"InlineEmptyState", "LoadingState", "ErrorState"})
_LIVE_TABLES = frozenset({"DataTable", "ResourceTable"})


def validate_page_status_companions(plan: dict[str, Any], context: Any) -> None:
    """Refuse a planned status section beside a live table on a list or dashboard page.

    Live run 28a (2026-12-05) planned a notes record_list with an
    InlineEmptyState section next to the DataTable bound to list_notes. The page
    worker built what the plan asked for, the bundle scan refused it (the empty
    state stays on screen after rows load), and two repair rounds could not
    clear it. A table shows its own empty, error and loading states, so the
    planner moves that copy into the table and drops the section; this is the
    same rule the bundle scan applies to the compiled page.
    """
    pack_paths = pack_owned_output_paths(context) if context is not None else frozenset()
    errors = []
    for page in plan.get("pages") or []:
        if (page.get("ui_surface") != "declarative_page" or planned_page_path(page) in pack_paths
                or page.get("page_type_hint") not in {"record_list", "analytics_dashboard"}):
            continue
        hints = [hint for hint in page.get("sections_hint") or [] if isinstance(hint, dict)]
        tables = [hint.get("section_id_hint") or hint.get("primitive") for hint in hints
                  if hint.get("primitive") in _LIVE_TABLES and isinstance(hint.get("data_source"), dict)]
        if not tables:
            continue
        for index, hint in enumerate(hints):
            if hint.get("primitive") in _STATUS_COMPANIONS:
                section_id = hint.get("section_id_hint") or f"sections_hint[{index}]"
                errors.append(
                    f"{page.get('name')} section {section_id!r} plans an unconditional {hint['primitive']} "
                    f"beside the live table {tables[0]!r}"
                )
    if errors:
        raise ValueError(
            "; ".join(errors) + ". It stays visible after the rows load, so validation refuses it. "
            "Put the empty or error copy in that table's config.empty, which the table shows only when "
            "it has no rows, rely on its built-in loading state, and remove the section."
        )


def drop_unapproved_page_data_sources(plan: dict[str, Any], context: Any) -> list[str]:
    """Remove a section hint's data_source that names no approved action.

    The live run at 0b1b740d (chat 645653f2) planned its Dashboard KPI strip on
    ``tasks/get_kpi_stats``. The approved design declared create/update/delete
    for tasks and code builds list/get; nothing declares get_kpi_stats, so page
    compilation can never bind it. Review accepted the hint, and the page task
    failed both attempts on "references unknown module/action".

    A hint naming a nonexistent action carries no decision code cannot make:
    pages bind only to the approved inventory, the same one page compilation
    enforces. So the data_source is dropped, the section keeps its primitive,
    intent and title, and the page_bundle task that owns the page is told which
    binding was removed and which actions exist. No action is constructed.

    Provider pairs that facade routing rebinds are checked at their facade, and
    pages a selected pack writes keep the bindings its template fixes. Without
    an approved design the inventory is open, so nothing is dropped.
    """
    if context is None or not context.get("design_surface_map"):
        return []
    inventory = approved_page_action_ids(context)
    routes = _managed_facade_route_rules(plan.get("capability_packs") or [], context_variables=context)
    pack_paths = pack_owned_output_paths(context)
    repairs: list[str] = []
    removed: dict[str, list[str]] = {}
    for page in plan.get("pages") or []:
        path = planned_page_path(page)
        if path in pack_paths:
            continue
        for index, hint in enumerate(page.get("sections_hint") or []):
            source = hint.get("data_source")
            if not isinstance(source, dict):
                continue
            module_id, action_id = str(source.get("module_id") or ""), str(source.get("action_id") or "")
            target = routes.get((module_id, action_id), module_id)
            if action_id in inventory.get(target, ()):
                continue
            hint["data_source"] = None
            section_id = hint.get("section_id_hint") or f"sections_hint[{index}]"
            section = f"{page.get('name')} section {section_id!r}"
            valid = (
                f"{target} declares {', '.join(inventory[target]) or 'no actions'}" if target in inventory
                else f"approved modules are {', '.join(sorted(inventory)) or 'none'}"
            )
            removed.setdefault(path, []).append(f"{section} named {module_id}/{action_id} ({valid})")
            repairs.append(f"{section}: dropped data_source '{module_id}/{action_id}', not an approved action")
    if not removed:
        return repairs
    for task in plan.get("build_tasks") or []:
        if task.get("task_type") != "page_bundle":
            continue
        lines = [line for path in _normalized_owned_paths(task) for line in removed.get(path, [])]
        if not lines:
            continue
        note = (
            "Planned data sources removed because no approved action exists: "
            + "; ".join(lines)
            + ". Bind each such section only to an action its module declares, through that "
            "action's declared output keys; do not invent actions."
        )
        message = str(task.get("initial_message") or "").rstrip()
        task["initial_message"] = "\n\n".join(part for part in (message, note) if part)
        repairs.append(f"{task.get('task_id')}: noted {len(lines)} removed page data source(s)")
    return repairs
