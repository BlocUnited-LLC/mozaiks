from dataclasses import replace

import pytest

from mozaiksai.core.app_context import (
    AppContextStaleStatus,
    AppJourney,
    AppJourneyCatalog,
    build_graph_snapshot_identity,
    index_file_map,
    report_journey_impact,
    select_affected_journeys,
)
from mozaiksai.core.app_context.context_graph import context_graph_file_node_id
from mozaiksai.core.app_context.indexer import merge_app_context_indexes

TASKS = "app/ui/pages/tasks.yaml"
BOOKS = "app/ui/pages/books.yaml"
MODULE = "app/modules/task_registry/module.yaml"


def page(name):
    return f"""schema_version: mozaiks.app_page.v1
name: {name}
route: /{name}
title: {name}
page_type: record_list
layout: full-width
shell_mode: public
sections:
- id: {name}-header
  primitive: PageHeader
  config:
    title: My {name}
"""


FILES = {
    MODULE: "module:\n  id: task_registry\nactions:\n- id: create_task\n",
    BOOKS: page("books"),
    TASKS: page("tasks") + """
- id: new-task
  primitive: Form
  config:
    fields:
    - name: title
      label: Title
      type: text
    submit_label: Add task
    submit_action:
      id: create-task
      label: Add task
      action_type: submit
      href: /api/modules/task_registry/create_task
""",
}


def journey(name, *nodes):
    return AppJourney(
        journey_id=name, start_route=f"/{name}", graph_node_ids=nodes,
        task="Private task text", starting_state="Ready", success_criterion="Saved",
    )


def catalog(*rows):
    return AppJourneyCatalog(app_id="demo", journeys=rows)


def index(files, version="after"):
    return index_file_map(app_id="demo", artifact_version_id=version, file_map=files)


BOOK_ROW = journey("books", context_graph_file_node_id(BOOKS))
CASES = catalog(journey("tasks"), BOOK_ROW, journey("other"))


@pytest.mark.parametrize("root", ["", "app/"])
def test_backend_change_reaches_each_calling_page_but_not_unrelated_pages(root):
    repo = root + "modules/task_registry/backend/repo.py"
    files = {root + path.removeprefix("app/"): text for path, text in FILES.items()}
    files[repo] = "def create(): return 1\n"
    files[root + "ui/pages/inbox.yaml"] = FILES[TASKS].replace("tasks", "inbox")
    files[root + "ui/pages/books.yaml"] = page("books").replace(
        "My books", "See /api/modules/task_registry/create_task",
    )
    cases = catalog(*(journey(name, f"page:ui_pages_{name}_yaml") for name in ("tasks", "books", "inbox")))
    report = report_journey_impact(
        cases, baseline=index(files, "before"), candidate=index({**files, repo: "def create(): return 2\n"}),
    )
    assert report.selection.reason == "impact"
    assert report.selection.journey_ids == ("tasks", "inbox")
    assert report.warnings == ()
    tasks, books, inbox = report.journeys
    assert not books.matches
    for row in (tasks, inbox):
        match, = row.matches
        assert match.changed_path == repo
        assert match.matched_node_id in row.route_node_ids
        assert match.relationships == ("contains", "calls")


@pytest.mark.parametrize("overrides", [
    {MODULE: "module: {id: task_registry}\nactions: []"},
    {MODULE: FILES[MODULE] + "- id: create_task\n"},
    {"app/modules/duplicate/module.yaml": FILES[MODULE]},
    {"modules/task_registry/backend/service.py": "value = 1"},
    {"app/modules/task-registry/backend/service.py": "value = 1"},
])
def test_unresolved_or_ambiguous_endpoint_keeps_the_full_catalog(overrides):
    repo = "app/modules/task_registry/backend/repo.py"
    files = {**FILES, repo: "value = 1", **overrides}
    report = report_journey_impact(
        CASES, baseline=index(files, "before"), candidate=index({**files, repo: "value = 2"}),
    )
    assert report.selection.reason == "graph_incomplete"
    assert report.selection.journey_ids == ("tasks", "books", "other")
    assert report.warnings == ("uncovered_change",)


def test_shared_page_id_keeps_the_exact_file_call_without_inventing_a_shared_module_call():
    graph = index({**FILES, "ui/pages/tasks.yaml": page("tasks")}).app_context_graph
    calls = {(e.source_node_id, e.target_node_id) for e in graph.edges if e.edge_type == "calls"}
    assert (context_graph_file_node_id(TASKS), context_graph_file_node_id(MODULE)) in calls
    assert ("page:ui_pages_tasks_yaml", "module:task_registry") not in calls


