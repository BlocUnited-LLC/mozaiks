from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from factory_app.workflows._shared.platform.saved_genesis_workbench import (
    prepare_saved_genesis_workbench,
    publish_saved_genesis_workbench,
)
from factory_app.workflows.AppGenerator.tools.app_validation import validation_files_digest
from factory_app.workflows.AppGenerator.tools.task_integrity import artifact_snapshot_digest
from mozaiksai.core.data.models import WorkflowUIState
from mozaiksai.core.session.build_binding import RunBuildBinding
from mozaiksai.core.transport.ui_tools import project_ui_tool_response_state


@pytest.fixture
def review():
    binding = RunBuildBinding(build_registry_id="registry", build_id="build", target_app_id="target", phase="genesis")
    files = {"app.json": '{"appId":"target"}'}
    source = {"run_build_binding": binding.model_dump(), "app_build_plan": {"name": "saved"},
              "app_task_batch_items": ["first"], "app_task_batch_results": [{"result": "done"}]}
    workbench = {"app_id": "factory", "target_app_id": "target", "build_registry_id": "registry",
                 "artifact_version_id": "version", "build_family": "app_bundle", "generated_files": files,
                 "app_validation_status": "passed",
                 "integration_test_result": {"passed": True, "snapshot_digest": artifact_snapshot_digest(source, files)}}
    bundle = {"workbench_ui": {"component": "AppWorkbench", "workflow_name": "AppGenerator"}, "app_id": "target",
              "artifact_version_id": "version", "source_workflow": "AppGenerator", "build_key": "app_bundle",
              "build_family": "app_bundle", "review": {"validation_status": "passed"}, "workbench": workbench}
    sessions = AsyncMock()
    sessions.find_one.return_value = source
    sessions.update_one.return_value = SimpleNamespace(matched_count=1)
    options = dict(sessions=sessions, app_id="factory", user_id="owner", binding=binding, source_chat_id="generation",
                   artifact_version_id="version", load_bundle=AsyncMock(return_value=bundle))
    return options, source, workbench


@pytest.mark.asyncio
async def test_passive_view_is_scoped_to_the_terminal_owner_chat_and_verified_files(review):
    options, _, workbench = review
    prepared = await prepare_saved_genesis_workbench(**options)
    await publish_saved_genesis_workbench(sessions=options['sessions'], prepared=prepared)
    query, writes = options["sessions"].update_one.await_args.args
    assert query == {"_id": "generation", "app_id": "factory", "user_id": "owner", "workflow_name": "AppGenerator",
                     "status": 2, "run_build_binding": options["binding"].model_dump(), "artifact_version_id": None,
                     "app_validation_fingerprint.bundle": validation_files_digest(workbench["generated_files"]),
                     "workflow_ui_state.pending_input_request": None, "workflow_ui_state.tool_calls": {"$in": [None, {}]},
                     "workflow_ui_state.last_artifact": None}
    assert set(writes["$set"]) == {"workflow_ui_state.last_artifact", "last_updated_at"}
    snapshot = writes["$set"]["workflow_ui_state.last_artifact"]
    ui = WorkflowUIState.model_validate({"last_artifact": snapshot}, strict=True)
    assert ui.last_artifact.component_type == "AppWorkbench"
    assert ui.last_artifact.tool_call_id is None and not ui.tool_calls and not ui.feedback_receipts
    restored = project_ui_tool_response_state(snapshot, chat_id="generation")
    assert restored["payload"]["interaction_type"] == "ui_surface"
    assert restored["payload"]["artifact_version_id"] == "version"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["other_owner", "unvalidated", "other_version", "modified_file", "changed_plan", "truncated_projection"])
async def test_wrong_source_or_unproven_digest_cannot_publish(review, change):
    options, source, workbench = review
    if change == "other_owner":
        options["sessions"].find_one.return_value = None
    elif change == "unvalidated":
        workbench["app_validation_status"] = "pending"
    elif change == "truncated_projection":
        options["load_bundle"].return_value["skipped_files"] = ["large.yaml: file_too_large"]
    elif change == "other_version":
        workbench["artifact_version_id"] = "foreign"
    elif change == "modified_file":
        workbench["generated_files"]["app.json"] += " "
    else:
        source["app_build_plan"] = {}
    with pytest.raises(ValueError):
        await prepare_saved_genesis_workbench(**options)
    options["sessions"].update_one.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("exact", [True, False])
async def test_conflicting_or_replayed_passive_snapshot_is_never_overwritten(review, exact):
    options, source, workbench = review
    sessions = options["sessions"]
    sessions.update_one.return_value = SimpleNamespace(matched_count=0)
    prepared = await prepare_saved_genesis_workbench(**options)
    prior_payload = {**prepared.view["payload"], "title": "Previous app name"}
    if not exact:
        prior_payload["generated_files"] = {"app.json": "changed"}
    sessions.find_one.return_value = {"workflow_ui_state": {"last_artifact": {
        **prepared.view, "updated_at": "previous", "payload": prior_payload,
    }}}
    if exact:
        await publish_saved_genesis_workbench(sessions=sessions, prepared=prepared)
    else:
        with pytest.raises(ValueError, match="different artifact"):
            await publish_saved_genesis_workbench(sessions=sessions, prepared=prepared)
    assert sessions.update_one.await_count == 1
