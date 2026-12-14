"""Generated page actions resolve to admitted workflows and reachable module calls."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import yaml

from mozaiksai.core.runtime.app.page_schema import _CHILD_CONFIG_MODELS, _TOP_LEVEL_CONFIG_MODELS
from mozaiksai.core.workflow.context.frozen import detach

from .module_action_inventory import canonical_read_action_id
from .module_read_grants import ReadGrantAction, ReviewedPageReadGrants
from .page_data_bindings import (
    _required_properties,
    contract_key_for_endpoint,
    iter_data_bound_sections,
)

PAGE_ACTION_FIELDS = ("action", "submit_action", "cancel_action", "plan_action", "add_on_action")
# JavaScript arrays, including the renderer's selected_rows, use 32-bit length.
_MAX_ARRAY_LENGTH = 2**32 - 1


def generated_workflow_names(
    files: dict[str, str], context: Any = None, *, for_page_launch: bool = False,
) -> set[str]:
    """Read implemented workflows, optionally excluding event-only page-launch targets."""
    names: set[str] = set()
    backend_only: set[str] = set()
    for path, content in files.items():
        parts = path.replace("\\", "/").split("/")
        if len(parts) != 3 or parts[0] != "workflows" or parts[2] != "orchestrator.yaml":
            continue
        try:
            document = yaml.safe_load(content)
        except yaml.YAMLError:
            continue
        if isinstance(document, dict) and document.get("workflow_name") == parts[1]:
            names.add(parts[1])
            if document.get("workflow_startup_mode") == "BackendOnly":
                backend_only.add(parts[1])
    metadata = detach(context.get("workflow_integration_metadata")) if context is not None else None
    if isinstance(metadata, dict) and (
        metadata.get("source_artifact_version_id")
        or metadata.get("source") in {"workflow_bundle_files", "workflow_bundle_artifact"}
    ):
        for workflow in metadata.get("workflows") or []:
            name = workflow.get("workflow_name") if isinstance(workflow, dict) else None
            if isinstance(name, str) and name:
                names.add(name)
                if workflow.get("startup_mode") == "BackendOnly":
                    backend_only.add(name)
    return names - backend_only if for_page_launch else names


def generated_workflow_sequences(files: dict[str, str], context: Any = None) -> dict[str, set[str]]:
    """Read sequence membership from an actual registry or its exact pinned artifact projection."""
    from mozaiksai.core.workflow.pack.config import compose_global_pack_graph, normalize_step_groups

    content = files.get("workflows/extended_orchestration/extension_registry.json")
    if content is not None:
        registry = json.loads(content)
    else:
        metadata = detach(context.get("workflow_integration_metadata")) if context is not None else None
        source_id = metadata.get("source_artifact_version_id") if isinstance(metadata, dict) else None
        if not source_id or context.get("workflow_registry_source_artifact_version_id") != source_id:
            return {}
        registry = detach(context.get("workflow_registry"))
        if not isinstance(registry, dict):
            return {}
    graph = compose_global_pack_graph(registry)
    return {sequence.id: {workflow for group in normalize_step_groups(sequence.steps, pack=graph) for workflow in group}
            for sequence in graph.journeys}


def _actions(config: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for field in PAGE_ACTION_FIELDS:
        action = config.get(field)
        if isinstance(action, dict):
            yield field, action
    for action in config.get("actions") or []:
        if isinstance(action, dict):
            yield "actions", action
    empty = config.get("empty")
    if isinstance(empty, dict):
        for field, action in _actions(empty):
            yield f"empty.{field}", action


def _design_controls(primitive: str, config: Any, *, child: bool = False) -> Iterator[dict[str, Any]]:
    """Read only action slots supported by this primitive, even in a partial design hint."""
    models = _CHILD_CONFIG_MODELS if child else _TOP_LEVEL_CONFIG_MODELS
    model = models.get(primitive)
    if model is None or not isinstance(config, dict):
        return
    slots = {key: value for key, value in config.items() if key in model.model_fields}
    if not isinstance(slots.get("actions"), list):
        slots.pop("actions", None)
    if isinstance(slots.get("empty"), dict):
        slots["empty"] = {"action": slots["empty"].get("action")}
    for _, action in _actions(slots):
        yield action
    children = slots.get("children")
    if isinstance(children, list):
        for section in children:
            if isinstance(section, dict) and isinstance(section.get("primitive"), str):
                yield from _design_controls(section["primitive"], section.get("config"), child=True)


def design_page_write_actions(page: dict[str, Any], *, form_actions: set[tuple[str, str]]) -> list[dict[str, str]]:
    """Project canonical write controls from partial DesignDocs section configs."""
    route = page["route"]
    pairs: set[tuple[str, str]] = set()
    for section in page.get("sections") or []:
        hint = section.get("config_hint")
        if not isinstance(hint, str):
            continue
        try:
            config = json.loads(hint)
        except ValueError:
            continue  # A prose hint supplies no canonical action reference.
        if section.get("primitive") == "Form" and isinstance(config, dict) and config.get("submit_action") is None:
            source = config.get("data_source")
            if isinstance(source, dict) and set(source) == {"module_id", "action_id"}:
                pair = source["module_id"], source["action_id"]
                if all(isinstance(value, str) for value in pair) and pair in form_actions:
                    pairs.add(pair)
        for action in _design_controls(section.get("primitive", ""), config):
            if action.get("action_type") not in ("submit", "delete") or action.get("data_source") is None:
                continue
            source = action["data_source"]
            if (not isinstance(source, dict) or set(source) != {"module_id", "action_id"}
                    or any(not isinstance(value, str) or not value.strip() for value in source.values())):
                raise ValueError(f"Reviewed write on {route!r} requires data_source with exactly module_id and action_id")
            pairs.add((source["module_id"], source["action_id"]))
    return [{"module_id": module, "action_id": action} for module, action in sorted(pairs)]


def _sections(
    sections: Any, modal_ancestors: tuple[str, ...] = (), inherited_data: bool = False,
    *, selection_endpoint: str | None = None,
) -> Iterator[tuple[dict[str, Any], tuple[str, ...], bool]]:
    for section in sections if isinstance(sections, list) else []:
        if not isinstance(section, dict) or not isinstance(section.get("config"), dict):
            continue
        ancestors = modal_ancestors
        if section.get("primitive") == "Modal":
            ancestors += (str(section.get("id") or ""),)
        config = section["config"]
        endpoint = config.get("api_endpoint")
        has_data = (selection_endpoint is None or endpoint == selection_endpoint) if endpoint else inherited_data
        yield section, ancestors, has_data
        yield from _sections(config.get("children"), ancestors, has_data, selection_endpoint=selection_endpoint)


def page_workflow_binding_errors(
    document: Any, workflow_names: set[str], *, workflow_sequences: dict[str, set[str]] | None = None,
) -> list[str]:
    failures: list[str] = []
    if not isinstance(document, dict):
        return failures
    for section, _, _ in _sections(document.get("sections")):
        for _, action in _actions(section["config"]):
            if action.get("action_type") != "workflow":
                continue
            workflow = action.get("workflow_id")
            if workflow not in workflow_names:
                valid = ", ".join(sorted(workflow_names)) or "(none in the bundle)"
                failures.append(
                    f"{document.get('name') or 'page'}/{section.get('id') or '<no-id>'}: "
                    f"workflow_id '{workflow}' is not present in the page-launchable generated workflow inventory. "
                    "BackendOnly workflows require domain-event entry. "
                    f"Valid workflows: {valid}. Use an existing workflow or a typed module action."
                )
            journey = action.get("journey_id")
            if journey is None:
                continue
            sequences = workflow_sequences or {}
            if journey not in sequences:
                valid = ", ".join(sorted(sequences)) or "(none in the supplied registry)"
                failures.append(
                    f"{document.get('name') or 'page'}/{section.get('id') or '<no-id>'}: "
                    f"journey_id '{journey}' is not a declared workflow sequence. Valid sequences: {valid}."
                )
            elif workflow not in sequences[journey]:
                failures.append(
                    f"{document.get('name') or 'page'}/{section.get('id') or '<no-id>'}: "
                    f"workflow_id '{workflow}' does not belong to workflow sequence '{journey}'. "
                    f"Valid workflows: {', '.join(sorted(sequences[journey])) or '(none)'}."
                )
    return failures


def _action_payload(action: dict[str, Any]) -> dict[str, Any]:
    payload = action.get("payload")
    if isinstance(payload, list):
        return {item["key"]: item.get("value") for item in payload if isinstance(item, dict) and "key" in item}
    return payload if isinstance(payload, dict) else {}


def page_input_binding_errors(document: Any, contracts: dict[str, dict[str, Any]]) -> list[str]:
    """An explicit payload replaces the renderer's form or selected-row defaults."""
    errors = []
    for section, _, location in iter_data_bound_sections(document):
        for field, action in _actions(section["config"]):
            if action.get("action_type") not in {"submit", "delete"} or action.get("payload") is None:
                continue
            key = contract_key_for_endpoint(action.get("href"))
            if not key or key not in contracts:
                continue
            required = _required_properties(contracts[key].get("input_schema"))
            missing = required.keys() - _action_payload(action).keys()
            if missing:
                errors.append(
                    f"{location}.{field}: explicit payload for '{key}' is missing required inputs: "
                    f"{', '.join(sorted(missing))}. Bind them from the form, selected row or approved constants. "
                    "An explicit payload replaces the default values."
                )
    return errors


