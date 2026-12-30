"""Only an independent trusted baseline can distinguish jobs sharing a page."""

from dataclasses import replace

import pytest
from pydantic import ValidationError

from mozaiksai.core.app_context import (
    JourneyActionCoverage,
    build_graph_snapshot_identity,
    report_journey_impact,
)
from mozaiksai.core.app_context.journeys import journey_page_bindings
from tests.test_journey_impact_report import FILES, MODULE, TASKS, catalog, index, journey

CREATE = "/api/modules/task_registry/create_task"
UPDATE = "/api/modules/task_registry/update_task"
PAGE = FILES[TASKS].replace("      href:", "      payload:\n        title: '{form.title}'\n        status: open\n      href:") + """
- id: modal
  primitive: Modal
  config:
    title: Change
    children:
    - id: update
      primitive: Form
      config:
        fields:
        - name: title
          label: New title
          type: text
        submit_label: Save changes
        submit_action:
          id: change
          label: Save
          action_type: submit
          href: /api/modules/task_registry/update_task
"""
MANIFEST = FILES[MODULE] + "- id: update_task\n"


def baseline(page=PAGE, manifest=MANIFEST):
    files = {MODULE: manifest, TASKS: page}
    before = index(files, "old")
    binding = journey_page_bindings(before)["/tasks"]
    # Deliberately opaque journey ids. One flow uses both calls, one has no binding.
    paths = {"alpha": [CREATE], "beta": [UPDATE], "gamma": [UPDATE, CREATE], "always": []}
    cases = catalog(*[
        journey(key, binding).model_copy(update={"start_route": "/tasks"}) for key in ("alpha", "beta", "gamma")
    ], journey("always"))
    coverage = JourneyActionCoverage(
        app_id=before.app_id, artifact_version_id=before.artifact_version_id,
        graph_digest=build_graph_snapshot_identity(before.app_context_graph).identity_digest,
        catalog_sha256=cases.catalog_sha256,
        independent=True, passing_journey_ids=tuple(paths), action_paths_by_journey=paths,
        form_section_ids_by_journey={
            "alpha": ["new-task"], "beta": ["update"], "gamma": ["update", "new-task"], "always": [],
        },
    )
    return before, cases, coverage


def compare(before, cases, coverage, page, **files):
    after = index({**before.scan_result.file_map, TASKS: page, **files})
    return report_journey_impact(cases, baseline=before, candidate=after, baseline_coverage=coverage)


@pytest.mark.parametrize(("edit", "primary", "action"), [
    (("submit_label: Add task", "submit_label: Create"), "alpha", "create_task"),
    (("status: open", "status: invalid"), "alpha", "create_task"),
    (("label: Add task", "label: Create"), "alpha", "create_task"),
    (("Save changes", "Apply changes"), "beta", "update_task"),
    (("New title", "Updated title"), "beta", "update_task"),
])
def test_only_jobs_with_observed_form_action_are_picked(edit, primary, action):
    before, cases, coverage = baseline()
    changed = PAGE.replace(*edit)
    report = compare(before, cases, coverage, changed)
    assert report.selection.reason == "impact"
    assert report.selection.journey_ids == (primary, "gamma", "always")
    assert report.journeys[-1].reason == "always_run"
    assert report.journeys[2].matches[0].matched_node_id == f"action:task_registry_{action}"
    assert report.journeys[2].matches[0].relationships == ("generated_from", "calls")
    assert edit[1] not in report.model_dump_json()
    assert "Private task text" not in report.model_dump_json()
    assert compare(before, cases, None, changed).selection.journey_ids == coverage.passing_journey_ids


@pytest.mark.parametrize("update", [
    {"app_id": "other"}, {"artifact_version_id": "older"}, {"graph_digest": "stale"},
    {"catalog_sha256": "wrong"}, {"independent": False}, {"passing_journey_ids": ("beta",)},
    {"action_paths_by_journey": {"alpha": (CREATE,)}}, {"form_section_ids_by_journey": {}},
])
def test_mismatched_or_nonindependent_observations_keep_page_coverage(update):
    before, cases, coverage = baseline()
    stale = coverage.model_copy(update=update)
    assert compare(before, cases, stale, PAGE.replace("open", "closed")).selection.journey_ids == coverage.passing_journey_ids


@pytest.mark.parametrize("paths", [[], ["/api/modules/missing/action"]])
def test_unknown_coverage_never_excludes_a_page_job(paths):
    before, cases, coverage = baseline()
    traces = {**coverage.action_paths_by_journey, "beta": paths}
    partial = coverage.model_copy(update={"action_paths_by_journey": traces})
    assert compare(before, cases, partial, PAGE.replace("open", "closed")).selection.journey_ids == coverage.passing_journey_ids


