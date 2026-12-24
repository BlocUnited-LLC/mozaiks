"""Compile host-owned browser checks from validated record controls and data contracts."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any

import yaml

from mozaiksai.core.app_context import AppJourney, AppJourneyCatalog
from mozaiksai.core.app_context.indexer import AppContextIndex
from mozaiksai.core.app_context.journeys import RecordJourney, journey_page_bindings
from mozaiksai.core.runtime.app.page_schema import validate_page_schema
from mozaiksai.core.runtime.app.paths import APP_DATA_CONTRACT_PATH, page_schema_name
from mozaiksai.core.runtime.persistence.collection_writes import (
    canonical_write_action_id,
    canonical_write_fields,
    canonical_write_input_schema,
    record_id_field,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    canonical_read_action_id,
)

from .browser_validation import public_preview_page
from .record_browser import RecordPage, exercise

if TYPE_CHECKING:
    from .journey_validation import JourneyProbe
    from .private_records import PrivatePage


def _operations(page: RecordPage) -> Iterator[tuple[str, str, str | None, str]]:
    yield f"{page.name}-create", "create", None, "A submitted record survives reload."
    yield f"{page.name}-list", "list", None, "The table displays both persisted records."
    if page.edit_href:
        for key in (page.text_key, *sorted(page.choices)):
            yield f"{page.name}-edit-{key}", "edit", key, f"Only the selected record's {key} changes after reload."
    if page.search:
        yield f"{page.name}-search", "search", None, "A query isolates one record and clearing it restores both."


@dataclass(frozen=True)
class RecordChecks:
    pages: tuple[RecordPage, ...]
    catalog: AppJourneyCatalog
    private: tuple[PrivatePage, ...] = ()

    def benchmark_journey(self, selector: str) -> str | None:
        """Resolve from every compiled operation, including failed or unavailable checks."""
        matches = [
            key for page in self.pages for key, operation, _, _ in _operations(page)
            if operation != "list" and selector in (key, f"@unique-{operation}")
        ]
        return matches[0] if len(matches) == 1 else None

    def checks(
        self, baseline: RecordChecks | None = None, *, action_counts: dict[str, int] | None = None,
    ) -> Mapping[str, Callable[[JourneyProbe], Awaitable[bool]]]:
        if self.private:
            from .private_browser import PrivateCheck

            return {row.journey_id: PrivateCheck(self.catalog.app_id, spec)
                    for row, spec in zip(self.catalog.journeys, self.private, strict=True)}
        prior = {p.name: p for p in baseline.pages} if baseline and baseline.catalog == self.catalog else {}
        checks = {}
        for page in self.pages:
            # Seed other journeys independently of a changed create form. Keep the
            # candidate's own UI locators and only reuse still-valid enum values.
            candidate = page
            old = prior.get(page.name)
            if (old and old.create_href == page.create_href and old.text_key == page.text_key
                    and old.defaults.keys() == page.defaults.keys() and old.defaults != page.defaults
                    and all(value in page.options.get(key, {}) for key, value in old.defaults.items())):
                page = replace(page, defaults=old.defaults)
            for key, operation, name, _ in _operations(page):
                measure = partial(action_counts.__setitem__, key) if action_counts is not None else None
                checks[key] = partial(exercise, candidate if operation == "create" else page, operation, name,
                                      measure=measure)
        return checks


def _public_actions(source: str | bytes, module_id: str) -> dict[str, Any]:
    document = yaml.safe_load(source)
    module = document["module"]
    if (module["id"] != module_id or module["visibility"] != "public" or module.get("user_data_scope") is not False
            or document.get("permissions")):
        return {}
    actions = document["actions"]
    if len({item["id"] for item in actions}) != len(actions):
        return {}
    return {item["id"]: item for item in actions if not item.get("permissions") and not item.get("entitlement_gate")}


def _list_matches(action: dict[str, Any], keys: set[str], *, private: bool = False) -> bool:
    if not action or action.get("api_surface") != (None if private else "public_readonly"):
        return False
    inputs, outputs = action["input_schema"], action["output_schema"]
    query = {"page": "integer", "page_size": "integer", "search": "string"}
    props = outputs["properties"]
    return (
        set(inputs.get("required", [])) <= query.keys()
        and all(inputs["properties"].get(k, {}).get("type") == v for k, v in query.items())
        and {"items", "total"} <= set(outputs["required"])
        and props["total"]["type"] == "integer" and props["items"]["type"] == "array"
        and keys <= props["items"]["items"]["properties"].keys()
    )


def _edit(page: RecordPage, sections: list, table: dict, href: str, enums: dict) -> RecordPage:
    if table.get("selection") != "single":
        return page
    openers = [a for a in table.get("actions", []) if a.get("event_type") == "ui.modal.open"
               and a["action_type"] == "event" and a.get("requires_selection")]
    if len(openers) != 1:
        return page
    opener = openers[0]
    modals = [s for s in sections if s["primitive"] == "Modal" and s["id"] == opener["payload"]["modal_id"]]
    if len(modals) != 1 or modals[0].get("roles"):
        return page
    children = modals[0]["config"]["children"]
    if len(children) != 1 or children[0]["primitive"] != "Form" or children[0].get("roles"):
        return page
    form = children[0]["config"]
    submit = form.get("submit_action") or {}
    fields = {f["name"]: f for f in form["fields"]}
    expected = {key: "{form." + key + "}" for key in fields}
    expected[page.record_key] = "{selected_row." + page.record_key + "}"
    if (form.get("disabled") or form.get("initial_values_key") != "selected_row"
            or submit.get("action_type") != "submit" or submit.get("href") != href or not submit.get("closes_modal")
            or submit.get("payload") != expected or len(fields) != len(form["fields"])
            or set(fields) != {page.text_key, *page.defaults}
            or fields[page.text_key]["type"] not in {"text", "textarea"}):
        return page
    choices = {}
    for key in page.defaults:
        options = fields[key].get("options", [])
        labels = {o["value"]: o["label"] for o in options}
        if (fields[key]["type"] != "select" or len(labels) != len(options) or len(labels) < 2
                or set(labels) != set(enums[key])):
            return page
        choices[key] = labels
    return replace(page, edit_href=href, edit_section=children[0]["id"], edit_button=opener["label"],
                   save_label=form["submit_label"], options=choices)


def _record_page(doc: dict, module: str, collection: dict, actions: dict) -> RecordPage | None:
    sections = doc["sections"]
    forms = [s for s in sections if s["primitive"] == "Form"]
    tables = [s for s in sections if s["primitive"] == "DataTable"]
    if len(forms) != 1 or len(tables) != 1 or forms[0].get("roles") or tables[0].get("roles"):
        return None
    form, table = forms[0]["config"], tables[0]["config"]
    submit = form.get("submit_action") or {}
    prefix = f"/api/modules/{module}/"
    entity = collection["entity"]
    create_id = canonical_write_action_id(entity, "create")
    list_id = canonical_read_action_id(collection["name"], "list")
    if (submit.get("href") != prefix + create_id or table.get("api_endpoint") != prefix + list_id
            or form.get("disabled") or form.get("initial_values_key") or len(form["fields"]) != 1
            or submit.get("action_type") != "submit"
            or submit.get("requires_selection") or form["fields"][0]["type"] not in {"text", "textarea"}
            or not table.get("pagination") or table.get("pagination_mode") != "server" or table["page_size"] < 2
            or table.get("data_key") != "items" or table.get("total_key") != "total"):
        return None
    writes = canonical_write_fields(collection) or {}
    fields = {f["name"]: f for f in collection["fields"]}
    record = record_id_field(collection, list(fields))
    text = form["fields"][0]["name"]
    payload = submit["payload"]
    if (text not in fields or fields[text]["type"] != "string" or fields[text].get("enum")
            or payload.get(text) != "{form." + text + "}" or set(payload) != set(writes.get("create", ()))
            or not payload.keys() <= {column["key"] for column in table["columns"]}
            or not _list_matches(actions.get(list_id, {}), {record, *payload})):
        return None
    defaults = {key: value for key, value in payload.items() if key != text}
    enums = {key: fields[key].get("enum") or [] for key in defaults}
    if any(not isinstance(v, str) or v not in enums[k] or "{" in v or "}" in v for k, v in defaults.items()):
        return None

    def matches(action_id: str, operation: str) -> bool:
        action = actions.get(action_id, {})
        return (operation in writes and action.get("api_surface") is None
                and action.get("input_schema") == canonical_write_input_schema(
                    operation, collection["fields"], writes[operation], record))

    if not matches(create_id, "create"):
        return None
    page = RecordPage(
        name=doc["name"], route=doc["route"], create_href=prefix + create_id, list_href=prefix + list_id,
        record_key=record, text_key=text, defaults=defaults, page_size=table["page_size"],
        search=bool(table.get("search") and text in (collection.get("search_fields") or [])),
        create_section=forms[0]["id"], create_label=form["submit_label"],
    )
    update_id = canonical_write_action_id(entity, "update")
    if set(writes.get("update", ())) == set(payload) and matches(update_id, "update"):
        return _edit(page, sections, table, prefix + update_id, enums)
    return page


def compile_record_checks(files: dict[str, str | bytes], index: AppContextIndex) -> RecordChecks | None:
    """No source imports, authored test scripts, prose matching or new bundle files."""
    try:
        manifest = json.loads(files["app.json"])
        contract = json.loads(files[APP_DATA_CONTRACT_PATH])
        if (type(manifest.get("authRequired")) is not bool or manifest.get("appId") != index.app_id
                or contract.get("app_id", index.app_id) != index.app_id):
            return None
        routes = journey_page_bindings(index)
        if manifest["authRequired"]:
            from .private_records import private_pages

            specs = private_pages(files, index)
            if not 1 <= len(specs) <= 16:
                return None
            private_catalog = AppJourneyCatalog(app_id=index.app_id, journeys=tuple(
                AppJourney(
                    journey_id=f"{spec.name}-{'sharing' if spec.grant else 'private'}",
                    task=f"Verify owner access on {spec.name}",
                    starting_state="Isolated authenticated preview with distinct test accounts.",
                    success_criterion=("The selected teammate reads one record until revocation and cannot edit, grant or revoke."
                                       if spec.grant else "Only the owner can read the private records."),
                    start_route=spec.route, graph_node_ids=(routes[spec.route],),
                ) for spec in specs
            ))
            return RecordChecks((), private_catalog, specs)
        public = [
            (module, c) for module, kind, c in iter_data_contract_collections(contract)
            if kind == "module" and re.fullmatch(r"[A-Za-z0-9_-]+", module)
            and c["scope"] == "app" and c["tenancy"] == "app_wide"
            and c.get("owner_field") is None and c.get("read_grant") is None
        ]
        if not public or not routes:
            return None
        modules = {module: _public_actions(files[f"modules/{module}/module.yaml"], module)
                   for module in {owner for owner, _ in public}}
        pages: list[RecordPage] = []
        goals: list[AppJourney] = []
        for path in sorted(files):
            if not (name := page_schema_name(path)):
                continue
            schema = validate_page_schema(yaml.safe_load(files[path]), expected_name=name)
            if (schema.page_type != "record_list" or schema.shell_mode != "public"
                    or schema.route not in routes or not public_preview_page(schema)):
                continue
            doc = schema.model_dump(mode="json", exclude_none=True)
            for module, collection in public:
                if page := _record_page(doc, module, collection, modules[module]):
                    pages.append(page)
                    for key, operation, field, criterion in _operations(page):
                        if len(goals) >= 16:
                            return None
                        goals.append(RecordJourney(
                            journey_id=key, task=f"{operation} {field or 'records'} on {page.name}",
                            list_endpoint=page.list_href, create_endpoint=page.create_href,
                            submit_endpoint={"create": page.create_href, "edit": page.edit_href}.get(operation),
                            filtered=operation == "search",
                            starting_state="Isolated public preview with synthetic data.",
                            success_criterion=criterion, start_route=page.route, graph_node_ids=(routes[page.route],),
                        ))
        if goals:
            return RecordChecks(tuple(pages), AppJourneyCatalog(app_id=index.app_id, journeys=tuple(goals)))
    except (ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        return None
    return None