def _payload_references(value: Any) -> Iterator[list[str]]:
    """Token paths resolved recursively by the renderer's interpolateValue."""
    if isinstance(value, str):
        for token in re.findall(r"\{([^}]+)\}", value):
            yield [part for part in token.strip().split(".") if part]
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from _payload_references(child)


def _unbound_form_values(section: dict[str, Any], field: str, action: dict[str, Any]) -> bool:
    # A Form supplies its values only on submit. Adjacent buttons and even the
    # enclosing modal's footer receive the selected rows but no form state.
    return not (section.get("primitive") == "Form" and field == "submit_action") and any(
        parts and parts[0] in {"form", "values"} for parts in _payload_references(_action_payload(action))
    )


def _payload_selection(payload: dict[str, Any]) -> int:
    """Minimum selected row count required by the action's indexed payload references."""
    needed = 0
    for parts in _payload_references(payload):
        if parts and parts[0] in {"row", "selected_row"}:
            needed = max(needed, 1)
        if len(parts) > 1 and parts[0] == "selected_rows" and parts[1].isdecimal():
            index = parts[1]
            if len(index) > 10 or not index.isascii() or (len(index) > 1 and index.startswith("0")):
                return _MAX_ARRAY_LENGTH + 1
            needed = max(needed, int(index) + 1)
    return needed


