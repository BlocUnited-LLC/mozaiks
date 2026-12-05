"""A selected pack whose id names no module it ships is a pack, not a module to author.

The notifications pack ships ``modules/notification_settings/`` and messaging
ships ``modules/messages/``; neither ships a module under its own id. Run 29
(2026-12-05, tool-lending library) lost AppGenerator because plan review read
the notifications pack's own row as an app module and demanded authored files
under ``modules/notifications/``.
"""

from __future__ import annotations

from copy import deepcopy

import pytest

from factory_app.workflows._shared.pack_selection import pin_pack_choices
from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_app_plan_page_data_source_inventory import (
    _compose_reviewed_pack_data,
    verified_pack_authorization,
)
from tests.test_app_plan_task_identity_repair import _live_plan
from tests.test_continuous_deterministic_materialization import _load_models

# pack id -> the module its templates ship, and the files a task still authors there
PACKS = {
    "notifications": ("notification_settings", ["modules/notification_settings/backend/policy.py"]),
    "messaging": ("messages", []),
}


@pytest.fixture(autouse=True)
def _load_factory_contracts():
    _load_models()


def _pack_build(pack_id):
    """The live task-management plan, with one pack reviewed as DesignDocs composes it."""
    module_id = PACKS[pack_id][0]
    plan, context = _live_plan(monetized=False, repeated_ids=False)
    values = context.snapshot()
    design = deepcopy(values["design_surface_map"])
    authorization = verified_pack_authorization({}, selection=pin_pack_choices({}, [pack_id]))
    empty = {"version": "1", "surfaces": [], "shared_collections": []}
    values["data_contract"] = _compose_reviewed_pack_data(values.get("data_contract") or empty, design, authorization)
    values["design_surface_map"] = design
    assert (module_id, "app", "module") in {
        (surface["surface_id"], surface["owner"], surface["surface_kind"]) for surface in design["surfaces"]
    }
    return plan, ContextVariablesBridge(reviewed_pack_fixture(values, [pack_id]))


def _row(plan, **fields):
    row = deepcopy(plan["capability_packs"][0])
    row.update(pack_type="custom_domain", primary_pages=[], primary_entities=[], operations=[], **fields)
    return row


def _authored(cached, module_id):
    return [
        path for task in cached["build_tasks"] for path in task.get("owned_paths") or []
        if path.startswith(f"modules/{module_id}/")
    ]


@pytest.mark.parametrize("pack_id", sorted(PACKS))
@pytest.mark.parametrize("surface", ["module", "pack"])
def test_the_pack_row_never_becomes_a_module_to_author(pack_id, surface):
    # Run 29's first plan named the module surface with the pack's id; its third
    # kept the pack's own surface and left the module surface out.
    module_id, authored = PACKS[pack_id]
    plan, context = _pack_build(pack_id)
    surface_id = module_id if surface == "module" else pack_id
    plan["capability_packs"].append(_row(plan, capability_pack_id=pack_id, surface_id=surface_id))

    result = review_app_build_plan(AppBuildPlan=deepcopy(plan), context_variables=context)

    assert result["outcome"] == "ready", result
    cached = detach(context.get("app_build_plan"))
    ids = [row["capability_pack_id"] for row in cached["capability_packs"]]
    assert len(ids) == len(set(ids)), ids
    rows = {row["capability_pack_id"]: row for row in cached["capability_packs"]}
    assert rows[pack_id]["digest"]  # the reviewed pack identity survives, pinned
    assert rows[module_id]["surface_id"] == module_id
    assert _authored(cached, pack_id) == []
    # The pack's templates ship its module; a task authors only what they leave out.
    assert _authored(cached, module_id) == authored


def test_a_module_that_borrows_the_pack_surface_is_still_mislabelled():
    # Only the pack's own row (id and surface both the pack id) is exempt. An app
    # module wearing the pack's surface must not be accepted beside the approved one.
    plan, context = _pack_build("notifications")
    module = plan["capability_packs"][0]
    approved_id = module["capability_pack_id"]
    module.update(capability_pack_id="duplicate_tasks", surface_id="notifications")
    for task in plan["build_tasks"]:
        if task.get("capability_pack_id") == approved_id:
            task["capability_pack_id"] = "duplicate_tasks"
            task["surface_id"] = "notifications"
            task["owned_paths"] = [
                path.replace(f"modules/{approved_id}/", "modules/duplicate_tasks/") for path in task["owned_paths"]
            ]

    result = review_app_build_plan(AppBuildPlan=deepcopy(plan), context_variables=context)

    assert result["outcome"] == "needs_revision", result
    assert not context.get("app_task_batch_items")


def test_tasks_that_build_the_pack_id_as_a_module_are_refused_by_name():
    plan, context = _pack_build("notifications")
    plan["capability_packs"].append(_row(plan, capability_pack_id="notifications", surface_id="notifications"))
    contract = next(task for task in plan["build_tasks"] if task["task_type"] == "module_contract")
    phantom = deepcopy(contract)
    phantom.update(
        task_id="notifications_contract_task", capability_pack_id="notifications", surface_id="notifications",
        owned_paths=["modules/notifications/module.yaml"], depends_on=[],
    )
    plan["build_tasks"].append(phantom)

    result = review_app_build_plan(AppBuildPlan=deepcopy(plan), context_variables=context)

    assert result["outcome"] == "needs_revision", result
    assert "'notifications' is the selected notifications pack, not a module" in result["error"]
    assert "ships modules ['notification_settings']" in result["error"]
    assert "['notifications_contract_task']" in result["error"]
