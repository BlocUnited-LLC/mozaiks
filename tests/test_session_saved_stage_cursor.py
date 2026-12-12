from copy import deepcopy

import pytest

from mozaiksai.core.session.model import SessionLifecycle, SessionState
from mozaiksai.core.session.persistence import SessionStateStore
from mozaiksai.core.session.router import SessionRouter
from tests.test_session_router import _FakePersistence


async def saved_build():
    persistence = _FakePersistence()
    store = SessionStateStore(persistence)
    session_id = store.session_id_for_scope("host", "owner", "selected")
    await store.upsert(SessionState(
        session_id=session_id, app_id="host", user_id="owner", target_app_id="selected",
        journey_key="build", journey_instance_id="journey", journey_total_steps=11,
        lifecycle_state=SessionLifecycle.ACTIVE, journey_position=4, current_workflow_id="DesignDocs",
        current_chat_id="open", artifact_version_refs={"design_docs": "approved"},
    ))
    selector = dict(
        app_id="host", user_id="owner", target_app_id="selected",
        journey_key="build", journey_instance_id="journey", journey_total_steps=11,
        expected_workflow_id="DesignDocs", expected_chat_id="open", expected_position=4,
        workflow_id="AppGenerator", chat_id="saved", journey_position=7,
    )
    return store, selector, (await persistence._coll("SessionRouterState"))._docs[session_id]


@pytest.mark.asyncio
async def test_restore_saved_stage_reselects_history_once():
    store, selector, original = await saved_build()
    scope = {key: selector[key] for key in ("app_id", "user_id", "target_app_id")}
    assert await store.restore_saved_stage_cursor(**selector)
    recovered = await store.load(**scope)
    assert (recovered.current_workflow_id, recovered.current_chat_id, recovered.journey_position) == ("AppGenerator", "saved", 7)
    assert recovered.lifecycle_state == SessionLifecycle.COMPLETED
    assert recovered.sequence_status.value == "in_progress" and recovered.sequence_completed_at is None
    assert recovered.artifact_version_refs == original["artifact_version_refs"]
    assert await store.restore_saved_stage_cursor(**selector)
    assert await store.load(**scope) == recovered
    assert not await store.restore_saved_stage_cursor(**{**selector, "chat_id": "different-generation"})

    persistence = store._persistence
    sessions = await persistence._coll()
    sessions._docs["saved"] = {
        "_id": "saved", "app_id": "host", "user_id": "owner", "workflow_name": "AppGenerator", "status": 2,
        "run_build_binding": {"target_app_id": "selected"}, "journey_key": "build", "journey_instance_id": "journey",
        "journey_position": 7, "journey_total_steps": 11,
    }
    router = SessionRouter(persistence=persistence, store=store, target_app_id="selected")
    resumed = await router.resolve_resume(app_id="host", user_id="owner")
    assert (resumed["chat_id"], resumed["workflow_id"], resumed["resolved_from"]) == ("saved", "AppGenerator", "session_state")
    assert resumed["session_state"]["lifecycle_state"] == "completed"
    assert resumed["session_state"]["sequence_status"] == "in_progress"


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("user_id", "other"), ("target_app_id", "other"), ("app_id", "other"),
    ("journey_instance_id", "another"), ("journey_position", 6), ("journey_total_steps", 8),
    ("current_chat_id", "newer"), ("active_revision_id", "revision"), ("active_change_request_id", "change"),
    ("pending_transition_id", "next"), ("pending_harness_decision", {"decision_id": "review"}),
    ("lifecycle_state", "awaiting_decision"), ("sequence_status", "stale"),
])
async def test_restore_saved_stage_preserves_a_different_cursor(field, value):
    store, selector, row = await saved_build()
    row[field] = value
    before = deepcopy(row)
    assert not await store.restore_saved_stage_cursor(**selector)
    coll = await store._coll()
    assert coll._docs == {before["_id"]: before}