def _control_selection(
    section: dict[str, Any], field: str, action: dict[str, Any], *, has_data: bool, inherited: int,
    require_selected_row_prefill: bool,
) -> int | None:
    """Maximum selectable row count. None means the control cannot fire."""
    primitive, config = section.get("primitive"), section["config"]
    if primitive == "Form" and field == "submit_action":
        needs_row = require_selected_row_prefill and config.get("initial_values_key") == "selected_row"
        if config.get("disabled") or (needs_row and not inherited):
            return None
    if primitive == "PricingCatalog":
        rows = config.get("plans" if field == "plan_action" else "add_ons")
        # A catalog button passes its own item. Static arrays override fetched arrays.
        has_items = bool(rows) if isinstance(rows, list) else has_data
        return 1 if has_items else None
    if primitive in {"DataTable", "ResourceTable"}:
        # The table passes its local selection even inside a modal. Empty-state actions pass [].
        selection = config.get("selection")
        available = 0
        if field == "actions" and has_data and selection not in (None, "none"):
            available = _MAX_ARRAY_LENGTH if selection == "multi" else 1
            if config.get("pagination"):
                # Changing page clears selection. In client mode each sortable
                # column can expose two more orderings without clearing it.
                page_size = config.get("page_size") or 20
                orderings = 1
                if config.get("pagination_mode") != "server":
                    orderings += 2 * sum(
                        1 for col in config.get("columns") or []
                        if isinstance(col, str) or (isinstance(col, dict) and col.get("sortable"))
                    )
                if type(page_size) is int:
                    available = min(available, page_size * orderings)
        if field == "actions" and action.get("requires_selection") and not available:
            return None
        return available
    return inherited


