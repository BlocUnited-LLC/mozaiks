"""Seed an owner-bound, completed AppGenerator fixture chat without running AG2."""
from uuid import uuid4

from mozaiksai.core.data.models import WorkflowStatus
from mozaiksai.core.validation.compilation_inputs import record_build_binding
from mozaiksai.core.session.launcher import create_routed_chat_session


def validate_seed_parent(stored, draft, binding, owner_user_id):
    checks = (
        ("missing_record", stored is not None),
        ("wrong_owner", draft.commit_metadata.author_user_id == owner_user_id),
        ("wrong_app", draft.app_id == binding.target_app_id),
        ("wrong_artifact_type", draft.build_family == "app_bundle"),
        ("wrong_registered_status", draft.lifecycle_status in {"draft", "current"}),
        ("wrong_source_workflow", draft.source_workflow == "AppGenerator"),
        ("missing_source_chat", bool(draft.source_chat_id)),
        ("stored_record_changed", stored == draft),
    )
    for code, valid in checks:
        if not valid:
            raise ValueError(f"reading_parent_seed={code}")


async def seed_reading_workbench(*, persistence, artifact_store, draft, host_app_id, owner_user_id, files):
    binding = record_build_binding(draft)
    stored = await artifact_store.get_build_record(app_id=binding.target_app_id, build_record_id=draft.id)
    validate_seed_parent(stored, draft, binding, owner_user_id)
    workflow = "AppGenerator"
    chat = draft.source_chat_id
    coll = await persistence._coll()
    if await coll.find_one({"_id": chat}) is not None:
        raise ValueError("Disposable Reading List chat already exists")
    await create_routed_chat_session(
        workflow_id=workflow, app_id=host_app_id, user_id=owner_user_id,
        chat_id=chat, context_variables={}, trigger_meta={"trigger_source": "fixture"},
        session_fields={"run_build_binding": binding.model_dump()}, persistence_manager=persistence,
    )
    event = {
        "tool_name": "AppWorkbench", "component_type": "AppWorkbench",
        "tool_call_id": f"reading-fixture-{uuid4().hex}", "display": "artifact", "workflow_name": workflow,
        "payload": {
            "title": "App Workbench", "stage": "files_ready", "workflow_name": workflow,
            "description": "Deterministic Reading List fixture",
            "artifact_kind": "app_bundle", "artifact_key": "app_bundle",
            "artifact_version_id": draft.id, "target_app_id": draft.app_id, "app_id": host_app_id,
            "build_registry_id": binding.build_registry_id, "source_chat_id": chat,
            "generated_files": files,
        },
    }
    assert await persistence.update_last_artifact(chat_id=chat, app_id=host_app_id, artifact=event)
    assert await persistence.mark_chat_completed(chat, app_id=host_app_id)
    saved = await persistence.fetch_owned_workflow_artifact(
        app_id=host_app_id, user_id=owner_user_id, workflow_name=workflow, chat_id=chat)
    assert saved and saved["payload"] == event["payload"] and saved["tool_call_id"] == event["tool_call_id"]
    doc = await coll.find_one({"_id": chat, "user_id": owner_user_id, "workflow_name": workflow})
    assert doc and doc["status"] == int(WorkflowStatus.COMPLETED)
    assert doc["run_build_binding"] == binding.model_dump()
    return {"appId": host_app_id, "workflow": workflow, "chatId": chat,
            "artifactId": draft.id, "buildRegistryId": binding.build_registry_id}
