"""Opt in to committed StudioAdvisor turns on the authenticated Studio transport.

Validated agent output, a stored transcript and a socket found by chat ID alone
are all insufficient. The submitting task must still own its original socket.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass

from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketState

from mozaiksai.core.auth.dependencies import UserPrincipal
from mozaiksai.core.auth.websocket_auth import WebSocketUser
from mozaiksai.core.dashboard.actions import OverviewIntent, OverviewUnavailable
from mozaiksai.core.runtime.persistence.distributed_lock import assert_chat_mutable
from mozaiksai.core.session.model import PendingHarnessDecision, RoutingDecision, TriggerInput
from mozaiksai.core.session.overview import OverviewTurn
from mozaiksai.core.transport.session_registry import session_registry
from mozaiksai.core.transport.workflow_bridge import WorkflowBridgeMixin
from mozaiksai.hosts.studio_overview import OverviewHost

_ACTION = "confirm_recommended_workflow"
_origin: ContextVar[object | None] = ContextVar("studio_overview_socket", default=None)


class _OverviewOrigin:
    """The submit task inherits only a marker, never headers or a bearer token."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        marker = object()
        token = _origin.set(marker)
        scope["studio.overview_origin"] = marker
        try:
            await self.app(scope, receive, send)
        finally:
            scope.pop("studio.overview_origin", None)
            _origin.reset(token)


@dataclass(frozen=True)
class AdmittedProposal:
    """Trusted server input from the normal refinement harness, before any pending write."""

    principal: UserPrincipal
    dashboard: str
    advisor: str
    channel: str
    causation: str
    question: str
    trigger: TriggerInput
    decision: RoutingDecision
    pending: PendingHarnessDecision


def _subject(transport, turn: OverviewTurn) -> UserPrincipal:
    conn = transport.connections.get(turn.chat_id) or {}
    ws = conn.get("websocket")
    marker = _origin.get()
    if (marker is None or ws is None or ws.scope.get("studio.overview_origin") is not marker
            or transport._background_tasks.get(turn.chat_id) is not asyncio.current_task()
            or ws.client_state != WebSocketState.CONNECTED or ws.application_state != WebSocketState.CONNECTED
            or conn.get("active") is not True or conn.get("ws_id") != id(ws)
            or conn.get("workflow_name") != "StudioAdvisor" or conn.get("aliased_from_chat_id")
            or conn.get("app_id") != turn.app_id or conn.get("user_id") != turn.user_id
            or ws.path_params.get("chat_id") != turn.chat_id):
        raise OverviewUnavailable
    active = session_registry.get_active_workflow(conn["ws_id"])
    if (not active or active.chat_id != turn.chat_id or active.app_id != turn.app_id
            or active.user_id != turn.user_id or active.workflow_name != "StudioAdvisor"):
        raise OverviewUnavailable
    user = getattr(ws.state, "user", None)
    if (not isinstance(user, WebSocketUser) or not user.is_authenticated or user.chat_id is not None
            or user.user_id != turn.user_id or user.app_id not in (None, turn.app_id)
            or not isinstance(conn.get("token_exp"), int) or conn["token_exp"] <= time.time()
            or conn["token_exp"] != user.raw_claims.get("exp")):
        raise OverviewUnavailable
    assert_chat_mutable(app_id=turn.app_id, chat_id=turn.chat_id)
    return UserPrincipal(**asdict(user))


@dataclass(frozen=True)
class OverviewProducer:
    host: OverviewHost
    # Factory resolves the exact question and admitted build. It must not
    # persist a generic pending decision, launch or infer a replacement route.
    claim_turn: Callable[[UserPrincipal, str, OverviewTurn, Callable[[], UserPrincipal]], Awaitable[AdmittedProposal | None]]

    async def committed(self, turn: OverviewTurn, subject: Callable[[], UserPrincipal]) -> None:
        if not isinstance(turn, OverviewTurn) or turn.app_id != self.host.host_app_id:
            raise OverviewUnavailable
        principal = subject()
        dashboard = self.host.dashboard_for(turn.registry_id)
        handoff = self.host.for_chat(principal, dashboard, turn.chat_id)
        if not await handoff.can_propose(turn):
            return
        if subject() != principal:
            raise OverviewUnavailable
        admission = await self.claim_turn(principal, dashboard, turn, subject)
        if admission is None:
            return
        if (admission.principal != principal or admission.dashboard != dashboard
                or admission.advisor != turn.chat_id or admission.question != turn.question
                or admission.channel != turn.channel or admission.causation != turn.facts
                or admission.decision.is_full_restart is not True
                or (admission.decision.workflow_id, admission.decision.journey_id) != ("ValueEngine", "full_rebuild")):
            raise OverviewUnavailable
        await handoff.propose(
            OverviewIntent(action_id=_ACTION), trigger=admission.trigger, decision=admission.decision,
            pending=admission.pending, overview_turn=turn, subject=subject,
        )


def register_overview(app: FastAPI, producer: OverviewProducer) -> None:
    """Explicit host composition before startup. Never subscribe to pre-send events."""
    from mozaiksai.hosts.runtime import register_app_lifespan

    host = producer.host
    if (not host.registrations or not callable(producer.claim_turn)
            or getattr(app.state, "overview_registered", False)):
        raise OverviewUnavailable
    for dashboard, registry, target in host.registrations:
        if not dashboard or not registry or not target or host.dashboard_for(registry) != dashboard:
            raise OverviewUnavailable
    host.check_harness()

    @asynccontextmanager
    async def mount(instance: FastAPI):
        transport = getattr(instance.state, "simple_transport", None)
        if (not isinstance(transport, WorkflowBridgeMixin) or transport.on_committed_overview_turn is not None
                or getattr(instance.state, "overview_handoffs", None) is not None):
            raise OverviewUnavailable

        async def receive(turn: OverviewTurn) -> None:
            def subject() -> UserPrincipal:
                if (instance.state.overview_handoffs is not host or instance.state.simple_transport is not transport
                        or transport.on_committed_overview_turn is not receive):
                    raise OverviewUnavailable
                return _subject(transport, turn)

            await producer.committed(turn, subject)

        transport.on_committed_overview_turn = receive
        instance.state.overview_handoffs = host
        try:
            yield
        finally:
            if transport.on_committed_overview_turn is receive:
                transport.on_committed_overview_turn = None
            if getattr(instance.state, "overview_handoffs", None) is host:
                del instance.state.overview_handoffs

    app.add_middleware(_OverviewOrigin)
    register_app_lifespan(app, mount)
    app.state.overview_registered = True