def test_page_links_each_declared_module_once_and_ignores_payload_urls():
    page_text = FILES[TASKS] + """      payload:
        title: '{form.title}'
        href: /api/modules/unrelated/list
- id: totals
  primitive: SummaryStrip
  config:
    api_endpoint: /api/modules/metrics/summary
    items: [{label: Total, value_key: total}]
"""
    files = {
        **FILES, TASKS: page_text,
        "app/modules/metrics/module.yaml": "module: {id: metrics}\nactions: [{id: summary}]",
        "app/modules/unrelated/module.yaml": "module: {id: unrelated}\nactions: [{id: list}]",
    }
    graph = index(files).app_context_graph
    calls = [e for e in graph.edges if e.source_node_id == "page:ui_pages_tasks_yaml"
             and e.edge_type == "calls" and e.target_node_id.startswith("module:")]
    assert sorted(e.target_node_id for e in calls) == ["module:metrics", "module:task_registry"]
    assert all(e.metadata == {"source_path": TASKS, "resolved": True} for e in calls)


def test_traces_action_to_its_page_and_preserves_unbound_journeys():
    original = CASES.to_document()
    before = index(FILES, "before")
    after = index({**FILES, MODULE: FILES[MODULE] + "  description: Revised copy\n"})
    report = report_journey_impact(CASES, baseline=before, candidate=after)
    assert report.changed_paths == (MODULE,)
    assert report.baseline_artifact_version_id == "before" and report.artifact_version_id == "after"
    assert report.baseline_graph_digest == build_graph_snapshot_identity(before.app_context_graph).identity_digest
    assert report.selection.graph_digest == build_graph_snapshot_identity(after.app_context_graph).identity_digest
    assert report.selection.journey_ids == ("tasks", "other")
    tasks, books, other = report.journeys
    match, = tasks.matches
    assert tasks.reason == "affected" and match.changed_path == MODULE
    assert match.matched_node_id in tasks.route_node_ids
    assert match.relationships == ("calls", "generated_from")
    assert books.reason == "no_match" and other.reason == "always_run"
    assert report.warnings == ()
    assert CASES.to_document() == original
    assert "Private task text" not in report.model_dump_json()
    assert "Revised copy" not in report.model_dump_json()
    assert report == report_journey_impact(CASES, baseline=before, candidate=after)


def test_exact_route_only_adds_evidence_and_does_not_change_the_runner_selector():
    before = index(FILES, "before")
    after = index({**FILES, TASKS: FILES[TASKS].replace("My tasks", "Today")})
    books = context_graph_file_node_id(BOOKS)
    cases = catalog(journey("tasks", books), journey("task", books), BOOK_ROW)
    assert select_affected_journeys(
        cases, graph=after.app_context_graph, changed_node_ids=[context_graph_file_node_id(TASKS)]
    ).journey_ids == ()
    report = report_journey_impact(cases, baseline=before, candidate=after)
    assert report.selection.journey_ids == ("tasks",)
    assert report.journeys[0].matches[0].relationships == ("generated_from",)
    assert not report.journeys[1].route_node_ids


@pytest.mark.parametrize(("changes", "warning"), [
    ({TASKS: None}, "removed_source"),
    ({TASKS: FILES[TASKS].replace("route: /tasks", "route: /todo")}, "removed_graph_link"),
    ({TASKS: page("tasks")}, "removed_graph_link"),
    ({BOOKS: page("books") + "\n", "app/other.py": "x = 1"}, "uncovered_change"),
    ({BOOKS: page("books") + "\n", ".env": "ignored"}, "incomplete_source_scan"),
])
def test_incomplete_comparison_retains_every_journey(changes, warning):
    updated = {path: text for path, text in {**FILES, **changes}.items() if text is not None}
    report = report_journey_impact(CASES, baseline=index(FILES, "before"), candidate=index(updated))
    assert warning in report.warnings
    assert report.selection.reason == "graph_incomplete"
    assert report.selection.journey_ids == ("tasks", "books", "other")
    assert all(row.reason == "baseline" and not row.matches for row in report.journeys)


def test_two_changes_reaching_the_same_page_keep_both_paths():
    changed = {**FILES, TASKS: FILES[TASKS] + "\n", MODULE: FILES[MODULE] + "\n"}
    result = report_journey_impact(CASES, baseline=index(FILES, "before"), candidate=index(changed))
    assert result.selection.journey_ids == ("tasks", "other")
    assert [match.changed_path for match in result.journeys[0].matches] == [MODULE, TASKS]


def test_mutable_scan_cannot_attest_different_source():
    after = index(FILES)
    after.scan_result.file_map[BOOKS] += "\n"
    result = report_journey_impact(CASES, baseline=index(FILES, "before"), candidate=after)
    assert result.selection.reason == "graph_incomplete"
    assert "source_snapshot_mismatch" in result.warnings


@pytest.mark.parametrize("path", ["app/ui/route_manifest.json", "ui/route_manifest.json"])
def test_route_manifest_edits_keep_pages_beyond_the_declaring_config(path):
    nav = """{"pages":[
        {"path":"/books","component":"SchemaPage","schema":"books","label":"Books"},
        {"path":"/tasks","component":"SchemaPage","schema":"tasks","label":"Tasks"}
    ]}"""
    cases = catalog(journey("home", context_graph_file_node_id(path)), BOOK_ROW)
    before = index({**FILES, path: nav}, "before")
    after = index({**FILES, path: nav.replace("Books", "Reading")})
    result = report_journey_impact(cases, baseline=before, candidate=after)
    assert result.selection.journey_ids == ("home", "books")
    assert result.warnings == ("route_manifest_changed",)
    assert len(result.journeys[1].route_node_ids) == 2  # both the manifest route and the physical page
    nodes = {node.node_id: node.metadata for node in after.app_context_graph.nodes}
    assert {
        nodes[edge.source_node_id]["route_path"]: nodes[edge.target_node_id]["path"]
        for edge in after.app_context_graph.edges if edge.edge_type == "renders"
    } == {"/books": BOOKS, "/tasks": TASKS}


