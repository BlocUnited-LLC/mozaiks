"""Compile public record journeys from rendered contracts in a second domain."""

import json
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from factory_app.workflows.AppGenerator.tools import (
    browser_validation,
    journey_validation,
    record_browser,
    record_checks,
)
from mozaiksai.core.app_context import AppJourney, AppJourneyCatalog, index_file_map
from mozaiksai.core.app_context.journeys import journey_page_bindings
from mozaiksai.core.runtime.persistence.collection_writes import canonical_write_input_schema
from tests.test_factory_journey_validation import _context, _validate

PAGE = "ui/pages/books.yaml"
MODULE = "modules/library/module.yaml"
DATA = "data/contract.json"
ENDPOINT = "/api/modules/library/"
IDS = {"books-create", "books-list", "books-edit-name", "books-edit-stage", "books-search"}
COLLECTION = ("surfaces", 0, "collections", 0)


@pytest.fixture
def documents():
    stages = ["available", "reserved"]
    fields = [
        {"name": "book_id", "type": "string", "required": True},
        {"name": "name", "type": "string", "required": True},
        {"name": "stage", "type": "string", "required": True, "enum": stages},
    ]
    editable = ["name", "stage"]
    collection = {
        "name": "books", "entity": "Book", "scope": "app", "tenancy": "app_wide", "owner_field": None,
        "ownership": {"surface_id": "library", "surface_kind": "module"},
        "fields": fields, "search_fields": ["name"], "search_by": "book_id",
        "indexes": [{"keys": [{"field": "book_id", "order": 1}], "unique": True}],
        "lifecycle": {"write_mode": "module_action", "migration_policy": "additive_only",
                      "module_writes": [{"operation": op, "fields": editable} for op in ("create", "update")]},
    }
    row = {"type": "object", "properties": {"book_id": {"type": "string"}, "name": {"type": "string"},
                                           "stage": {"type": "string", "enum": stages}}, "required": ["book_id", *editable]}
    actions = [
        {"id": f"{op}_book", "description": f"{op} a book", "handler_method": f"{op}_book",
         "api_surface": None, "permissions": [], "input_schema": canonical_write_input_schema(op, fields, editable, "book_id"),
         "output_schema": row}
        for op in ("create", "update")
    ]
    actions.append({
        "id": "list_books", "description": "List books", "handler_method": "list_books", "api_surface": "public_readonly",
        "permissions": [], "input_schema": {"type": "object", "additionalProperties": False,
            "properties": {"page": {"type": "integer"}, "page_size": {"type": "integer"}, "search": {"type": "string"}},
            "required": ["page", "page_size", "search"]},
        "output_schema": {"type": "object", "properties": {"items": {"type": "array", "items": row},
                          "total": {"type": "integer"}}, "required": ["items", "total"]},
    })
    name = {"name": "name", "type": "text", "label": "Book name", "required": True}
    stage = {"name": "stage", "type": "select", "label": "Availability", "required": True,
             "options": [{"value": value, "label": value.capitalize()} for value in stages]}
    create = {
        "id": "new-book", "primitive": "Form", "config": {
            "fields": [name], "submit_label": "Add to shelf", "submit_action": {
                "id": "add", "action_type": "submit", "label": "Add to shelf", "href": ENDPOINT + "create_book",
                "payload": {"name": "{form.name}", "stage": "available"},
            },
        },
    }
    table = {
        "id": "inventory", "primitive": "DataTable", "config": {
            "api_endpoint": ENDPOINT + "list_books", "data_key": "items", "total_key": "total",
            "pagination": True, "pagination_mode": "server", "page_size": 10, "search": True,
            "search_keys": ["name"], "selection": "single",
            "columns": [{"key": "name", "label": "Book"}, {"key": "stage", "label": "Availability"}],
            "actions": [{"id": "revise", "label": "Revise book", "action_type": "event", "event_type": "ui.modal.open",
                         "requires_selection": True, "payload": {"modal_id": "correction"}}],
        },
    }
    edit = {
        "id": "revise-book", "primitive": "Form", "config": {
            "initial_values_key": "selected_row", "fields": [deepcopy(name), stage], "submit_label": "Apply correction",
            "submit_action": {"id": "save", "label": "Apply correction", "action_type": "submit",
                              "href": ENDPOINT + "update_book", "closes_modal": True,
                              "payload": {"book_id": "{selected_row.book_id}", "name": "{form.name}", "stage": "{form.stage}"}},
        },
    }
    return {
        "app.json": {"appId": "library-demo", "appName": "Library", "authRequired": False, "startup": {"landing_spot": "/shelf"}},
        DATA: {"version": "1", "surfaces": [{"surface_id": "library", "surface_kind": "module", "collections": [collection]}]},
        MODULE: {"schema_version": "mozaiks.module.v1", "module": {"id": "library", "handler": "backend.handler:Library",
                 "visibility": "public", "user_data_scope": False}, "actions": actions},
        PAGE: {"schema_version": "mozaiks.app_page.v1", "name": "books", "route": "/shelf", "title": "Library",
               "page_type": "record_list", "shell_mode": "public", "layout": "full-width", "meta": {"requiresAuth": False},
               "sections": [{"id": "heading", "primitive": "PageHeader", "config": {"title": "Our library"}}, create, table,
                            {"id": "correction", "primitive": "Modal", "config": {"title": "Correction", "children": [edit]}}]},
    }


