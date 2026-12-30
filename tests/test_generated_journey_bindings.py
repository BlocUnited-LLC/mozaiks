"""Generated journey coverage must survive assembly and the admitted file projection."""

import json
from copy import deepcopy

import pytest

from factory_app.workflows.AppGenerator.tools.app_journey_catalog import (
    bind_generated_journeys,
    render_app_journey_catalog,
)
from factory_app.workflows.AppGenerator.tools.assemble_app_tasks import assemble_app_tasks
from factory_app.workflows.AppGenerator.tools.code_file_utils import admitted_app_file_map
from mozaiksai.core.app_context import AppJourneyCatalog, index_file_map, report_journey_impact
from mozaiksai.core.runtime.app.paths import APP_JOURNEY_CATALOG_PATH as CATALOG
from mozaiksai.core.validation.functional_generated_app import scan_functional_generated_app
from tests.test_appgenerator_save_app_schema import (
    _base_manifest,
    _base_page,
    _Context,
    save_app_schema_module,
)
from tests.test_journey_impact_report import BOOKS, FILES, MODULE, TASKS, journey, page

APP = "generated-app"


def _row(name, route=None):
    return journey(name).model_copy(update={"start_route": route}).model_dump(mode="json")


async def _assemble(files, rows, *, approved=True):
    task = {"task_id": "pages", "task_type": "page_bundle", "owned_paths": [*files, CATALOG]}
    context = _Context({"app_task_batch_items": [task]})
    document = render_app_journey_catalog(rows, context)
    output = {"code_files": [
        {"filename": path, "content": content} for path, content in {**files, CATALOG: document}.items()
    ]}
    if approved:
        output["_page_materialization_source"] = "app_schema_output"
    context.set("app_task_batch_results", {"pages": deepcopy(output)})
    result = await assemble_app_tasks(context_variables=context)
    assert result["success"], result
    assert context.get("app_task_batch_results")["pages"] == output
    admitted = admitted_app_file_map(context)
    assert admitted[CATALOG] == context.get("generated_files")[CATALOG]
    return admitted


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "app/"])
async def test_separate_pages_select_only_the_consumer_of_a_changed_dependency(prefix):
    files = {name.removeprefix("app/"): FILES[name] for name in (BOOKS, TASKS)}
    files["app.json"] = '{"startup":{"landing_spot":"/tasks"}}'
    rows = [_row("save", "/tasks"), _row("read", "/books"), _row("always")]
    generated = await _assemble(files, rows)
    catalog = AppJourneyCatalog.from_document(generated[CATALOG])
    assert not catalog.journeys[2].graph_node_ids
    module = MODULE.removeprefix("app/")
    source = {prefix + path: text for path, text in {**generated, module: FILES[MODULE]}.items()}
    before = index_file_map(app_id=APP, file_map=source, artifact_version_id="before")
    edits = [
        (module, FILES[MODULE] + "  description: Revised action\n", "save"),
        (BOOKS.removeprefix("app/"), FILES[BOOKS].replace("My books", "Reading list"), "read"),
    ]
    for path, content, selected in edits:
        candidate = index_file_map(
            app_id=APP, file_map={**source, prefix + path: content}, artifact_version_id="after",
        )
        report = report_journey_impact(catalog, baseline=before, candidate=candidate)
        assert report.selection.reason == "impact"
        assert report.selection.journey_ids == (selected, "always")
        assert report.journeys[2].reason == "always_run"


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_single_landing_page_only_binds_a_fresh_page_bundle(approved):
    files = {"app.json": '{"startup":{"landing_spot":"/books"}}', "ui/pages/books.yaml": page("books")}
    admitted = await _assemble(files, [_row("browse"), _row("rename")], approved=approved)
    catalog = AppJourneyCatalog.from_document(admitted[CATALOG])
    assert all(bool(row.graph_node_ids) == approved for row in catalog.journeys)
    if approved:
        assert catalog.journeys[0].graph_node_ids == catalog.journeys[1].graph_node_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("alternate", [False, True])