def _reachable_page_controls(
    pages: list[Any], *, include_reads: bool, require_selected_row_prefill: bool, selection_endpoint: str | None = None,
) -> Iterator[tuple[Any, dict[str, Any], str, dict[str, Any], int]]:
    for page in pages:
        if not isinstance(page, dict):
            continue
        sections = list(_sections(page.get("sections")))
        source_sections = {id(section) for section, _, bound in _sections(
            page.get("sections"), selection_endpoint=selection_endpoint,
        ) if bound} if selection_endpoint else set()
        # A modal receives the actual opener's selected_rows on every open.
        # Preserve distinct inherited states: the best path alone cannot prove all are safe.
        opened: dict[str, set[int]] = {
            str(section["id"]): {0} for section, _, _ in sections
            if section.get("primitive") == "Modal" and section["config"].get("open") is True
        }
        visited: set[tuple[int, int]] = set()
        while True:
            size = len(visited)
            for index, (section, ancestors, has_data) in enumerate(sections):
                if any(modal not in opened for modal in ancestors):
                    continue
                inherited_states = tuple(opened[ancestors[-1]]) if ancestors else (0,)
                for inherited in inherited_states:
                    if (index, inherited) in visited:
                        continue
                    visited.add((index, inherited))
                    config = section["config"]
                    if include_reads:
                        yield config.get("api_endpoint"), section, "api_endpoint", {}, inherited
                    for action_field, action in _actions(config):
                        selection = _control_selection(
                            section, action_field, action, has_data=has_data, inherited=inherited,
                            require_selected_row_prefill=require_selected_row_prefill and not selection_endpoint,
                        )
                        if selection is None:
                            continue
                        if selection_endpoint:
                            # Tables replace the inherited rows, even when opened
                            # inside a selected modal. Toolbar actions also run with zero rows.
                            if section.get("primitive") == "PricingCatalog" or (
                                section.get("primitive") in {"DataTable", "ResourceTable"}
                                and (id(section) not in source_sections or not action.get("requires_selection"))
                            ):
                                selection = 0
                        payload = _action_payload(action)
                        if action.get("action_type") in {"submit", "delete"}:
                            if not _unbound_form_values(section, action_field, action) and (
                                selection_endpoint or selection >= _payload_selection(payload)
                            ):
                                yield action.get("href"), section, action_field, action, selection
                        elif action.get("action_type") == "event" and action.get("event_type") == "ui.modal.open":
                            modal = payload.get("modal_id")
                            if isinstance(modal, str):
                                opened.setdefault(modal, set()).add(selection)
            if len(visited) == size:
                break


def reachable_page_action_keys(
    pages: list[Any], *, include_reads: bool = True, require_selected_row_prefill: bool = False,
) -> set[str]:
    """Collect reachable controls; reviewed edits can also require a row to prefill the form."""
    return {endpoint.removeprefix("/api/modules/") for endpoint, *_ in _reachable_page_controls(
        pages, include_reads=include_reads, require_selected_row_prefill=require_selected_row_prefill,
    ) if isinstance(endpoint, str) and endpoint.startswith("/api/modules/") and len(endpoint.split("/")) == 5}


