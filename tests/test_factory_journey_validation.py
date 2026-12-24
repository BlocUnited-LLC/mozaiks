"""Factory validation collects its own evidence, never trusts input traces and never skips a check."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from factory_app.workflows.AppGenerator.tools import browser_validation as browser
from factory_app.workflows.AppGenerator.tools import journey_validation as validation
from factory_app.workflows.AppGenerator.tools import studio_validation as studio
from factory_app.workflows.AppGenerator.tools.repair_policy import prepare_bundle_repair
from factory_app.workflows.AppGenerator.tools.task_integrity import (
    mark_repair_responded,
    validate_repair_candidate,
)
from mozaiksai.core.app_context import JourneyActionCoverage
from mozaiksai.core.app_context.journeys import journey_page_bindings
from mozaiksai.core.workflow import ui_tools
from tests.test_app_validation_strategy import _accept_tasks
from tests.test_form_journey_impact import CREATE, MANIFEST, PAGE, UPDATE
from tests.test_journey_impact_report import catalog, index, journey, page

IMAGE = "sha256:" + "f" * 64
MODULE = "modules/task_registry/module.yaml"
TASKS = "ui/pages/tasks.yaml"
CATALOG = "config/journeys.json"
FILES = {MODULE: MANIFEST, TASKS: PAGE, "app.json": '{"authRequired":false,"appId":"demo"}'}
NODE = journey_page_bindings(index(FILES))["/tasks"]
GOALS = catalog(*(journey(key, NODE).model_copy(update={"start_route": "/tasks"}) for key in ("alpha", "beta")))
FILES[CATALOG] = GOALS.to_document()
EDIT = {**FILES, TASKS: PAGE.replace("Add task", "Create")}
IDS = ["alpha", "beta"]


class Context(dict):
    set = dict.__setitem__


def _context(files, *, build="next", owner="owner"):
    return Context(
        app_id="factory", user_id=owner, generated_files=files.copy(),
        run_build_binding={
            "target_app_id": "demo", "build_id": build, "build_registry_id": "registry",
            "phase": "genesis" if build == "original" else "refinement",
        },
        revision_source_artifact_version_id="av_selected" if build != "original" else None,
    )


@pytest.fixture
def host(monkeypatch):
    validation._observed.clear()
    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    gate = AsyncMock(return_value={"status": "passed", "checks": 1})
    monkeypatch.setattr(browser, "check_generated_ui", gate)
    record = SimpleNamespace(
        id="av_selected", canonical_inputs_version={}, commit_metadata=SimpleNamespace(metadata={"build_id": "original"}),
    )
    source = AsyncMock(return_value=(record, FILES))
    monkeypatch.setattr(validation, "read_revision_source", source)
    checks = {key: AsyncMock() for key in IDS}
    installed = Mock(return_value=[SimpleNamespace(load=lambda: checks)])
    monkeypatch.setattr(validation, "entry_points", installed)
    sessions, closed = [], []

    @asynccontextmanager
    async def preview(data, image, context):
        session = len(sessions)
        sessions.append((data, image))
        try:
            yield session
        finally:
            closed.append(session)

    @asynccontextmanager
    async def instance(session):
        yield session

    async def run(session, check, digest, fields):
        assert fields == {('new-task', 'title'), ('update', 'title')}
        assert digest == validation.archive_digest(sessions[session][0])
        if check is checks["alpha"]:
            return (CREATE,), ("new-task",)
        assert check is checks["beta"]
        return (UPDATE,), ("update",)

    monkeypatch.setattr(browser, "sealed_preview", preview)
    monkeypatch.setattr(browser, "preview_browser", instance)
    runner = AsyncMock(side_effect=run)
    monkeypatch.setattr(validation, "_run_check", runner)
    yield SimpleNamespace(
        source=source, sessions=sessions, closed=closed, runner=runner, gate=gate, installed=installed, checks=checks,
        record=record,
    )
    validation._observed.clear()
    assert closed == list(range(len(sessions)))


async def _validate(context, image=IMAGE, *, integration=None, repair=None):
    result = {
        "status": "success",
        "app_bundle_acceptance_result": {
            "passed": True, "snapshot_digest": studio.artifact_snapshot_digest(context, context["generated_files"]),
            "workflow_integration": integration, "bundle_repair": repair,
        },
        "app_validation_result": {"validation_status": "passed", "sandbox_image_id": image},
    }
    await studio.finish_studio_validation(result, context)
    assert context["integration_tests_passed"] and context["app_validation_status"] == "passed"
    receipt = context["app_validation_result"]["generated_ui_browser"]
    assert receipt["status"] == "passed" and receipt["checks"] == 1
    return receipt.get("journeys")


def _saved_repair(context, path=TASKS):
    _accept_tasks(context, FILES, {"pages": ("AppSchemaAgent", [path])})
    selected = prepare_bundle_repair({"passed": False, "diagnostics": [{"path": path, "error": "failed"}]}, context)
    assert selected["active"]["status"] == "selected"
    saved = validate_repair_candidate(context, {path: context["generated_files"][path]}, existing=FILES)
    mark_repair_responded(context, saved)
    return prepare_bundle_repair({"passed": True}, context, select_repairs=False)


@pytest.mark.asyncio
async def test_repair_orders_only_candidate_and_never_reuses_priority_from_history(host):
    context = _context({**FILES, TASKS: PAGE.replace("Save changes", "Apply")})
    repair = _saved_repair(context)
    result = await _validate(context, repair=repair)
    a, b = (host.checks[key] for key in IDS)
    assert [call.args[1] for call in host.runner.await_args_list] == [a, b, b, a]
    assert result["impact"]["execution_order"] == ["beta", "alpha"]
    assert "first_failure_ms" not in result["impact"]
    assert result["passed"] == IDS
    assert JourneyActionCoverage.model_validate(result["coverage"]).matches(
        GOALS, result["archive_sha256"], result["selection"]["graph_digest"],
    )
    repeated = prepare_bundle_repair({"passed": True}, context, select_repairs=False)
    again = await _validate(context, repair=repeated)
    assert again["baseline"]["source"] == "reused"
    assert again["selection"] == result["selection"]
    assert again["impact"]["execution_order"] == IDS
    assert [call.args[1] for call in host.runner.await_args_list[-2:]] == [a, b]


@pytest.mark.asyncio
async def test_repair_reports_first_failure_before_remaining_checks_and_detects_miss(host, monkeypatch, caplog):
    context = _context({**FILES, TASKS: PAGE.replace("Save changes", "Apply")})
    repair = _saved_repair(context)
    times = iter([0, 100, 110, 310, 310, 341, 342, 395])
    monkeypatch.setattr(validation, "monotonic_ns", lambda: next(times) * 1_000_000)
    original = host.runner.side_effect
    during_last_check = []

    async def fail(session, check, digest, fields):
        if session < 2:
            return await original(session, check, digest, fields)
        during_last_check.append((
            "first_failure_ms=31" in caplog.text,
            context["integration_tests_passed"], context["app_validation_status"],
        ))
        raise AssertionError("private fixture")

    host.runner.side_effect = fail
    result = await _validate(context, repair=repair)
    assert during_last_check == [(False, False, "pending"), (True, False, "pending")]
    impact = result["impact"]
    assert impact["execution_order"] == ["beta", "alpha"]
    assert impact["first_failure_ms"] == 31 and impact["candidate_ms"] == 84
    assert impact["missed_failures"] == ["alpha"]
    assert result["status"] == "failed" and result["failed"] == IDS
    assert "coverage" not in result and len(validation._observed) == 1
    assert "private fixture" not in caplog.text + json.dumps(result)
    assert len(host.sessions) == 4


@pytest.mark.asyncio
async def test_repair_orders_only_matches_for_the_new_save_in_a_larger_diff(host):
    books = "ui/pages/books.yaml"
    original = {**FILES, books: page("books")}
    goals = catalog(GOALS.journeys[0], journey("beta", journey_page_bindings(index(original))["/books"]))
    original[CATALOG] = goals.to_document()
    host.source.return_value = (host.record, original)
    context = _context({**original, TASKS: EDIT[TASKS], books: original[books].replace("My books", "All books")})
    result = await _validate(context, repair=_saved_repair(context, books))
    assert result["selection"]["journey_ids"] == IDS
    assert result["impact"]["execution_order"] == ["beta", "alpha"]
    assert result["passed"] == IDS


@pytest.mark.asyncio
async def test_candidate_feedback_follows_cleanup_and_precedes_remaining_checks(host, monkeypatch):
    context = _context({**FILES, TASKS: PAGE.replace("Save changes", "Apply")})
    context.update(chat_id="chat", workflow_name="AppGenerator")
    events = []
    diagnose = Mock(wraps=validation.diagnose_first_failure)
    monkeypatch.setattr(validation, "diagnose_first_failure", diagnose)

    async def emit(tool, *, stage_id, context_variables, live_only):
        events.append((tool, stage_id, context_variables.get("chat_id"), list(host.closed), diagnose.call_count,
                       len(host.sessions), context["app_validation_status"], context["integration_tests_passed"], live_only))

    monkeypatch.setattr(ui_tools, "emit_tool_progress_event", emit)
    host.runner.side_effect = [((CREATE,), ("new-task",)), ((UPDATE,), ("update",)),
                               AssertionError("private data"), AssertionError("another failure")]
    result = await _validate(context, repair=_saved_repair(context))
    assert events == [("validate_studio_build", "journey_failed", "chat", [0, 1, 2], 1, 3, "pending", False, True)]
    assert result["failed"] == IDS and "coverage" not in result
    assert result["impact"]["first_failure"] == {
        # This fixture only has an inventory, without a settled task batch.
        "journey_id": "beta", "related_paths": [TASKS], "task_ids": [],
    }
    assert "private data" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["baseline", "unverified", "cleanup", "scope", "snapshot", "timeout", "offline"])
async def test_feedback_is_scoped_and_never_controls_validation(host, monkeypatch, scenario):
    context = _context(EDIT)
    context.update(chat_id="chat", workflow_name="AppGenerator")
    sent = []

    async def emit(*args, **kwargs):
        sent.append(kwargs["stage_id"])
        if scenario == "timeout":
            await asyncio.sleep(10)
        raise RuntimeError("offline")

    monkeypatch.setattr(ui_tools, "emit_tool_progress_event", emit)
    run = host.runner.side_effect

    if scenario == "cleanup":
        preview = browser.sealed_preview

        @asynccontextmanager
        async def broken_cleanup(*args):
            async with preview(*args) as session:
                yield session
            if session == 2:
                raise AssertionError("preview cleanup")

        monkeypatch.setattr(browser, "sealed_preview", broken_cleanup)

    async def check(session, *args):
        if scenario == "baseline" and session == 0:
            raise AssertionError
        if session == 2 and scenario != "baseline":
            if scenario == "scope":
                context["chat_id"] = "different"
            if scenario == "snapshot":
                context["generated_files"][TASKS] = PAGE
            if scenario == "unverified":
                raise TimeoutError
            raise AssertionError
        return await run(session, *args)

    host.runner.side_effect = check
    digest = studio.artifact_snapshot_digest(context, context["generated_files"])
    async with asyncio.timeout(4):
        result = await validation.observe_journeys(EDIT, IMAGE, context, {"snapshot_digest": digest})
    assert len(host.closed) == 4
    assert sent == (["journey_failed"] if scenario in {"timeout", "offline"} else [])
    if scenario in {"baseline", "unverified", "cleanup"}:
        assert "first_failure" not in result["impact"]
        if scenario != "baseline":
            assert result["unverified"] == ["alpha"]
    else:
        assert result["failed"] == ["alpha"] and result["passed"] == ["beta"]
        assert "coverage" not in result
        if scenario in {"timeout", "offline"}:
            assert result["impact"]["first_failure"] == {
                "journey_id": "alpha", "related_paths": [TASKS], "task_ids": [],
            }


@pytest.mark.asyncio
async def test_repair_logging_failure_does_not_interrupt_validation(host, monkeypatch):
    context = _context({**FILES, TASKS: PAGE.replace("Save changes", "Apply")})
    log = Mock(side_effect=RuntimeError("broken sink"))
    monkeypatch.setattr(validation.logging.getLogger(validation.__name__), "warning", log)
    host.runner.side_effect = [((CREATE,), ("new-task",)), ((UPDATE,), ("update",)),
                               AssertionError("private fixture"), TimeoutError("private details")]
    result = await _validate(context, repair=_saved_repair(context))
    log.assert_called_once()
    assert result["failed"] == ["beta"] and result["unverified"] == ["alpha"]
    assert result["impact"]["comparison"] == "inconclusive" and "coverage" not in result
    assert len(host.sessions) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["unrelated", "missing_baseline", "unchanged", "interrupted"])
async def test_repair_priority_requires_current_saved_change_and_baseline(host, problem):
    context = _context(FILES if problem == "unchanged" else {**FILES, TASKS: PAGE.replace("Save changes", "Apply")})
    if problem == "missing_baseline":
        host.source.side_effect = ValueError("unavailable")
    if problem == "interrupted":
        _accept_tasks(context, FILES, {"pages": ("AppSchemaAgent", [TASKS])})
        prepare_bundle_repair({"passed": False, "diagnostics": [{"path": TASKS, "error": "failed"}]}, context)
        repair = prepare_bundle_repair({"passed": True}, context, select_repairs=False)
    else:
        repair = _saved_repair(context, MODULE if problem == "unrelated" else TASKS)
    result = await _validate(context, repair=repair)
    assert result["impact"]["execution_order"] == result["passed"] == IDS
    assert [call.args[1] for call in host.runner.await_args_list[-2:]] == [host.checks[key] for key in IDS]


@pytest.mark.asyncio
async def test_studio_cold_collects_then_reuses_only_the_exact_accepted_baseline(host):
    context = _context(EDIT)
    context["baseline_coverage"] = {"independent": True}
    result = await _validate(context)
    host.installed.assert_called_once_with(group="mozaiks.factory.journey_checks", name=GOALS.catalog_sha256)
    host.source.assert_awaited_once_with(context, "av_selected", include_binary=True, require_accepted=True)
    assert result["baseline"]["source"] == "collected"
    assert result["selection"]["journey_ids"] == ["alpha"]
    assert result["passed"] == IDS
    impact = result["impact"]
    assert impact["comparison"] == "measured" and impact["missed_failures"] == []
    assert impact["changed_files"] == [{"path": TASKS}]
    create, edit = impact["journeys"]
    assert create["matches"] == [{
        "changed_path": TASKS, "matched_node_id": "action:task_registry_create_task",
        "relationships": ["generated_from", "calls"],
    }]
    assert create["outcome"] == edit["outcome"] == "passed"
    assert edit["reason"] == "no_match" and edit["matches"] == []
    assert len(host.sessions) == 4
    assert "Private task text" not in json.dumps(result)
    coverage = JourneyActionCoverage.model_validate(result["coverage"])
    assert coverage.matches(GOALS, result["archive_sha256"], result["selection"]["graph_digest"])
    assert coverage.form_section_ids_by_journey == {"alpha": ("new-task",), "beta": ("update",)}
    assert coverage.action_paths_by_journey == {"alpha": (CREATE,), "beta": (UPDATE,)}

    other = _context({**FILES, TASKS: PAGE.replace("Save changes", "Apply")}, build="other")
    again = await _validate(other)
    assert host.source.await_count == 2
    assert again["baseline"]["source"] == "reused"
    assert again["selection"]["journey_ids"] == ["beta"]
    assert again["passed"] == IDS and len(host.sessions) == 6
    shared = await _validate(_context({**FILES, TASKS: PAGE.replace("My tasks", "Team tasks")}))
    assert shared["selection"]["journey_ids"] == IDS and len(host.sessions) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, "requirements.txt", ".env.example", "brand/logo.png", "ui/extra.txt"])
async def test_export_scaffolding_does_not_hide_or_fabricate_app_changes(host, changed):
    support = {"requirements.txt": "runtime==1", ".env.example": "VITE_APP_ID=demo", "brand/logo.png": b"logo"}
    if changed == "ui/extra.txt":
        # A skipped application file still makes the graph incomplete.
        support[changed] = "unchanged"
    host.source.return_value = (host.record, {**FILES, **support})
    files = {**EDIT, **support}
    if changed and changed != "ui/extra.txt":
        files[changed] = b"new" if changed.endswith(".png") else "changed"
    context = _context({key: value for key, value in files.items() if isinstance(value, str)})
    result = await validation.observe_journeys(files, IMAGE, context, {})
    assert result["selection"]["journey_ids"] == (IDS if changed else ["alpha"])
    assert result["passed"] == IDS and "VITE_APP_ID" not in json.dumps(result)
    if changed in {"requirements.txt", ".env.example", "brand/logo.png"}:
        assert result["baseline"]["source"] == "support_changed" and len(host.sessions) == 2
        assert result["impact"]["comparison"] == "inconclusive"
        assert "outside_selection_ms" not in result["impact"]
    if changed == "ui/extra.txt":
        assert "incomplete_source_scan" in result["impact"]["warnings"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "build", "owner", "image", "source"])
async def test_genesis_receipt_requires_fresh_owner_verified_source_and_same_identity(host, change):
    first = await _validate(_context(FILES, build="original"))
    assert first["selection"]["journey_ids"] == IDS
    assert first["impact"]["comparison"] == "baseline" and "missed_failures" not in first["impact"]
    host.source.assert_not_awaited()
    first["coverage"]["action_paths_by_journey"].clear()
    if change == "build":
        host.record.commit_metadata.metadata["build_id"] = "other"
    if change == "source":
        host.source.return_value = (host.record, {**FILES, TASKS: PAGE.replace("Add task", "New")})
    second = await _validate(
        _context(EDIT, owner="another" if change == "owner" else "owner"),
        image="sha256:" + "d" * 64 if change == "image" else IMAGE,
    )
    assert second["baseline"]["source"] == ("reused" if change == "none" else "collected")
    assert second["selection"]["journey_ids"] == ["alpha"]
    assert len(host.sessions) == (4 if change == "none" else 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["ownership", "workflow", "catalog", "failed", "unverified"])
async def test_unusable_accepted_evidence_keeps_all_journeys_and_runs_entire_candidate(host, problem):
    if problem == "ownership":
        host.source.side_effect = ValueError("secret")
    elif problem == "workflow":
        host.record.canonical_inputs_version["workflow_bundle"] = "av_workflow"
    elif problem == "catalog":
        host.source.return_value = (host.record, {**FILES, CATALOG: GOALS.to_document().replace("Ready", "Reset")})
    else:
        error = AssertionError if problem == "failed" else RuntimeError
        host.runner.side_effect = [error("secret"), ((UPDATE,), ("update",)),
                                   ((CREATE,), ("new-task",)), ((UPDATE,), ("update",))]
    result = await _validate(_context(EDIT))
    assert result["baseline"]["source"] in {"incomplete", "unavailable"}
    assert result["selection"]["journey_ids"] == IDS and result["passed"] == IDS
    assert result["impact"]["comparison"] == "inconclusive" and "missed_failures" not in result["impact"]
    assert "secret" not in json.dumps(result)


@pytest.mark.asyncio
async def test_failed_candidate_does_not_become_baseline_or_hide_unselected_failure(host, monkeypatch):
    # A cold baseline is separate from the two candidate previews.
    times = iter([0, 100, 110, 310, 310, 341, 342, 395])
    monkeypatch.setattr(validation, "monotonic_ns", lambda: next(times) * 1_000_000)
    host.runner.side_effect = [((CREATE,), ("new-task",)), ((UPDATE,), ("update",)),
                               ((CREATE,), ("new-task",)), AssertionError("secret")]
    result = await _validate(_context(EDIT))
    assert result["selection"]["journey_ids"] == ["alpha"]
    assert result["failed"] == ["beta"] and result["status"] == "failed"
    impact = result["impact"]
    assert impact["comparison"] == "measured" and impact["missed_failures"] == ["beta"]
    assert impact["first_failure"] == {"journey_id": "beta", "related_paths": [], "task_ids": []}
    assert impact["candidate_ms"] == 84 and impact["outside_selection_ms"] == 53
    assert impact["execution_order"] == IDS and impact["first_failure_ms"] == 84
    assert impact["journeys"][1] == {
        "journey_id": "beta", "reason": "no_match", "matches": [], "outcome": "failed", "elapsed_ms": 53,
    }
    assert "coverage" not in result and "secret" not in json.dumps(result)
    assert len(validation._observed) == 1


@pytest.mark.asyncio
async def test_unverified_preview_is_not_scored_as_a_successful_prediction(host):
    host.runner.side_effect = [((CREATE,), ("new-task",)), ((UPDATE,), ("update",)),
                               AssertionError("unexpected payload"), TimeoutError("private details")]
    result = await _validate(_context(EDIT))
    assert result["selection"]["journey_ids"] == ["alpha"]
    assert result["failed"] == ["alpha"] and result["unverified"] == ["beta"]
    assert result["impact"]["comparison"] == "inconclusive"
    assert result["impact"]["journeys"][1]["outcome"] == "unverified"
    assert "missed_failures" not in result["impact"]
    assert "outside_selection_ms" not in result["impact"] and "coverage" not in result
    assert "private details" not in json.dumps(result) and "unexpected payload" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("module", ["task_registry", "unrelated"])
async def test_backend_change_keeps_full_suite_and_distinguishes_page_calls_from_fallback(host, module):
    repo = f"modules/{module}/backend/repo.py"
    service = f"modules/{module}/backend/service.py"
    original = {**FILES, repo: "def load(): return 1", service: "from .repo import load"}
    host.source.return_value = (host.record, original)
    result = await _validate(_context({**original, repo: "def load(): return 2"}))
    assert result["selection"]["journey_ids"] == result["passed"] == IDS
    impact = result["impact"]
    if module == "task_registry":
        assert result["selection"]["reason"] == "impact"
        assert impact["comparison"] == "measured" and impact["warnings"] == []
        assert impact["missed_failures"] == []
        for row in impact["journeys"]:
            assert row["matches"] == [{
                "changed_path": repo, "matched_node_id": NODE, "relationships": ["contains", "calls"],
            }]
    else:
        assert result["selection"]["reason"] == "graph_incomplete"
        assert "uncovered_change" in impact["warnings"]
        assert impact["comparison"] == "inconclusive" and "missed_failures" not in impact
    assert impact["imports"] == [{"source": service, "target": repo}]
    assert impact["changed_files"] == [{"path": repo}]
    assert "def load" not in json.dumps(impact)


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["partial", "absent", "ambiguous", "pinned", "mounted"])
async def test_no_exact_host_suite_cannot_launch_any_executable_from_bundle(host, issue):
    context = _context(EDIT)
    integration = None
    if issue == "mounted":
        integration = {"metadata": {"source_artifact_version_id": "av_pinned"}}
    elif issue == "partial":
        host.checks.pop("alpha")
    elif issue == "pinned":
        context["workflow_bundle_artifact_version_id"] = "av_pinned"
    else:
        host.installed.return_value *= 0 if issue == "absent" else 2
    result = await _validate(context, integration=integration)
    assert result["status"] == "unavailable" and result["selection"]["journey_ids"] == IDS
    assert not host.sessions


@pytest.mark.asyncio
async def test_browser_opt_out_and_unsettled_materialization_do_not_collect(host, monkeypatch):
    monkeypatch.delenv("MOZAIKS_APP_BROWSER_CHECKS")
    await studio.finish_studio_validation(
        {"status": "success", "app_bundle_acceptance_result": {"passed": True}}, _context(EDIT),
    )
    monkeypatch.setenv("MOZAIKS_APP_BROWSER_CHECKS", "1")
    await studio.finish_studio_validation({"app_bundle_acceptance_result": {"passed": False}}, _context(EDIT))
    host.gate.assert_not_awaited()
    host.installed.assert_not_called()


@pytest.mark.asyncio
async def test_reuse_cannot_cross_an_accepted_record_boundary(host):
    first = await _validate(_context(EDIT))
    assert first["baseline"]["record_id"] == "av_selected"
    host.record.id = "av_other"
    other = _context(EDIT)
    other["revision_source_artifact_version_id"] = "av_other"
    second = await _validate(other)
    assert second["baseline"]["source"] == "collected"
    assert second["baseline"]["record_id"] == "av_other"
    assert len(host.sessions) == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("exception", [TimeoutError, ImportError])
async def test_advisory_failure_cannot_invalidate_required_checks(host, exception):
    host.installed.side_effect = exception("private")
    assert await _validate(_context(EDIT)) == {"status": "unverified"}
    assert not host.sessions


def test_form_field_names_must_resolve_unambiguously_including_nested_modals():
    other = PAGE.replace("id: update", "id: new").replace("name: title\n          label", "name: task-title\n          label")
    with pytest.raises(ValueError, match="Ambiguous Form"):
        validation._form_fields({TASKS: other})