@pytest.mark.parametrize("candidate", [
    PAGE.replace("My tasks", "Today"),
    PAGE.replace("open", "closed").replace("My tasks", "Today"),
    PAGE.replace("open", "closed").replace("Save changes", "Apply"),
    PAGE.replace("open", "'{form.title}'"),
    PAGE.replace("open", "closed").replace("status:", "priority:"),
    PAGE.replace("open", "closed").replace("new-task", "different-task"),
    PAGE.replace("open", "closed").replace(CREATE, UPDATE),
    PAGE.replace("open", "closed").replace("type: text", "type: number"),
    PAGE.replace("open", "closed").replace("submit_label: Add", "disabled: true\n    submit_label: Add"),
])
def test_shared_or_structural_change_keeps_page_coverage(candidate):
    before, cases, coverage = baseline()
    assert compare(before, cases, coverage, candidate).selection.journey_ids == coverage.passing_journey_ids


@pytest.mark.parametrize("manifest", [MANIFEST + "- id: create_task\n", MANIFEST.replace("id: create_task", "id: other")])
def test_undeclared_or_ambiguous_manifest_cannot_prove_submit_ownership(manifest):
    before, cases, coverage = baseline(manifest=manifest)
    assert compare(before, cases, coverage, PAGE.replace("open", "closed")).selection.journey_ids == coverage.passing_journey_ids


def test_multiple_edits_or_reused_submit_action_do_not_narrow():
    before, cases, coverage = baseline()
    report = compare(before, cases, coverage, PAGE.replace("open", "closed"), **{MODULE: MANIFEST + "\n"})
    assert report.selection.journey_ids == coverage.passing_journey_ids
    shared = PAGE.replace(UPDATE, CREATE)
    before, cases, coverage = baseline(page=shared)
    assert compare(before, cases, coverage, shared.replace("open", "closed")).selection.journey_ids == coverage.passing_journey_ids


def test_inspecting_a_form_without_submitting_it_still_selects_that_journey():
    before, cases, coverage = baseline()
    forms = {**coverage.form_section_ids_by_journey, "beta": ("new-task", "update")}
    observed = coverage.model_copy(update={"form_section_ids_by_journey": forms})
    report = compare(before, cases, observed, PAGE.replace("submit_label: Add", "submit_label: Create"))
    assert report.selection.journey_ids == coverage.passing_journey_ids
    assert report.journeys[1].matches[0].relationships == ("generated_from",)


def test_unknown_form_or_no_observed_submit_preserves_page_selection():
    before, cases, coverage = baseline()
    for forms in (
        {**coverage.form_section_ids_by_journey, "beta": ("unknown",)},
        {key: () for key in coverage.passing_journey_ids},
    ):
        observed = coverage.model_copy(update={"form_section_ids_by_journey": forms})
        report = compare(before, cases, observed, PAGE.replace("open", "closed"))
        assert report.selection.journey_ids == coverage.passing_journey_ids


def test_calls_from_a_journey_starting_elsewhere_are_positive_evidence():
    before, cases, coverage = baseline()
    alpha, beta, gamma, other = cases.journeys
    cases = catalog(alpha, beta, journey("gamma", "action:task_registry_create_task"), other)
    coverage = coverage.model_copy(update={"catalog_sha256": cases.catalog_sha256})
    report = compare(before, cases, coverage, PAGE.replace("open", "closed"))
    assert report.selection.journey_ids == ("alpha", "gamma", "always")
    assert report.journeys[2].matches[0].matched_node_id == "action:task_registry_create_task"


def test_cross_page_caller_is_included_even_when_no_direct_journey_submits():
    before, cases, coverage = baseline()
    alpha, beta, gamma, other = cases.journeys
    cases = catalog(alpha, beta, journey("gamma", "action:task_registry_create_task"), other)
    observed = coverage.model_copy(update={
        "catalog_sha256": cases.catalog_sha256,
        "action_paths_by_journey": {**coverage.action_paths_by_journey, "alpha": ()},
        "form_section_ids_by_journey": {**coverage.form_section_ids_by_journey, "alpha": ()},
    })
    report = compare(before, cases, observed, PAGE.replace("open", "closed"))
    assert report.selection.journey_ids == coverage.passing_journey_ids
    assert report.journeys[2].matches[0].matched_node_id == "action:task_registry_create_task"


@pytest.mark.parametrize("property_name", ["action_locations", "module_id"])
def test_malformed_edge_evidence_keeps_the_page_matches(property_name):
    before, cases, coverage = baseline()
    candidate = index({MODULE: MANIFEST, TASKS: PAGE.replace("open", "closed")})
    graph = candidate.app_context_graph
    edges = [
        edge.model_copy(update={"metadata": {**edge.metadata, property_name: []}})
        if edge.edge_type == "calls" and property_name in edge.metadata else edge
        for edge in graph.edges
    ]
    malformed = replace(candidate, app_context_graph=graph.model_copy(update={"edges": edges}))
    report = report_journey_impact(cases, baseline=before, candidate=malformed, baseline_coverage=coverage)
    assert report.selection.journey_ids == coverage.passing_journey_ids


def test_trace_contains_only_canonical_paths_without_query_or_credentials():
    _, _, coverage = baseline()
    with pytest.raises(ValidationError):
        JourneyActionCoverage.model_validate({
            **coverage.model_dump(), "action_paths_by_journey": {"alpha": [CREATE + "?q=private"]},
        })
