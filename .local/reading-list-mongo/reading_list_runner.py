"""Reading List handoff for the disposable, native Studio preview runner."""
import json
from urllib.parse import urlsplit

from factory_app.workflows._shared.artifact_bundle import read_artifact_bundle
from mozaiksai.core.artifacts import get_artifact_store
from mozaiksai.core.data.persistence.persistence_manager import AG2PersistenceManager
from mozaiksai.core.validation.compilation_inputs import resolve_pinned_workflow_bundle

from reading_list_chat import seed_reading_workbench


async def seed_registered_preview(*, mongo_uri, host_app_id, owner_user_id, target_app_id,
                                  build_registry_id, draft_id, persist=None, store=None):
    """Call only after the owned Studio database and draft registration are ready."""
    server = urlsplit(mongo_uri)
    if (server.scheme != "mongodb" or server.hostname != "127.0.0.1" or not server.port
            or server.username or server.password or server.query or server.fragment):
        raise ValueError("Expected the disposable runner's loopback MongoDB URI")
    persist = persist if persist is not None else AG2PersistenceManager()
    store = store if store is not None else get_artifact_store()
    coll = await persist._coll()
    ready = await coll.database.command("ping")
    if ready.get("ok") != 1:
        raise RuntimeError("Disposable Studio MongoDB is not ready")
    draft = await store.get_build_record(app_id=target_app_id, build_record_id=draft_id)
    if draft is None or draft.id != draft_id or draft.app_id != target_app_id:
        raise ValueError("Reading List draft registration is missing")
    pinned = await resolve_pinned_workflow_bundle(
        draft, app_id=target_app_id, owner_user_id=owner_user_id,
        build_registry_id=build_registry_id, artifact_store=store)
    if pinned is None:
        raise ValueError("Reading List draft has no pinned workflow bundle")
    files, diagnostics = await read_artifact_bundle(draft)
    if any(item.get("blocking") for item in diagnostics):
        raise ValueError("Reading List app archive failed preflight")
    return await seed_reading_workbench(
        persistence=persist, artifact_store=store, draft=draft, host_app_id=host_app_id,
        owner_user_id=owner_user_id, files=files)


async def handoff_registered_preview(*, run_browser, release, **draft):
    """The existing signed-in runner owns browser life and exact preview cleanup."""
    try:
        saved = await seed_registered_preview(**draft)
        assert set(saved) == {"appId", "workflow", "chatId", "artifactId", "buildRegistryId"}
        return await run_browser(json.dumps(saved, separators=(",", ":")))
    finally:
        await release()
