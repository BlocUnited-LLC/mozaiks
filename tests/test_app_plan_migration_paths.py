"""App-scoped unique indexes should need only one plan review."""

from __future__ import annotations

from copy import deepcopy

import pytest

from factory_app.workflows.AppGenerator.tools.app_plan_review import review_app_build_plan
from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.path_ownership import normalize_owned_path
from tests.reviewed_pack_fixture import reviewed_pack_fixture
from tests.test_app_plan_managed_facade_repair import _plan_and_context, _task
from tests.test_continuous_deterministic_materialization import _load_models
from tests.test_plan_review_dispatch_preflight import _dispatch_preflight


@pytest.fixture(scope="module", autouse=True)
def _models():
    _load_models()


@pytest.fixture
def draft():
    plan, context = _plan_and_context(monetized=False)
    keys = [{"field": field, "order": 1} for field in ("app_id", "task_id")]
    index = {"unique": True, "keys": keys, "name": "app_id_task_id_unique"}
    context.set("data_contract", {"surfaces": [{
        "surface_kind": "module", "surface_id": "task_management", "collections": [{
            "name": "tasks", "entity": "Task", "scope": "app", "tenancy": "app_wide", "owner_field": None,
            "fields": [{"name": key["field"], "type": "string", "required": True} for key in keys],
            "indexes": [deepcopy(index)],
        }],
    }]})
    migration_id = "ensure_tasks_app_key_unique"
    plan["pending_schema_migration"] = {
        "migration_id": migration_id, "version": "1", "summary": "Index tasks within each app.",
        "operations": [{
            "type": "ensure_index", "module_id": "task_management", "entity_name": "tasks",
            "description": None, "index": index,
        }],
    }
    path = f"data/migrations/{migration_id}.json"
    task = _task("migrate", "data_migrations", "DatabaseAgent", "task_management", [path], dependencies=["6"])
    task["initial_message"] = f"Emit {migration_id} without changing {migration_id}_idx."
    task["acceptance_criteria"] = [f"Write {path}."]
    plan["build_tasks"].append(task)
    plan["generation_order"].append("migrate")
    return plan, ContextVariablesBridge(reviewed_pack_fixture(context.to_dict(), []))


def test_app_index_draft_is_bound_before_caching_and_dispatch(draft):
    plan, context = draft
    raw = deepcopy(plan)
    with pytest.raises(ValueError, match="secret-term"):
        normalize_owned_path(plan["build_tasks"][-1]["owned_paths"][0])
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == "ready", result
    assert context.get("app_plan_attempts") == 1
    assert plan == raw
    expected = "ensure_tasks_app_scoped_unique"
    cached = detach(context.get("app_build_plan"))
    assert cached["pending_schema_migration"] == {**plan["pending_schema_migration"], "migration_id": expected}
    items = detach(context.get("app_task_batch_items"))
    _dispatch_preflight(items)
    for tasks in (cached["build_tasks"], items):
        row = next(t for t in tasks if t["task_id"] == "migrate")
        assert row["owned_paths"] == [f"data/migrations/{expected}.json"]
        assert row["initial_message"] == f"Emit {expected} without changing ensure_tasks_app_key_unique_idx."
        assert row["acceptance_criteria"] == [f"Write data/migrations/{expected}.json."]


def test_safe_custom_migration_name_is_retained(draft):
    plan, context = draft
    plan["pending_schema_migration"]["migration_id"] = "001_task_identity"
    path = "data/migrations/001_task_identity.json"
    task = plan["build_tasks"][-1]
    task.update(owned_paths=[path], initial_message="Keep the reviewed name.", acceptance_criteria=[])
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == "ready", result
    assert context.get("app_build_plan")["pending_schema_migration"]["migration_id"] == "001_task_identity"
    items = detach(context.get("app_task_batch_items"))
    assert next(t for t in items if t["task_id"] == "migrate")["owned_paths"] == [path]


def _assert_refused(plan, context, reason="secret-term"):
    result = review_app_build_plan(AppBuildPlan=plan, context_variables=context)
    assert result["outcome"] == "needs_revision", result
    assert reason in result["error"]
    assert not context.get("app_plan_ready") and not context.get("app_task_batch_items")


@pytest.mark.parametrize("name, reason", [
    ("account_api_key_backup", "secret-term"),
    ("backup_app_key_material", "secret-term"),
    ("secret_tasks_app_key_unique", "secret-term"),
    ("../ensure_tasks_app_key_unique", "traversal"),
])
def test_even_a_reviewed_index_cannot_grant_a_protected_path(draft, name, reason):
    plan, context = draft
    plan["pending_schema_migration"]["migration_id"] = name
    plan["build_tasks"][-1]["owned_paths"] = [f"data/migrations/{name}.json"]
    _assert_refused(plan, context, reason)


@pytest.mark.parametrize("evidence", [
    {"build_mode": "revision"}, {"revision_source_artifact_version_id": "saved"},
    {"pending_schema_migration": {"migration_id": "staged"}},
    {"generated_files": {"data/migrations/ensure_tasks_app_scoped_unique.json": "{}"}},
    {"generated_files": {"data/migrations/ensure_tasks_app_key_unique.json": "{}"}},
    {"app_plan_ready": True, "app_build_plan": {"pending_schema_migration": {"migration_id": "accepted"}}},
])
def test_preexisting_migrations_are_never_renamed(draft, evidence):
    plan, context = draft
    for key, value in evidence.items():
        context.set(key, value)
    _assert_refused(plan, context)


@pytest.mark.parametrize("scenario", [
    "unmatched", "another_owner", "managed", "missing_packs", "collision",
    "wrong_index", "same_name", "nonunique", "extra_operation",
])
def test_ambiguous_migration_or_index_needs_a_planner_decision(draft, scenario):
    plan, context = draft
    task = plan["build_tasks"][-1]
    migration = plan["pending_schema_migration"]
    operation = migration["operations"][0]
    if scenario == "unmatched":
        migration["migration_id"] = "keep_me"
    elif scenario == "another_owner":
        task["capability_pack_id"] = "another_module"
    elif scenario == "managed":
        plan["capability_packs"][0]["capability_source"] = "framework_pack"
    elif scenario == "missing_packs":
        plan["capability_packs"] = None
    elif scenario == "collision":
        plan["build_tasks"][0]["owned_paths"].append("data/migrations/Ensure_tasks_app_scoped_unique.json")
    elif scenario == "wrong_index":
        operation["index"]["keys"][1]["field"] = "unreviewed_id"
    elif scenario == "same_name":
        operation["index"]["name"] = migration["migration_id"]
    elif scenario == "nonunique":
        operation["index"]["unique"] = False
    elif scenario == "extra_operation":
        migration["operations"].append(deepcopy(operation))
    _assert_refused(plan, context)
