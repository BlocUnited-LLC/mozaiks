"""Exercise private record binding with a library, independent of the generated app."""

import json
from pathlib import Path

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools.private_records import PrivateForm, private_pages
from mozaiksai.core.app_context import index_file_map
from mozaiksai.core.runtime.app.auth_contract import (
    app_auth_route_entries,
    validate_app_auth_contract,
)
from mozaiksai.core.runtime.persistence.collection_writes import canonical_write_input_schema
from mozaiksai.core.workflow.generator_support.module_read_grants import ReadGrantAction

PAGE = "ui/pages/books.yaml"
MODULE = "modules/library/module.yaml"
DATA = "data/contract.json"
ENDPOINT = "/api/modules/library/"
COLLECTION = ("surfaces", 0, "collections", 0)
FORM = ("config", "children", 0, "config")


def private_bundle(*, sharing: bool = True, edit: bool = True, synopsis: bool = True) -> dict[str, str]:
    editable = ["title", "synopsis"] if synopsis else ["title"]
    columns = ["book_id", "user_id", "app_id", *editable]
    fields = [{"name": k, "type": "string", "required": True} for k in columns]
    operations = ["create", "update"] if edit else ["create"]
    ownership = {"surface_id": "library", "surface_kind": "module"}
    collection = {
        "name": "books", "entity": "Book", "scope": "app", "tenancy": "per_user", "owner_field": "user_id",
        "ownership": ownership, "fields": fields, "search_by": "book_id",
        "indexes": [{"keys": [{"field": k, "order": 1} for k in ("user_id", "app_id", "book_id")], "unique": True}],
        "lifecycle": {"write_mode": "module_action", "migration_policy": "additive_only",
                      "module_writes": [{"operation": op, "fields": editable} for op in operations]},
    }
    row = {"type": "object", "properties": {k: {"type": "string"} for k in columns}, "required": columns}
    single = {"type": "object", "properties": {"item": row}, "required": ["item"]}
    actions = [
        {"id": "list_books", "description": "List", "handler_method": "list_books",
         "input_schema": {"type": "object", "additionalProperties": False, "properties": {
             "page": {"type": "integer"}, "page_size": {"type": "integer"}, "search": {"type": "string"}}},
         "output_schema": {"type": "object", "properties": {"items": {"type": "array", "items": row},
                            "total": {"type": "integer"}}, "required": ["items", "total"]}},
        {"id": "get_books", "description": "View", "handler_method": "get_books",
         "input_schema": {"type": "object", "additionalProperties": False,
                          "properties": {"id": {"type": "string"}}, "required": ["id"]},
         "output_schema": single},
    ]
    header = {"title": "Library", "actions": []}
    table: dict = {
        "api_endpoint": ENDPOINT + "list_books", "data_key": "items", "total_key": "total", "page_size": 10,
        "pagination": True, "pagination_mode": "server", "selection": "single", "actions": [],
        "columns": [{"key": k, "label": k.title()} for k in editable],
    }
    sections = [{"id": "heading", "primitive": "PageHeader", "config": header},
                {"id": "library", "primitive": "DataTable", "config": table}]
    selection = {"book_id": "{selected_row.book_id}"}

    def modal(name, label, keys, selected):
        controls = table if selected else header
        controls["actions"].append({
            "id": "open-" + name, "label": label, "action_type": "event", "event_type": "ui.modal.open",
            "payload": {"modal_id": name}, "requires_selection": selected,
        })
        form = {
            "fields": [{"name": k, "label": k.title(), "type": "textarea" if k == "synopsis" else "text"} for k in keys],
            "submit_label": "Save", "submit_action": {
                "id": "submit-" + name, "label": "Save", "action_type": "submit", "href": ENDPOINT + name,
                "payload": {**(selection if selected else {}), **{k: "{form." + k + "}" for k in keys}},
            },
        }
        if selected:
            form["initial_values_key"] = "selected_row"
        child = {"id": name + "-form", "primitive": "Form", "config": form}
        sections.append({"id": name, "primitive": "Modal", "config": {"title": label, "children": [child]}})

    for op in operations:
        name = op + "_book"
        actions.append({"id": name, "description": op, "handler_method": name,
                        "input_schema": canonical_write_input_schema(op, fields, editable, "book_id"),
                        "output_schema": single})
        modal(name, "Add" if op == "create" else "Revise", editable, op != "create")
    if sharing:
        collection["read_grant"] = "verified_teammate"
        fields.append({"name": "granted_to_user_id", "type": "string", "required": False, "nullable": True})
        for name in ("grant_book_read", "revoke_book_read"):
            action: dict = {}
            ReadGrantAction(name, "books", "book_id", name == "grant_book_read").close_declaration(action)
            actions.append(action)
        modal("grant_book_read", "Lend", ["reader_user_id"], True)
        table["actions"].append({"id": "cancel", "label": "Return", "action_type": "submit",
                                 "href": ENDPOINT + "revoke_book_read", "payload": selection, "requires_selection": True})
    auth = yaml.safe_load((Path(__file__).parents[1] / "factory_app/app/config/auth.yaml").read_text(encoding="utf-8"))
    auth["routes"]["post_login_default"] = "/books"
    documents = {
        "app.json": {"appId": "library", "appName": "Library", "authRequired": True, "startup": {"landing_spot": "/books"}},
        "config/auth.yaml": auth,
        "ui/route_manifest.json": {"pages": app_auth_route_entries(validate_app_auth_contract(auth))},
        DATA: {"version": "1", "app_id": "library", "surfaces": [{**ownership, "collections": [collection]}]},
        MODULE: {"schema_version": "mozaiks.module.v1", "module": {"id": "library", "handler": "backend.handler:Library",
                 "owner": "app", "visibility": "private", "user_data_scope": True}, "actions": actions},
        PAGE: {"schema_version": "mozaiks.app_page.v1", "name": "books", "route": "/books", "title": "Library",
               "page_type": "record_list", "shell_mode": "standard", "layout": "full-width", "meta": {"requiresAuth": True},
               "sections": sections},
    }
    return {path: json.dumps(doc) if path.endswith(".json") else yaml.safe_dump(doc, sort_keys=False)
            for path, doc in documents.items()}