def _files(documents):
    return {path: json.dumps(value) if path.endswith(".json") else yaml.safe_dump(value, sort_keys=False)
            for path, value in documents.items()}


def _index_and_compile(documents):
    files = _files(documents)
    index = index_file_map(app_id="library-demo", artifact_version_id="candidate", file_map=files)
    return index, record_checks.compile_record_checks(files, index)


def test_public_books_compile_without_authored_journeys(documents):
    assert "config/journeys.json" not in documents
    index, checks = _index_and_compile(documents)
    assert checks is not None
    recipe, = checks.pages
    assert (recipe.create_href, recipe.list_href, recipe.edit_href) == tuple(
        ENDPOINT + action for action in ("create_book", "list_books", "update_book")
    )
    assert (recipe.create_section, recipe.edit_section, recipe.record_key) == ("new-book", "revise-book", "book_id")
    assert (recipe.text_key, recipe.edit_button, recipe.save_label) == ("name", "Revise book", "Apply correction")
    assert recipe.choices == {"stage": ("reserved", "Reserved")}
    assert checks.catalog.app_id == "library-demo"
    assert Counter(row.journey_id for row in checks.catalog.journeys) == Counter(IDS)
    binding = journey_page_bindings(index)["/shelf"]
    assert all(row.start_route == "/shelf" and row.graph_node_ids == (binding,) for row in checks.catalog.journeys)


def test_copy_and_literal_default_changes_keep_journey_ids(documents):
    _, before = _index_and_compile(documents)
    create = documents[PAGE]["sections"][1]["config"]
    create["submit_label"] = create["submit_action"]["label"] = "Accession volume"
    create["submit_action"]["payload"]["stage"] = "reserved"
    _, after = _index_and_compile(documents)
    assert before is not None and after is not None
    assert {row.journey_id for row in after.catalog.journeys} == IDS
    assert (before.pages[0].create_label, before.pages[0].defaults) == ("Add to shelf", {"stage": "available"})
    assert (after.pages[0].create_label, after.pages[0].defaults) == ("Accession volume", {"stage": "reserved"})
    assert after.pages[0].choices == {"stage": ("available", "Available")}


@pytest.mark.parametrize(("path", "keys", "value"), [
    ("app.json", ("authRequired",), True),
    (PAGE, ("meta", "requiresAuth"), True),
    (PAGE, ("roles",), ["librarian"]),
    (PAGE, ("meta", "requiresRole"), "librarian"),
    (PAGE, ("sections", 1, "roles"), ["librarian"]),
    (PAGE, ("sections", 2, "roles"), ["librarian"]),
    (DATA, ("app_id",), "other"),
    (MODULE, ("module", "user_data_scope"), True),
    (MODULE, ("module", "visibility"), "private"),
    (MODULE, ("actions", 0, "api_surface"), "internal"),
    (MODULE, ("actions", 2, "api_surface"), "admin_internal"),
    (MODULE, ("actions", 0, "permissions"), ["manage_books"]),
    (MODULE, ("actions", 0, "entitlement_gate"), "premium_library"),
    (MODULE, ("actions", 0, "input_schema", "additionalProperties"), True),
    (DATA, (*COLLECTION, "tenancy"), "per_user"),
    (DATA, ("surfaces",), "invalid"),
    (PAGE, ("sections", 1, "config", "submit_action", "href"), ENDPOINT + "archive_book"),
    (PAGE, ("sections", 2, "config", "api_endpoint"), ENDPOINT + "create_book"),
])
def test_unsupported_or_privileged_sources_compile_no_checks(documents, path, keys, value):
    owner = documents[path]
    for key in keys[:-1]:
        owner = owner[key]
    owner[keys[-1]] = value
    _, checks = _index_and_compile(documents)
    assert checks is None


def test_ambiguous_create_action_declaration_rejected(documents):
    actions = documents[MODULE]["actions"]
    actions.append(deepcopy(actions[0]))
    assert _index_and_compile(documents)[1] is None


@pytest.mark.parametrize(("edit", "search"), [(False, False), (False, True), (True, False)])
def test_optional_checks_require_the_corresponding_ui(documents, edit, search):
    sections = documents[PAGE]["sections"]
    table = sections[2]["config"]
    if not edit:
        del table["actions"]
        sections.pop()
    if not search:
        table["search"] = False
        table.pop("search_keys")
    _, checks = _index_and_compile(documents)
    assert checks is not None
    expected = {"books-create", "books-list"}
    if edit:
        expected.update(("books-edit-name", "books-edit-stage"))
    if search:
        expected.add("books-search")
    assert {row.journey_id for row in checks.catalog.journeys} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("authored", [False, True])
