"""Impact evidence exposes bounded identifiers from a single app and its settled build."""

import json

import pytest

from factory_app.workflows.AppGenerator.tools.journey_evidence import (
    _changed_files,
    diagnose_first_failure,
    journey_evidence,
)
from mozaiksai.core.app_context import report_journey_impact
from mozaiksai.core.app_context.journeys import JourneyImpactMatch
from tests.test_app_compilation_inputs import _settle_five_tasks
from tests.test_journey_impact_report import FILES, MODULE, catalog, index, journey


@pytest.mark.asyncio
async def test_ownership_requires_original_completed_task_and_exact_path(monkeypatch):
    context = {"app_build_plan": {}}
    files = await _settle_five_tasks(context, monkeypatch)
    path = next(iter(files))
    other = "modules/records/backend/absent.py"
    assert _changed_files(context, (path, other)) == [
        {"path": path, "task_id": "task-0", "owner_agent": "EvidenceAgent"}, {"path": other},
    ]
    context["app_task_batch_results"]["task-0"]["code_files"][0]["content"] = "different"
    assert _changed_files(context, (path,)) == [{"path": path}]


@pytest.mark.asyncio
async def test_diagnosis_uses_only_this_journeys_verified_tasks(monkeypatch):
    context = {"app_build_plan": {}}
    files = await _settle_five_tasks(context, monkeypatch)
    source = index(FILES)
    report = report_journey_impact(catalog(journey("search"), journey("edit")), candidate=source)
    paths = tuple(files)
    links = [JourneyImpactMatch(changed_path=path, matched_node_id="page:tasks", relationships=("contains",))
             for path in paths]
    report = report.model_copy(update={
        "selection": report.selection.model_copy(update={"reason": "impact", "journey_ids": ("search", "edit")}),
        "changed_paths": paths,
        "journeys": tuple(row.model_copy(update={"reason": "affected", "matches": (link,)})
                          for row, link in zip(report.journeys, links, strict=False)),
    })
    key = report.journeys[0].journey_id
    assert diagnose_first_failure(report, key, context) == {
        "journey_id": key, "related_paths": [paths[0]], "task_ids": ["task-0"],
    }
    context["app_task_batch_status"] = "pending"
    assert diagnose_first_failure(report, key, context)["task_ids"] == []


def test_unsafe_paths_are_never_resolved_or_rendered():
    assert _changed_files({}, (
        "modules/*/backend/repo.py", "/tmp/absolute.py", "../outside.py", "services/credentials.json",
        "security/secrets.yaml", ".env", "app/../../unknown.yaml", "a" * 201, "auth\nheader.yaml",
    )) == []


def test_dense_diff_bounds_details_without_hiding_a_miss():
    source = index(FILES)
    ids = ["j" + str(i) for i in range(16)]
    cases = catalog(*(journey(key) for key in ids))
    report = report_journey_impact(cases, candidate=source)
    paths = tuple(f"modules/m{i}/module.yaml" for i in range(16))
    links = tuple(JourneyImpactMatch(
        changed_path=path, matched_node_id="page:tasks", relationships=("generated_from",),
    ) for path in paths)
    report = report.model_copy(update={
        "selection": report.selection.model_copy(update={"reason": "impact", "journey_ids": tuple(ids[:-1])}),
        "changed_paths": paths,
        "journeys": tuple(row.model_copy(update={"reason": "affected", "matches": links})
                          for row in report.journeys[:-1]) + (report.journeys[-1].model_copy(update={"reason": "no_match"}),),
    })
    result = {"status": "failed", "passed": ids[:-1], "failed": ids[-1:], "unverified": []}
    evidence = journey_evidence(
        report, result, dict.fromkeys(ids, 10), {}, "collected", source.app_context_graph,
        first_failure=diagnose_first_failure(report, ids[-1], {}),
    )
    assert len(json.dumps(evidence).encode()) <= 16384
    assert "first_failure" not in evidence and evidence["first_failure_ms"] == 160
    assert evidence["details_truncated"] and len(evidence["journeys"]) == len(ids)
    assert evidence["missed_failures"] == ids[-1:] and evidence["outside_selection_ms"] == 10
    assert evidence["journeys"][-1]["outcome"] == "failed"
    assert len(report.journeys[0].matches) == 16


def test_workflow_registry_owner_is_not_a_completed_batch_task():
    path = "admin/admin_registry.yaml"
    assert _changed_files({"app_build_plan": {"build_tasks": []}}, (path,)) == [{"path": path}]


def test_no_advisory_owner_on_unfinished_plan():
    task = {"task_id": "a", "initial_agent": "TestAgent", "owned_paths": [MODULE]}
    plan = {"build_tasks": [task]}
    context = {"app_build_plan": plan, "app_task_batch_results": {"a": {}}}
    assert _changed_files(context, (MODULE,)) == [{"path": MODULE}]