def _bind(files):
    index = index_file_map(app_id="library", artifact_version_id="candidate", file_map=files)
    return private_pages(files, index)


@pytest.mark.parametrize(("sharing", "edit"), [(False, False), (False, True), (True, True)])
def test_private_forms_follow_active_controls(sharing, edit):
    page, = _bind(private_bundle(sharing=sharing, edit=edit))
    assert (page.name, page.route, page.page_size, page.record_key) == ("books", "/books", 10, "book_id")
    assert (page.list_href, page.get_href) == (ENDPOINT + "list_books", ENDPOINT + "get_books")
    assert page.create == PrivateForm("create_book-form", "Add", "Save", ENDPOINT + "create_book", ("title", "synopsis"))
    assert bool(page.edit) is edit
    if edit:
        assert page.edit == PrivateForm("update_book-form", "Revise", "Save", ENDPOINT + "update_book", page.create.fields)
    if sharing:
        assert page.grant == PrivateForm("grant_book_read-form", "Lend", "Save", ENDPOINT + "grant_book_read",
                                         ("reader_user_id",))
        assert (page.revoke_href, page.revoke_label) == (ENDPOINT + "revoke_book_read", "Return")
    else:
        assert (page.grant, page.revoke_href, page.revoke_label) == (None, "", "")


def test_sharing_requires_edit():
    assert not _bind(private_bundle(edit=False))


def test_single_field_private_page_with_no_grants():
    page, = _bind(private_bundle(sharing=False, synopsis=False))
    assert page.create.fields == ("title",)
    assert page.edit and page.edit.fields == page.create.fields
    assert not page.grant


@pytest.mark.parametrize(("path", "keys", "value"), [
    ("app.json", ("authRequired",), False),
    ("config/auth.yaml", ("auth_required",), False),
    ("ui/route_manifest.json", ("pages",), []),
    (DATA, ("app_id",), "another"),
    (DATA, (*COLLECTION, "owner_field"), "account"),
    (DATA, (*COLLECTION, "search_by"), "title"),
    (DATA, (*COLLECTION, "read_grant"), None),
    (DATA, (*COLLECTION, "tenancy"), "app_wide"),
    (DATA, (*COLLECTION, "lifecycle", "module_writes", 0, "fields"), ["title"]),
    (MODULE, ("module", "user_data_scope"), False),
    (MODULE, ("module", "visibility"), "public"),
    (MODULE, ("module", "id"), "another"),
    (MODULE, ("actions", 0, "api_surface"), "public_readonly"),
    (MODULE, ("actions", 1, "input_schema", "additionalProperties"), True),
    (MODULE, ("actions", 1, "output_schema", "required"), []),
    (MODULE, ("actions", 2, "permissions"), ["books.write"]),
    (MODULE, ("actions", 3, "entitlement_gate"), "premium"),
    (MODULE, ("actions", 4, "input_schema", "required"), ["book_id"]),
    (MODULE, ("actions", 5, "handler_method"), "grant_book_read"),
    (PAGE, ("meta", "requiresAuth"), False),
    (PAGE, ("meta", "requiresRole"), "manager"),
    (PAGE, ("sections", 0, "roles"), ["manager"]),
    (PAGE, ("sections", 1, "config", "selection"), "multi"),
    (PAGE, ("sections", 1, "config", "actions", 1, "requires_selection"), False),
    (PAGE, ("sections", 1, "config", "actions", 1, "label"), "Revise"),
    (PAGE, ("sections", 2, "id"), "update_book"),
    (PAGE, ("sections", 1, "config", "actions", 2, "payload", "book_id"), "fixed"),
    (PAGE, ("sections", 2, *FORM, "disabled"), True),
    (PAGE, ("sections", 2, *FORM, "submit_action", "href"), ENDPOINT + "create_book?test=1"),
    (PAGE, ("sections", 3, *FORM, "initial_values_key"), "another"),
    (PAGE, ("sections", 4, *FORM, "submit_action", "payload", "reader_user_id"), "fixed"),
])
def test_unverified_private_controls_are_not_exercised(path, keys, value):
    files = private_bundle()
    document = node = yaml.safe_load(files[path])
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value
    files[path] = json.dumps(document)
    assert _bind(files) == ()


def test_ambiguous_actions_are_not_exercised():
    files = private_bundle()
    module = yaml.safe_load(files[MODULE])
    module["actions"].append(module["actions"][2])
    files[MODULE] = yaml.safe_dump(module)
    assert not _bind(files)
