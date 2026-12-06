"""Every approved page materializes to its own page file.

Live run 50 (mozaiks#1198, a volunteer shift board): DesignDocs approved
/shifts and /manage/shifts. A page file is named from the last route
segment, so both became ui/pages/shifts.yaml. App planning must keep each
approved route, so no plan could pass: the second plan review reported only
"colliding materialized filenames", the third renamed a route, was refused
for inventing an unreviewed page, and the build ended.
"""
from __future__ import annotations

import pytest

from factory_app.workflows.AppGenerator.tools.app_plan_review import validate_plan_coverage
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.generator_support.code_files import page_path_collisions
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
