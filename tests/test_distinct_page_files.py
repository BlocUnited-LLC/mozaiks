"""Every approved page materializes to its own page file.

Live run 50 (mozaiks#1198, a volunteer shift board): DesignDocs approved
/shifts and /manage/shifts. A page file is named from the last route
segment, so both became ui/pages/shifts.yaml. App planning must keep each
approved route, so no plan could pass: the second plan review reported only
"colliding materialized filenames", the third renamed a route, was refused
for inventing an unreviewed page, and the build ended.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from factory_app.workflows._shared.revision_app_source import revision_baseline_required
from factory_app.workflows.AppGenerator.tools import hydrate_app_revision_context as hydrate
from factory_app.workflows.AppGenerator.tools.app_plan_review import validate_plan_coverage
from factory_app.workflows.DesignDocs.tools import save_design_doc
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import page_path_collisions
from tests import test_designdocs_capability_ownership as ownership
from tests import test_designdocs_determined_corrections as corrections
from tests import test_designdocs_monetization_inventory as inventory

persistence = inventory.persistence


def _page(name: str, route: str, surface: str = "declarative_page") -> dict:
    return {"name": name, "route": route, "ui_surface": surface}


def test_routes_that_share_a_last_segment_share_a_page_file():
    pages = [
        _page("Volunteer Shift Board", "/shifts"),
        _page("Coordinator Shifts", "/manage/shifts"),
        _page("Shift Roster & Attendance", "/manage/roster"),
        _page("Cancel Registration", "/cancellations/:cancellation_token"),
    ]

    assert page_path_collisions(pages) == {"ui/pages/shifts.yaml": ["/shifts", "/manage/shifts"]}
    # A custom page with the same last segment is a different file.
    assert page_path_collisions([_page("A", "/shifts"), _page("B", "/manage/shifts", "custom_react_page")]) == {}


def _with_second_reports_page(route: str) -> dict:
    bundle = inventory._bundle(pricing=False)
    bundle["experience_spec"]["pages"].append({
        "name": "Report Review", "ui_surface": "declarative_page", "route": route, "layout": "full-width",
        "intent": "Review submitted reports", "sections": [{
            "id": "review", "primitive": "DataTable", "intent": "Read reports awaiting review",
        }],
    })
    bundle["surface_map"]["surfaces"][0]["owned_pages"].append("Report Review")
    return bundle


def test_designdocs_refuses_two_pages_that_become_one_file(persistence):
    context = inventory._context(monetized=False)

    result = inventory._save(context, _with_second_reports_page("/manage/reports"))

    assert result["outcome"] == "revise", result
    assert "/reports and /manage/reports both become ui/pages/reports.yaml" in result["error"]
    assert "distinct last segment" in result["error"]
    assert context.get("experience_spec") is None


def test_designdocs_saves_the_same_pages_with_distinct_files(persistence):
    context = inventory._context(monetized=False)

    result = inventory._save(context, _with_second_reports_page("/manage/report-review"))

    assert result["outcome"] == "saved", result
    assert {page["route"] for page in detach(context.get("experience_spec"))["pages"]} == {
        "/reports", "/manage/report-review",
    }


def test_a_page_the_platform_takes_over_collides_with_nothing(persistence):
    # Ownership normalization removes an app sign-in page: the platform owns
    # that route. Plan review never sees it, so it cannot collide.
    context = ownership._context(managed=False)
    bundle = _with_second_reports_page("/audit/login")
    sign_in = corrections._page(
        "Sign In", "/account/login", ("form", "Form", {"fields": [{"name": "email"}, {"name": "password"}]}),
    )
    corrections._gamification(bundle, actions=["login_user"], page=sign_in)
    bundle["experience_spec"]["pages"][0]["sections"][0]["config_hint"] = json.dumps({"href": "/account/login"})
    assert page_path_collisions(bundle["experience_spec"]["pages"]) == {
        "ui/pages/login.yaml": ["/audit/login", "/account/login"],
    }

    result = inventory._save(context, bundle)

    assert result["outcome"] == "saved", result
    assert {page["route"] for page in detach(context.get("experience_spec"))["pages"]} == {"/reports", "/audit/login"}


def test_a_brownfield_design_is_not_held_to_distinct_page_files(persistence):
    # Plan review does not check a brownfield app's page files.
    context = inventory._context(monetized=False, brownfield="extend")

    result = inventory._save(context, _with_second_reports_page("/manage/reports"))

    assert result["outcome"] == "saved", result


class _AcceptedAppRead(Exception):
    """AppGenerator went on to read an accepted app, so plan review skips page files."""


_REVISION = {"build_mode": "revision", "artifact_kind": "design_docs", "run_build_binding": {"phase": "refinement"}}


@pytest.mark.parametrize("state,implementation,checked", [
    pytest.param({}, None, True, id="new_app"),
    pytest.param({**_REVISION, "workflow_sequence": "full_rebuild"}, None, True, id="full_rebuild"),
    pytest.param({**_REVISION, "workflow_sequence": "conceptual_replan"}, None, True, id="conceptual_replan"),
    pytest.param({**_REVISION, "workflow_sequence": "design_revision"}, None, True,
                 id="design_revision_before_any_app"),
    pytest.param({**_REVISION, "workflow_sequence": "design_revision"}, "av_accepted_app", False,
                 id="design_revision_of_an_app"),
    pytest.param({**_REVISION, "workflow_sequence": "app_surface_revision"}, None, False,
                 id="app_surface_revision"),
])
def test_design_docs_checks_page_files_exactly_when_app_planning_will(monkeypatch, state, implementation, checked):
    # DesignDocs runs before AppGenerator decides, in hydrate_revision_files,
    # whether a revision is a first generation. Both must reach one answer, or
    # a design saves pages that no plan can keep (Codex review of #1215).
    async def implementation_of_the_design(context):
        return implementation

    async def read_accepted_app(*args, **kwargs):
        raise _AcceptedAppRead

    for module in (save_design_doc, hydrate):
        monkeypatch.setattr(module, "design_revision_source", implementation_of_the_design)
    monkeypatch.setattr(hydrate, "read_revision_source", read_accepted_app)

    designed = asyncio.run(save_design_doc._plan_review_checks_page_files(ContextVariablesBridge(dict(state))))
    planning = ContextVariablesBridge(dict(state))
    try:
        asyncio.run(hydrate.hydrate_revision_files(planning))
    except _AcceptedAppRead:
        pass
    # validate_plan_coverage skips page files exactly when the baseline is required.
    planned = not revision_baseline_required(planning)

    assert (designed, planned) == (checked, checked)


def test_plan_review_names_the_routes_that_collide():
    pages = [
        {"name": "Shifts", "route": "/shifts", "sections": []},
        {"name": "Coordinator Shifts", "route": "/manage/shifts", "sections": []},
    ]
    plan = {"pages": pages, "build_tasks": [{
        "task_id": "pages", "task_type": "page_bundle", "initial_agent": "AppSchemaAgent",
        "owned_paths": ["app.json", "ui/pages/shifts.yaml"],
    }]}

    with pytest.raises(ValueError) as refused:
        validate_plan_coverage(plan, {})

    assert "/shifts and /manage/shifts both become ui/pages/shifts.yaml" in str(refused.value)
