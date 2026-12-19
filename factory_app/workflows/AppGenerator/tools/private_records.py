"""Bind authenticated record journeys to declared owner-scoped actions and visible controls."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import yaml

from mozaiksai.core.app_context.indexer import AppContextIndex
from mozaiksai.core.app_context.journeys import journey_page_bindings
from mozaiksai.core.runtime.app.auth_contract import (
    validate_app_auth_contract,
    validate_app_auth_route_bindings,
)
from mozaiksai.core.runtime.app.module_loader import ModuleDefinition
from mozaiksai.core.runtime.app.page_schema import PageSchemaValidationError, validate_page_schema
from mozaiksai.core.runtime.app.paths import (
    APP_AUTH_CONFIG_PATH,
    APP_DATA_CONTRACT_PATH,
    page_schema_name,
)
from mozaiksai.core.runtime.persistence.collection_writes import (
    canonical_write_action_id,
    canonical_write_fields,
    canonical_write_input_schema,
    entity_identifier,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.workflow.generator_support.data_contract_fields import (
    generated_record_key,
    read_lookup_field,
)
from mozaiksai.core.workflow.generator_support.module_action_inventory import (
    canonical_read_action_id,
)
from mozaiksai.core.workflow.generator_support.module_read_grants import ReadGrantAction
from mozaiksai.core.workflow.generator_support.page_action_bindings import (
    reachable_page_action_keys,
)


@dataclass(frozen=True)
class PrivateForm:
    section: str
    opener: str
    submit: str
    href: str
    fields: tuple[str, ...]


@dataclass(frozen=True)
class PrivatePage:
    name: str
    route: str
    list_href: str
    get_href: str
    record_key: str
    page_size: int
    create: PrivateForm
    edit: PrivateForm | None = None
    grant: PrivateForm | None = None
    revoke_href: str = ""
    revoke_label: str = ""


def _form(sections: list[dict], controls: list[dict], href: str, fields: tuple[str, ...], key: str = "") -> PrivateForm:
    # Match the actual modal target and selected row, never control text or position.
    (modal,) = (
        section for section in sections if section["primitive"] == "Modal"
        and any(child["primitive"] == "Form" and child["config"].get("submit_action", {}).get("href") == href
                for child in section["config"]["children"])
    )
    (child,) = modal["config"]["children"]
    form = child["config"]
    submit = form["submit_action"]
    (opener,) = (a for a in controls if a.get("payload") == {"modal_id": modal["id"]})
    payload = {name: "{form." + name + "}" for name in fields}
    if key:
        payload[key] = "{selected_row." + key + "}"
    if (opener["action_type"] != "event" or opener.get("event_type") != "ui.modal.open" or opener.get("href")
            or opener["requires_selection"] != bool(key) or not opener["label"].strip()
            or child.get("roles") or form["disabled"] or not form["submit_label"].strip()
            or form.get("initial_values_key") != ("selected_row" if key else None)
            or submit["action_type"] != "submit" or submit["requires_selection"] or not submit["closes_modal"]
            or submit.get("payload") != payload or not re.fullmatch(r"[A-Za-z0-9_-]+", child["id"])
            or not fields or len(form["fields"]) != len(fields)
            or {f["name"] for f in form["fields"] if f["type"] in {"text", "textarea"}} != set(fields)):
        raise ValueError("Unsupported record form")
    return PrivateForm(child["id"], opener["label"], form["submit_label"], href, fields)


def _item_matches(output: dict, keys: set[str], *, many: bool = False) -> bool:
    item = output["properties"]["items"]["items"] if many else output["properties"]["item"]
    return (output["type"] == "object" and (many or "item" in output["required"])
            and item["type"] == "object" and keys <= set(item["required"])
            and all(item["properties"][k]["type"] == "string" for k in keys))


def _bind(doc: dict, table: dict, module: ModuleDefinition, collection: dict) -> PrivatePage | None:
    from .record_checks import _list_matches

    actions = {a.id: a for a in module.actions}
    if (module.permissions or module.module.visibility != "private" or module.module.owner != "app"
            or not module.module.user_data_scope):
        return None
    prefix = f"/api/modules/{module.module.id}/"
    reachable = reachable_page_action_keys([doc], require_selected_row_prefill=True)

    def action(name: str, *, control: bool = True) -> dict:
        a = actions[name]
        if (a.handler_method != name or a.api_surface is not None or a.permissions or a.entitlement_gate
                or (control and f"{module.module.id}/{name}" not in reachable)):
            raise ValueError("Expected a private record action")
        return a.model_dump()

    sections = doc["sections"]
    (header,) = (s["config"] for s in sections if s["primitive"] == "PageHeader")
    controls = table.get("actions", [])
    labels = [a["label"] for a in [*header["actions"], *controls]]
    writes = canonical_write_fields(collection) or {}
    fields = {f["name"]: f for f in collection["fields"]}
    key = generated_record_key(collection)
    keys = {key, "user_id", *writes["create"]}
    if (read_lookup_field(collection) != key or len(fields) != len(collection["fields"])
            or len({s["id"] for s in sections}) != len(sections) or len(labels) != len(set(labels))
            or ("update" in writes and table.get("selection") != "single")
            or not table["pagination"] or table["pagination_mode"] != "server" or table["page_size"] < 2
            or table.get("data_key") != "items" or table.get("total_key") != "total"
            or not set(writes["create"]) <= {c["key"] for c in table["columns"]}
            or not set(writes.get("update", ())) <= set(writes["create"])
            or any(fields[k]["type"] != "string" or fields[k].get("enum")
                   or not re.fullmatch(r"[A-Za-z0-9_-]+", k) for k in keys if k != "_id")):
        return None
    listing = action(canonical_read_action_id(collection["name"], "list"))
    get_id = canonical_read_action_id(collection["name"], "get")
    detail = action(get_id, control=False)
    if (not _list_matches(listing, keys, private=True) or not _item_matches(listing["output_schema"], keys, many=True)
            or listing["input_schema"].get("type") != "object"
            or listing["input_schema"].get("additionalProperties") is not False
            or set(listing["input_schema"]["properties"]) != {"page", "page_size", "search"}
            or detail["input_schema"] != {"type": "object", "properties": {"id": {"type": "string"}},
                                          "required": ["id"], "additionalProperties": False}
            or not _item_matches(detail["output_schema"], keys)):
        return None

    def write(operation: str) -> PrivateForm:
        action_id = canonical_write_action_id(collection["entity"], operation)
        declaration = action(action_id)
        names = writes[operation]
        if (declaration["input_schema"] != canonical_write_input_schema(operation, collection["fields"], names, key)
                or not _item_matches(declaration["output_schema"], keys)):
            raise ValueError("Mutation does not match the collection contract")
        if operation == "create":
            return _form(sections, header["actions"], prefix + action_id, names)
        return _form(sections, controls, prefix + action_id, names, key)

    create = write("create")
    edit = write("update") if "update" in writes else None
    grant = None
    revoke_href = revoke_label = ""
    entity = entity_identifier(collection["entity"])
    if collection.get("read_grant") == "verified_teammate":
        if not edit or key == "reader_user_id":
            return None
        for assign, verb in ((True, "grant"), (False, "revoke")):
            name = f"{verb}_{entity}_read"
            expected: dict = {}
            ReadGrantAction(name, collection["name"], key, assign).close_declaration(expected)
            declared = action(name)
            if any(declared[k] != expected[k] for k in ("input_schema", "output_schema", "ask_context_safe")):
                return None
            if assign:
                grant = _form(sections, controls, prefix + name, ("reader_user_id",), key)
            else:
                revoke_href = prefix + name
                (revoke,) = (a for a in controls if a.get("href") == revoke_href)
                if (revoke["action_type"] != "submit" or not revoke["requires_selection"]
                        or revoke.get("payload") != {key: "{selected_row." + key + "}"} or not revoke["label"].strip()):
                    return None
                revoke_label = revoke["label"]
    elif {f"{module.module.id}/{verb}_{entity}_read" for verb in ("grant", "revoke")} & reachable:
        return None
    return PrivatePage(doc["name"], doc["route"], table["api_endpoint"], prefix + get_id, key, table["page_size"],
                       create, edit, grant, revoke_href, revoke_label)


def private_pages(files: dict[str, str | bytes], index: AppContextIndex) -> tuple[PrivatePage, ...]:
    """Only compile controls whose app, route, module, collection and actions agree."""
    try:
        manifest = json.loads(files["app.json"])
        contract = json.loads(files[APP_DATA_CONTRACT_PATH])
        auth = validate_app_auth_contract(yaml.safe_load(files[APP_AUTH_CONFIG_PATH]))
        entries = json.loads(files["ui/route_manifest.json"])["pages"]
        validate_app_auth_route_bindings(auth, entries)
        if (manifest.get("authRequired") is not True or auth.authorization.roles
                or manifest["appId"] != index.app_id or contract.get("app_id", index.app_id) != index.app_id):
            return ()
        routes = journey_page_bindings(index)
        collections = {}
        for owner, kind, c in iter_data_contract_collections(contract):
            if (kind != "module" or not re.fullmatch(r"[A-Za-z0-9_-]+", owner)
                    or c["scope"] != "app" or c["tenancy"] != "per_user" or c.get("owner_field") != "user_id"
                    or c.get("read_grant") not in {None, "verified_teammate"}):
                continue
            endpoint = f"/api/modules/{owner}/{canonical_read_action_id(c['name'], 'list')}"
            if endpoint in collections:
                return ()
            collections[endpoint] = owner, c
        pages = []
        for path in sorted(files):
            if not (name := page_schema_name(path)):
                continue
            schema = validate_page_schema(yaml.safe_load(files[path]), expected_name=name)
            meta = schema.meta
            if (schema.page_type not in {"record_list", "activity_feed"} or schema.route not in routes
                    or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]*", schema.route)
                    or schema.roles or not meta or meta.requiresAuth is not True or meta.routeAuth or meta.requiresRole
                    or "public" in (schema.shell_mode, meta.shellMode) or any(s.roles for s in schema.sections)):
                continue
            overrides = [entry.get("meta", {}) for entry in entries if entry["path"] == schema.route]
            if any(m.get("requiresAuth") is not True or m.get("shellMode") == "public"
                   or any(m.get(k) for k in ("requiresRole", "requiredRole", "roles", "routeAuth")) for m in overrides):
                continue
            doc = schema.model_dump(mode="json", exclude_none=True)
            tables = [s["config"] for s in doc["sections"] if s["primitive"] == "DataTable"]
            if len(tables) != 1 or tables[0].get("api_endpoint") not in collections:
                continue
            owner, collection = collections[tables[0]["api_endpoint"]]
            module = ModuleDefinition.model_validate(yaml.safe_load(files[f"modules/{owner}/module.yaml"]))
            if module.module.id == owner and (page := _bind(doc, tables[0], module, collection)):
                pages.append(page)
        return tuple(pages)
    except (ValueError, TypeError, KeyError, AttributeError, PageSchemaValidationError, yaml.YAMLError):
        return ()