async def test_direct_schema_save_keeps_bindings_through_the_overlay(tmp_path, monkeypatch, alternate):
    monkeypatch.setattr(save_app_schema_module, "_resolve_output_dir", lambda **_: tmp_path)
    context = _Context()
    save_app_schema_module.save_app_schema(
        manifest=_base_manifest(), pages=[_base_page()], context_variables=context,
        journeys=[_row("open", "/dashboard")],
    )
    if alternate:
        entries = [
            {"path": row["filename"], "filecontent": row["content"]} for row in context.get("code_files")
        ]
        context.set("code_files", [None, *entries])
    context.set("app_ui_quality_status", "passed")
    result = await assemble_app_tasks(context_variables=context)
    assert result["success"], result
    admitted = admitted_app_file_map(context)
    assert admitted[CATALOG] == context.get("generated_files")[CATALOG]
    assert AppJourneyCatalog.from_document(admitted[CATALOG]).journeys[0].graph_node_ids


def test_previous_rows_and_explicit_bindings_survive_new_rows_and_aliases():
    nav = '{"pages":[{"path":"/reading","component":"SchemaPage","schema":"books"}]}'
    files = {"ui/route_manifest.json": nav, "ui/pages/books/page.yml": page("books")}
    old = _row("existing", "/books")
    explicit = {**_row("explicit", "/books"), "graph_node_ids": ["module:books"]}
    previous = render_app_journey_catalog([old], _Context())
    document = render_app_journey_catalog([old, explicit, _row("new", "/reading")], _Context())
    bound = bind_generated_journeys(document, app_id=APP, files=files, previous=previous)
    unchanged, known, new = AppJourneyCatalog.from_document(bound).journeys
    assert not unchanged.graph_node_ids and known.graph_node_ids == ("module:books",)
    assert new.graph_node_ids == ("page:ui_pages_books_page_yml",)
    assert bind_generated_journeys(bound, app_id=APP, files=files, previous=previous) == bound
    with pytest.raises(ValueError, match="another app"):
        bind_generated_journeys(bound, app_id="foreign", files=files)


@pytest.mark.parametrize("path", ["ui/pages/books.yaml", "ui/pages/books/page.yml"])
def test_journey_can_start_on_a_validated_schema_route_without_a_manifest(path):
    document = render_app_journey_catalog([_row("read", "/books")], _Context())
    files = {path: page("books"), CATALOG: document}
    assert not scan_functional_generated_app(files)
    broken = {**files, path: "route: /books\n"}
    assert "MISSING_JOURNEY_ROUTE" in {d.code for d in scan_functional_generated_app(broken)}


def test_two_files_for_one_runtime_page_cannot_prove_an_automounted_route():
    doc = render_app_journey_catalog([_row("books", "/second")], _Context())
    files = {
        "ui/pages/books.yaml": page("books").replace("/books", "/first"),
        "ui/pages/books/page.yaml": page("books").replace("/books", "/second"),
    }
    assert bind_generated_journeys(doc, app_id=APP, files=files) == doc
    assert "MISSING_JOURNEY_ROUTE" in {d.code for d in scan_functional_generated_app({**files, CATALOG: doc})}


def test_mixed_export_and_workspace_cannot_prove_a_single_source():
    doc = render_app_journey_catalog([_row("books", "/books")], _Context())
    files = {"ui/pages/books.yaml": page("books")}
    catalog = AppJourneyCatalog.from_document(bind_generated_journeys(doc, app_id=APP, files=files))
    mixed = {**files, "app/ui/pages/books.yaml": page("books").replace("/books", "/other")}
    report = report_journey_impact(
        catalog,
        baseline=index_file_map(app_id=APP, file_map=files, artifact_version_id="before"),
        candidate=index_file_map(app_id=APP, file_map=mixed, artifact_version_id="after"),
    )
    assert "ambiguous_page_source" in report.warnings
    assert report.selection.reason == "graph_incomplete"


def test_ambiguous_and_unresolved_pages_do_not_guess_from_journey_text():
    doc = render_app_journey_catalog([_row("books", "/books")], _Context())
    files = {"ui/pages/books.yaml": page("books")}
    for invalid in (
        {"ui/pages/books.yaml": "route: /books"},
        {**files, "ui/pages/other.yaml": page("other").replace("/other", "/books")},
        {**files, "ui/route_manifest.json": json.dumps({"pages": [
            {"path": "/books", "workflow": "Review"}
        ]})},
        {**files, "ui/route_manifest.json": json.dumps({"pages": [
            {"path": "/books", "component": "SchemaPage", "schema": "missing"}
        ]})},
    ):
        assert bind_generated_journeys(doc, app_id=APP, files=invalid) == doc