def _bound_grant_payload(section: dict[str, Any], field: str, action: dict[str, Any], grant: ReadGrantAction) -> bool:
    payload = _action_payload(action)
    record = payload.get(grant.record_key)
    row_tokens = {f"{{{source}.{grant.record_key}}}" for source in ("selected_row", "row", "selected_rows.0")}
    if not isinstance(record, str) or record not in row_tokens:
        return False
    if not grant.assign:
        return set(payload) == {grant.record_key}
    if set(payload) != {grant.record_key, "reader_user_id"} or section.get("primitive") != "Form" or field != "submit_action":
        return False
    recipient = payload["reader_user_id"]
    for input_field in section["config"].get("fields") or []:
        if not isinstance(input_field, dict):
            continue
        name = input_field.get("name")
        if not name or recipient not in (f"{{form.{name}}}", f"{{values.{name}}}"):
            continue
        if input_field.get("type") in {"text", "email", "textarea", "password"}:
            return True
        if input_field.get("type") == "select" and any(
            isinstance(option, dict) and isinstance(option.get("value"), str) and option["value"].strip()
            for option in input_field.get("options") or []
        ):
            return True
    return False


def validate_page_read_grants(
    document: dict[str, Any], route: str, placements: ReviewedPageReadGrants, path: str,
) -> None:
    """Require usable selected-record controls for the route's reviewed native grants."""
    approved = placements.by_route.get(route, {})
    known = {f"/api/modules/{key}" for key in placements.known_actions}
    emitted: dict[str, set[int]] = {}
    failures = []
    for section, _, _ in _sections(document.get("sections")):
        for _, action in _actions(section["config"]):
            href = action.get("href")
            if isinstance(href, str) and href in known and action.get("action_type") in {"submit", "delete"}:
                key = href.removeprefix("/api/modules/")
                if key not in approved:
                    failures.append(f"native record-sharing control {key} is not reviewed on route {route!r}")
                emitted.setdefault(key, set()).add(id(action))
    for key, grant in approved.items():
        module, _ = key.split("/")
        source = f"/api/modules/{module}/{canonical_read_action_id(grant.collection, 'list')}"
        bound: set[int] = set()
        unsafe: set[int] = set()
        for endpoint, section, field, action, selected in _reachable_page_controls(
            [document], include_reads=False, require_selected_row_prefill=True, selection_endpoint=source,
        ):
            if endpoint == f"/api/modules/{key}":
                usable = selected and _bound_grant_payload(section, field, action, grant)
                (bound if usable else unsafe).add(id(action))
        if not bound or unsafe or emitted.get(key, set()) - bound:
            recipient = " and reader_user_id from an editable field on the submitting Form" if grant.assign else ""
            failures.append(f"{key} requires a reachable control with {grant.record_key} from a selected row of "
                            f"{source}{recipient}")
    if failures:
        raise ValueError(f"{path}: " + "; ".join(failures))


def planned_page_writes(pages: list[dict[str, Any]], context: Any = None) -> dict[str, set[str]]:
    """Read the code-owned plan projection; older plans can use their bound DesignDocs review."""
    declarative = [page for page in pages if page.get("ui_surface") != "custom_react_page" and page.get("route")]
    reviewed = {}
    if any("required_write_actions" not in page for page in declarative) and context is not None and (
        context.get("design_docs_build_artifact") or context.get("design_docs_artifact")
    ):
        from .design_access_policy import resolve_reviewed_page_writes

        reviewed = resolve_reviewed_page_writes(context)
    by_route: dict[str, set[str]] = {}
    for page in declarative:
        route = page["route"]
        actions = page.get("required_write_actions", reviewed.get(route))
        if actions:
            by_route[route] = {f"{action['module_id']}/{action['action_id']}" for action in actions}
    return by_route