async def test_studio_auto_checks_without_installed_suites(monkeypatch, documents, authored):
    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    monkeypatch.setattr(browser_validation, "check_generated_ui", AsyncMock(return_value={"status": "passed", "checks": 1}))
    plugins = Mock(return_value=[])
    monkeypatch.setattr(journey_validation, "entry_points", plugins)
    monkeypatch.setattr(journey_validation, "_observed", OrderedDict())
    if authored:
        custom = AppJourney(journey_id="books-create", task="Issue a library card", starting_state="Visitor",
                            success_criterion="Card issued", start_route="/shelf")
        catalog = AppJourneyCatalog(app_id="library-demo", journeys=(custom,))
        documents["config/journeys.json"] = catalog.model_dump(mode="json")
    original = _files(documents)
    record = SimpleNamespace(
        id="av_selected", canonical_inputs_version={}, commit_metadata=SimpleNamespace(metadata={"build_id": "original"}),
    )
    source = AsyncMock(return_value=(record, original))
    monkeypatch.setattr(journey_validation, "read_revision_source", source)
    runs = []

    async def exercise(instance, check, digest, fields):
        page, operation, key = check.args
        runs.append((page, operation, key))
        if operation == "create":
            return (page.create_href, page.list_href), (page.create_section,)
        if operation == "edit":
            return (page.edit_href, page.list_href), (page.edit_section,)
        return (page.list_href,), ()

    @asynccontextmanager
    async def session(*args):
        yield object()

    monkeypatch.setattr(browser_validation, "sealed_preview", session)
    monkeypatch.setattr(browser_validation, "preview_browser", session)
    monkeypatch.setattr(journey_validation, "_run_check", exercise)

    async def validate(build):
        files = _files(documents)
        context = _context(files, build=build)
        context["run_build_binding"]["target_app_id"] = "library-demo"
        receipt = await _validate(context)
        assert context["generated_files"] == files
        if authored:
            assert receipt["status"] == "unavailable" and "coverage" not in receipt
            assert receipt["selection"]["journey_ids"] == ["books-create"]
            receipt = receipt["generated"]
        else:
            plugins.assert_not_called()
        assert receipt["check_source"] == "generated" and set(receipt["passed"]) == IDS
        return receipt

    first = await validate("original")
    assert first["baseline"]["source"] == "none" and len(runs) == 5
    source.assert_not_awaited()

    create = documents[PAGE]["sections"][1]["config"]
    create["submit_label"] = create["submit_action"]["label"] = "Accession volume"
    create["submit_action"]["payload"]["stage"] = "reserved"
    for reuse in ("reused", "collected"):
        runs.clear()
        changed = await validate("revision")
        assert changed["baseline"]["source"] == reuse
        assert changed["selection"]["journey_ids"] == ["books-create"]
        assert len(runs) == (5 if reuse == "reused" else 10)
        if reuse == "collected":
            assert all(page.create_label == "Add to shelf" for page, _, _ in runs[:5])
        for page, operation, _ in runs[-5:]:
            assert page.create_label == "Accession volume"
            assert page.defaults["stage"] == ("reserved" if operation == "create" else "available")
        journey_validation._observed.clear()
    assert source.await_count == 2


@pytest.mark.parametrize("changed_default", [False, True])
def test_fixture_uses_current_labels_even_when_seeding_from_the_baseline(documents, changed_default):
    _, baseline = _index_and_compile(documents)
    sections = documents[PAGE]["sections"]
    if changed_default:
        sections[1]["config"]["submit_action"]["payload"]["stage"] = "reserved"
    options = sections[3]["config"]["children"][0]["config"]["fields"][1]["options"]
    options[1]["label"] = "On hold"
    _, candidate = _index_and_compile(documents)
    edit = candidate.checks(baseline)["books-edit-stage"].args[0]
    assert edit.defaults == {"stage": "available"}
    assert edit.choices == {"stage": ("reserved", "On hold")}


@pytest.mark.parametrize("modal", [True, False])
def test_gated_modal_or_form_disables_edit(documents, modal):
    section = documents[PAGE]["sections"][3]
    gated = section if modal else section["config"]["children"][0]
    gated["roles"] = ["librarian"]
    _, checks = _index_and_compile(documents)
    assert checks is None or set(checks.checks()) == {"books-create", "books-list", "books-search"}


@pytest.mark.parametrize(("other_id", "other_name", "total"), [
    ("one", "Second", 2), ("two", "First", 2), ("", "Second", 2), ("two", "Second", 3),
])
def test_persistence_evidence_requires_distinct_records_and_exact_total(documents, other_id, other_name, total):
    _, checks = _index_and_compile(documents)
    first = {"book_id": "one", "name": "First", "stage": "available"}
    second = {"book_id": other_id, "name": other_name, "stage": "available"}
    with pytest.raises(AssertionError):
        record_browser._records(checks.pages[0], {"items": [first, second], "total": total})


def test_new_catalog_requires_fresh_evidence_when_controls_change(documents):
    _, original = _index_and_compile(documents)
    table = documents[PAGE]["sections"][2]["config"]
    table["search"] = False
    table.pop("search_keys")
    _, reduced = _index_and_compile(documents)
    assert original.catalog.catalog_sha256 != reduced.catalog.catalog_sha256
    assert "books-search" not in reduced.checks(original)