def test_route_alias_reaches_its_physical_page_even_if_another_journey_already_covers_the_file():
    nav = '{"pages":[{"path":"/reading","component":"SchemaPage","schema":"books"}]}'
    files = {**FILES, "app/ui/route_manifest.json": nav}
    cases = catalog(BOOK_ROW, journey("reading", context_graph_file_node_id(TASKS)))
    result = report_journey_impact(
        cases, baseline=index(files, "before"), candidate=index({**files, BOOKS: page("books") + "\n"}),
    )
    assert result.selection.journey_ids == ("books", "reading")
    assert result.journeys[1].matches[0].relationships == ("generated_from", "renders")


@pytest.mark.parametrize("ambiguous", [True, False])
def test_ambiguous_or_missing_route_schema_is_not_guessed(ambiguous):
    nav = '{"pages":[{"path":"/reading","component":"SchemaPage","schema":"books"}]}'
    files = {**FILES, "app/ui/route_manifest.json": nav}
    if ambiguous:
        files["app/ui/pages/books/page.yaml"] = page("books")
    else:
        del files[BOOKS]
    cases = catalog(journey("tasks"), journey("reading", context_graph_file_node_id(MODULE)))
    result = report_journey_impact(
        cases, baseline=index(files, "before"), candidate=index({**files, TASKS: FILES[TASKS] + "\n"}),
    )
    assert result.selection.journey_ids == ("tasks", "reading")
    assert "unresolved_page_schema" in result.warnings


def test_an_empty_manifest_cannot_narrow_the_suite():
    path = "app/ui/route_manifest.json"
    cases = catalog(journey("home", context_graph_file_node_id(path)), BOOK_ROW)
    before = index({**FILES, path: '{"pages":[]}'}, "before")
    after = index({**FILES, path: '{"pages": []}'})
    result = report_journey_impact(cases, baseline=before, candidate=after)
    assert result.selection.journey_ids == ("home", "books")
    assert result.warnings == ("route_manifest_changed",)


def test_large_diff_does_not_start_unbounded_traversals():
    extra = {f"app/ui/pages/page{i}.yaml": page(f"page{i}") for i in range(17)}
    result = report_journey_impact(CASES, baseline=index(FILES, "before"), candidate=index({**FILES, **extra}))
    assert result.selection.reason == "graph_incomplete"
    assert "change_limit_exceeded" in result.warnings


def test_inconsistent_sources_or_bindings_cannot_narrow_the_suite():
    before = index(FILES, "before")
    changed = {**FILES, BOOKS: page("books") + "\n"}
    after = index(changed)
    stale = before.app_context_graph.model_copy(update={"stale_status": AppContextStaleStatus.STALE})
    composed = merge_app_context_indexes(after, [index({"app/extra.py": "x = 1"}, "extra")])
    for baseline, candidate, warning in (
        (replace(before, app_context_graph=stale), after, "stale_graph"),
        (before, replace(after, source_ref=before.source_ref), "source_snapshot_mismatch"),
        (before, index(changed, "before"), "reused_artifact_version"),
        (before, composed, "redacted_source_composition"),
    ):
        result = report_journey_impact(CASES, baseline=baseline, candidate=candidate)
        assert warning in result.warnings and result.selection.reason == "graph_incomplete"
    unknown = catalog(BOOK_ROW, journey("tasks", "missing"))
    report = report_journey_impact(unknown, baseline=before, candidate=after)
    assert report.warnings == ("incomplete_impact",)
    assert report.selection.journey_ids == ("books", "tasks")


def test_redaction_does_not_hide_changes_or_expose_values():
    path = "app/config/bootstrap.yaml"
    before = index({**FILES, path: 'credential: "example-one"'}, "before")
    after = index({**FILES, path: 'credential: "example-two"'})
    assert before.safe_file_map == after.safe_file_map
    cases = catalog(journey("tasks", context_graph_file_node_id(path)), BOOK_ROW)
    report = report_journey_impact(cases, baseline=before, candidate=after)
    assert report.changed_paths == (path,)
    assert report.selection.journey_ids == ("tasks",)
    assert "example-" not in report.model_dump_json()


def test_missing_or_identical_baseline_and_wrong_app():
    after = index(FILES)
    for baseline in (None, index(FILES, "before")):
        report = report_journey_impact(CASES, baseline=baseline, candidate=after)
        assert report.changed_paths == ()
        assert report.selection.reason == "baseline"
        assert report.selection.journey_ids == ("tasks", "books", "other")
    with pytest.raises(ValueError, match="different apps"):
        report_journey_impact(CASES, baseline=replace(after, app_id="foreign"), candidate=after)
