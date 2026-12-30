"""Restoring a record answer must only read the completed workflow's visible reply."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from mozaiksai.core.auth import UserPrincipal, dependencies, require_user_scope
from mozaiksai.core.workflow.orchestration_patterns import _project_ag2_wal_to_mozaiks_transport
from mozaiksai.core.workflow.workflow_manager import get_workflow_manager
from mozaiksai.hosts.routers import chat
from tests import test_auto_tool_message_replay as replay

durable = replay.durable
URL = "/api/chats/answer/library/CheckClaims/room"
ANSWER = "Check **147 books** → 925 books.\nReview the rewrite."
HEADER = "X-Mozaiks-Answer-SHA256"
DIGEST = hashlib.sha256(ANSWER.encode()).hexdigest()


@pytest.fixture
def endpoint(monkeypatch):
    state = SimpleNamespace(
        doc={"_id": "room", "app_id": "library", "workflow_name": "CheckClaims",
             "user_id": "reader", "status": 1},
        principal=UserPrincipal(user_id="reader", email=None, name=None, roles=[], scopes=[],
                                raw_claims={}, auth_provenance="token_validated"),
    )

    async def find_one(query, projection):
        if all(state.doc.get(key) == value for key, value in query.items()):
            return {key: state.doc[key] for key in projection if key in state.doc}
        return None

    collection = SimpleNamespace(find_one=find_one)
    monkeypatch.setattr(chat.runtime_app, "_chat_coll", AsyncMock(return_value=collection))
    monkeypatch.setattr(dependencies, "is_auth_enabled", lambda: True)
    monkeypatch.setitem(get_workflow_manager()._config_cache, "checkclaims", {
        "visual_agents": ["ClaimFindingsAgent", "Tool"],
        "tools": [{"agent": "Tool", "auto_tool_call": True}],
    })
    state.app = FastAPI()
    state.app.include_router(chat.router)
    state.app.dependency_overrides[require_user_scope] = lambda: state.principal
    return state


async def _get(state, digests=(DIGEST,)):
    transport = httpx.ASGITransport(app=state.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(URL, headers=[(HEADER, d) for d in digests])
    if response.status_code in (200, 404):
        assert response.headers["cache-control"] == "no-store"
    if response.status_code == 404:
        assert response.json() == {"detail": "Answer not found."}
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["token_validated", "local_development", "anonymous"])
async def test_refresh_matches_live_packet_without_another_start(endpoint, durable, identity):
    class Findings(BaseModel):
        agent_message: str
        private_score: int

    if identity != "token_validated":
        endpoint.principal.auth_provenance = identity
        endpoint.doc["user_id"] = endpoint.principal.user_id = "anonymous"
    body = {"agent_message": f" {ANSWER}\n", "private_score": 91}
    runner = SimpleNamespace(workflow_name="CheckClaims", channel_id="channel", wal=[
        {"event_type": "ag2.packet", "sender_id": agent, "envelope_id": agent,
         "event_data": {"body": body}} for agent in ("ClaimAnalysisAgent", "ClaimFindingsAgent")
    ])
    await _project_ag2_wal_to_mozaiks_transport(
        runner_result=runner, transport=durable.transport, persistence_manager=durable.pm,
        chat_id="room", app_id="library", initial_sequence=0,
        agent_name_by_id={agent: agent for agent in ("ClaimAnalysisAgent", "ClaimFindingsAgent")},
        structured_registry={"ClaimAnalysisAgent": Findings, "ClaimFindingsAgent": Findings},
    )
    durable.transport.send_event_to_ui.assert_awaited_once()
    live = durable.transport.send_event_to_ui.await_args.args[0]
    assert live["content"] == ANSWER and live["agent"] == "ClaimFindingsAgent"
    assert len(durable.events.docs) == 3  # Two hidden packets, one visual reply.
    for _ in range(2):
        response = await _get(endpoint)
        assert response.status_code == 200
        assert response.json() == {"chat_id": "room", "workflow_name": "CheckClaims", "answer": live["content"]}
    assert len(durable.events.docs) == 3
    durable.transport.send_event_to_ui.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"_id": "other"}, {"app_id": "other"}, {"user_id": "other"}, {"workflow_name": "Other"},
    {"status": 0}, {"status": 2}, {"status": "1"}, {"transport_purpose": "ask_carrier"},
])
async def test_fail_closed_before_loading_foreign_or_incomplete_history(endpoint, monkeypatch, change):
    endpoint.doc.update(change)
    history = AsyncMock()
    monkeypatch.setattr(chat.runtime_app.persistence_manager, "load_run_history", history)
    assert (await _get(endpoint)).status_code == 404
    endpoint.principal.auth_provenance = "local_development"
    endpoint.principal.user_id = "anonymous"
    assert (await _get(endpoint)).status_code == 404
    history.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["app_id", "chat_id"])
async def test_token_scope_enforced_before_lookup(endpoint, claim):
    setattr(endpoint.principal, claim, "other")
    assert (await _get(endpoint)).status_code == 403
    chat.runtime_app._chat_coll.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("digests", [(), ("",), ("abc",), (DIGEST.upper(),), (DIGEST, DIGEST)])
async def test_single_lowercase_digest_required_before_lookup(endpoint, digests):
    assert (await _get(endpoint, digests)).status_code == 404
    chat.runtime_app._chat_coll.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_final_visual_answer_survives_a_clarifying_exchange(endpoint, durable):
    question = "Which numbers should I check?"
    for text in (question, ANSWER):
        await durable.pm.append_run_assistant_message(
            chat_id="room", app_id="library", content=text, agent_name="ClaimFindingsAgent",
            metadata={"source": "ag2_network_wal", "presentation_only": True},
        )
        if text == question:
            await durable.pm.append_run_user_message(chat_id="room", app_id="library", content="The books.")
    assert (await _get(endpoint)).json()["answer"] == ANSWER
    earlier = hashlib.sha256(question.encode()).hexdigest()
    assert (await _get(endpoint, [earlier])).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "stale", "missing", "followup", "private", "auto", "trace", "hidden",
    "raw", "generic", "blank", "packet", "user",
])
async def test_no_fallback_to_unrelated_content_even_with_matching_digest(endpoint, durable, case):
    metadata = {"source": "ag2_network_wal", "presentation_only": True}
    text = {"blank": "  ", "packet": '{"private": 91}'}.get(case, ANSWER)
    agent = {"private": "ClaimAnalysisAgent", "auto": "Tool"}.get(case, "ClaimFindingsAgent")
    if case in {"trace", "hidden"}:
        metadata["ui_visibility"] = case
    elif case == "raw":
        metadata.pop("presentation_only")
    elif case == "generic":
        metadata["source"] = "agent"
    if case not in {"missing", "user"}:
        await durable.pm.append_run_assistant_message(
            chat_id="room", app_id="library", content=text, agent_name=agent, metadata=metadata,
        )
    if case in {"followup", "user"}:
        await durable.pm.append_run_user_message(chat_id="room", app_id="library", content=text)
    expected = "0" * 64 if case == "stale" else hashlib.sha256(text.strip().encode()).hexdigest()
    assert (await _get(endpoint, [expected])).status_code == 404