def validate_required_page_writes(
    content: str, route: str, expected_by_route: dict[str, set[str]], path: str, *, identity_validated: bool = False,
    read_grants: ReviewedPageReadGrants | None = None,
) -> None:
    """Compare a materialized page with the reviewed writes for its approved route."""
    expected = expected_by_route.get(route)
    if not expected and not (read_grants and read_grants.known_actions):
        return
    if not identity_validated:
        # Exact export snapshots can contain overlays applied after worker admission.
        from .page_plan_utils import validate_planned_page

        validate_planned_page(content, {"route": route}, path)
    document = yaml.safe_load(content)
    if read_grants and read_grants.known_actions:
        validate_page_read_grants(document, route, read_grants, path)
    if not expected:
        return
    endpoints = {f"/api/modules/{key}" for key in expected}
    for section, modals, _ in _sections(document.get("sections") if isinstance(document, dict) else None):
        config = section["config"]
        for field, control in _actions(config):
            if (control.get("action_type") in {"submit", "delete"} and control.get("href") in endpoints
                    and _unbound_form_values(section, field, control)):
                raise ValueError(
                    f"{path}: {section.get('id')!r} {field} uses form values outside a Form submit_action. "
                    "Bind the write to the editable Form's submit_action; a modal footer has no form values."
                )
        if section.get("primitive") != "Form" or config.get("initial_values_key") != "selected_row":
            continue
        action = config.get("submit_action") or {}
        if action.get("href") not in endpoints or config.get("disabled"):
            continue
        if not modals:
            raise ValueError(
                f"{path}: form {section.get('id')!r} needs the selected record. Place it in a modal "
                "opened by an action on the selectable table so the renderer can pass the row."
            )
        for value in _action_payload(action).values():
            if isinstance(value, str) and re.fullmatch(r"selected_row(?:\.[\w-]+)+", value):
                raise ValueError(
                    f"{path}: form {section.get('id')!r} submits the literal text {value!r}. "
                    f"Use {{{value}}} to send the selected record's field value."
                )
    missing = expected - reachable_page_action_keys([document], include_reads=False, require_selected_row_prefill=True)
    if missing:
        raise ValueError(
            f"{path}: route {route!r} is missing reachable write controls for {', '.join(sorted(missing))}. "
            "Add a reachable submit or delete control on this page with the matching "
            "data_source {module_id, action_id} for each missing action."
        )


def page_refresh_binding_errors(document: Any) -> list[str]:
    """A table refresh names a real fetch target; its payload is not a query API."""
    if not isinstance(document, dict):
        return []
    candidates: dict[str, int] = {}
    for section, contract_key, _ in iter_data_bound_sections(document):
        if (section.get("primitive") in {"DataTable", "ResourceTable"}
                and (contract_key or section["config"].get("api_endpoint"))):
            name = section.get("id")
            if isinstance(name, str):
                candidates[name] = candidates.get(name, 0) + 1
    targets = sorted(name for name, count in candidates.items() if count == 1)
    errors: list[str] = []
    for section, _, _ in _sections(document.get("sections")):
        for field, action in _actions(section["config"]):
            if action.get("action_type") != "event" or action.get("event_type") != "ui.datatable.refresh":
                continue
            payload = action.get("payload") or {}
            if isinstance(payload, list):
                payload = {entry.get("key"): entry.get("value") for entry in payload if isinstance(entry, dict)}
            extra = sorted(str(key) for key in payload if key != "component_id") if isinstance(payload, dict) else []
            target = payload.get("component_id") if isinstance(payload, dict) else None
            if not isinstance(target, str) or target not in targets or extra or not isinstance(payload, dict):
                unsupported = f" Unsupported fields: {', '.join(extra)}." if extra else ""
                errors.append(
                    f"{document.get('name') or 'page'}/{section.get('id') or '<no-id>'}.{field}: "
                    "ui.datatable.refresh requires only payload.component_id naming a bound table on this page. "
                    f"Valid targets: {', '.join(targets) or '(none)'}.{unsupported} "
                    "Refresh reloads the existing query; form fields and filters are not query bindings. "
                    "Use supported table controls or the approved custom_react_page contract for custom query state."
                )
    return errors
