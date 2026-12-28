"""AG2 1.0 Network runner for Mozaiks workflow execution.

This module is the narrow boundary where Mozaiks drives AG2 Network primitives
directly. It does not load workflow YAML or create agents; callers pass already
validated declarations and already constructed AG2 agents.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, cast

from ag2.knowledge import KnowledgeStore, MemoryKnowledgeStore
from ag2.network import (
    EV_CHANNEL_CLOSED,
    EV_CONTEXT_SET,
    EV_PACKET,
    EV_TEXT,
    AgentTarget,
    ChannelAdapter,
    ChannelState,
    Envelope,
    Hub,
    HubClient,
    HumanClient,
    LocalLink,
    Passport,
    ProtocolError,
    Resume,
    Transition,
    TransitionGraph,
)
from ag2.network.client.handlers import default_handler

from mozaiksai.core.adapters.ag2_transition_conditions import (
    BootstrapBatchTransition,
    BootstrapInitialDispatch,
)
from mozaiksai.core.adapters.ag2_workflow_view import WorkflowHistoryAdapter
from mozaiksai.core.adapters.provider_refusal import refusal_in
from mozaiksai.core.adapters.structured_reply_correction import correct_structured_reply
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.workflow.context.authority import (
    AGENT_TEXT_WRITER,
    CONTEXT_BRIDGE_WRITER,
    LIVE_USER_CONTEXT_WRITER,
    PERSISTED_REPLAY_WRITER,
    SENTINEL_TEXT_TRIGGER_WRITER,
    ContextAuthorityError,
    ContextAuthorityPolicy,
    ContextWriterId,
    resolve_declared_context_writer,
)
from mozaiksai.core.workflow.context.frozen import detach
from mozaiksai.core.workflow.execution.network_graph import compile_transition_rules_to_graph
from mozaiksai.core.workflow.outputs.runtime_validation import (
    structured_model_for_agent,
    validate_agent_structured_output,
)

logger = logging.getLogger(__name__)


def _owned_ag2_http_clients(agents: Mapping[str, Any]) -> tuple[Any, ...]:
    clients: dict[int, Any] = {}
    for agent in agents.values():
        config = getattr(agent, "config", None)
        client = getattr(config, "http_client", None)
        if getattr(client, "_mozaiks_ag2_session_owned", False):
            clients[id(client)] = client
    return tuple(clients.values())


async def _close_owned_ag2_http_clients(clients: Sequence[Any]) -> None:
    for client in clients:
        try:
            await client.aclose()
        except Exception:
            logger.warning("AG2_SESSION_HTTP_CLIENT_CLOSE_FAILED", exc_info=True)


_INITIATOR_NAME = "mozaiks_user"
# A channel fails only after this long without progress; runs stay bounded by
# max_turns and tool attempt budgets, not by total elapsed time.
DEFAULT_IDLE_TIMEOUT_SECONDS = 300.0
# Bound for settling a cancelled channel wait; see _cancel_and_settle.
_CANCEL_SETTLE_SECONDS = 5.0
_CANCEL_SETTLE_INTERVAL_SECONDS = 0.1
# Envelopes that show a channel advancing: a committed agent turn, a
# checkpointed context write, or a message posted into the channel.
_PROGRESS_EVENT_TYPES = frozenset({EV_PACKET, EV_CONTEXT_SET, EV_TEXT})
# Close reasons that end a run as failed rather than completed.
_FAILED_CLOSE_REASONS = frozenset({"workflow_failed", "no_transition_matched", "max_turns"})
_TERMINAL_CHANNEL_STATES = frozenset({ChannelState.CLOSED, ChannelState.EXPIRED})
# The channel was already closed, so a message for it could not be delivered.
CHANNEL_TERMINAL_ERROR = "ag2_network_channel_terminal"
TASK_BATCH_RECOVERY_REQUIRED = "task_batch_recovery_required"
_context_checkpoint: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "ag2_authorized_context_checkpoint", default=None,
)
async def checkpoint_agent_context() -> None:
    """Persist authorized hook facts through the active AG2 channel before dispatch.

    Only an active packet hook can checkpoint its bound context bridge. AG2's
    existing context events and writer policy remain the persistence authority.
    """
    checkpoint = _context_checkpoint.get()
    if checkpoint is None:
        raise RuntimeError("no active AG2 packet context checkpoint")
    await checkpoint()


def _json_safe_key(value: Any) -> str:
    if isinstance(value, str):
        return value
    return str(value)


def _json_safe(value: Any, *, reject_key_collisions: bool = False) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    if isinstance(value, Mapping):
        serialized: dict[str, Any] = {}
        for key, item in value.items():
            safe_key = _json_safe_key(key)
            if reject_key_collisions and safe_key in serialized:
                raise ValueError("context mapping keys collide after JSON serialization")
            serialized[safe_key] = _json_safe(item, reject_key_collisions=reject_key_collisions)
        return serialized
    if isinstance(value, list | tuple | set):
        return [_json_safe(item, reject_key_collisions=reject_key_collisions) for item in value]
    if hasattr(value, "model_dump") and callable(value.model_dump):
        try:
            return _json_safe(value.model_dump(mode="json"), reject_key_collisions=reject_key_collisions)
        except TypeError:
            return _json_safe(value.model_dump(), reject_key_collisions=reject_key_collisions)
    return str(value)


def _json_safe_dict(value: Mapping[str, Any] | None) -> dict[str, Any]:
    serialized = _json_safe(dict(value or {}))
    if not isinstance(serialized, dict):
        return {}
    # Source corpora are durable app-context artifacts, not channel state. A
    # brownfield scan can contain millions of characters and overflow MongoDB's
    # 16 MB document limit when AG2 appends its WAL. Retrieval tools resolve the
    # artifact by context-version reference when this projection is applied.
    source_bundle = serialized.get("source_context_bundle")
    if isinstance(source_bundle, (dict, list)):
        try:
            source_size = len(json.dumps(source_bundle, ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError):
            source_size = 0
        if source_size > 256_000:
            serialized["source_context_bundle"] = None
    return serialized


def _authorized_context_updates(
    updates: Mapping[str, Any] | None,
    *,
    writer_id: ContextWriterId,
    context_authority_policy: ContextAuthorityPolicy | None,
    elevated_writer_id: ContextWriterId | None = None,
) -> dict[str, Any]:
    if not updates:
        return {}
    if elevated_writer_id is not None and (
        writer_id != AGENT_TEXT_WRITER or elevated_writer_id != SENTINEL_TEXT_TRIGGER_WRITER
    ):
        raise ContextAuthorityError("context_authority.untrusted_writer_attribution")
    safe: dict[str, Any] = {}
    for key, value in updates.items():
        clean_key = str(key or "").strip()
        if not clean_key:
            continue
        effective_writer = writer_id
        if elevated_writer_id is not None:
            effective_writer = resolve_declared_context_writer(
                clean_key,
                base_writer=writer_id,
                declared_writer=elevated_writer_id,
                policy=context_authority_policy,
            )
        if context_authority_policy is not None:
            context_authority_policy.require_can_write(clean_key, writer_id=effective_writer, operation="set")
        safe[clean_key] = value
    return safe


async def _attach_human_client(
    *,
    hub: Hub,
    hub_client: HubClient,
    name: str,
) -> HumanClient:
    """Reconnect AG2's durable human identity to a freshly opened Hub client.

    AG2 exposes ``HubClient.attach`` for Agents but has no public human-client
    counterpart yet. Keep this compatibility seam localized until AG2 adds it.
    """
    agent_id = hub.find_agent_id(name)
    if agent_id is None:
        raise RuntimeError(f"AG2 human identity {name!r} was not hydrated")
    client_link = await hub_client._ensure_connected_async()  # noqa: SLF001
    passport = await hub.get_agent(agent_id)
    resume = await hub.get_resume(agent_id)
    rule = await hub.get_rule(agent_id)
    hub.bind_endpoint(client_link.endpoint_id, agent_id)
    hub_client._cache_passport(passport)  # noqa: SLF001
    human = HumanClient(
        passport=passport,
        resume=resume,
        rule=rule,
        hub=hub,
        hub_client=hub_client,
    )
    hub_client._clients[agent_id] = human  # type: ignore[assignment]  # noqa: SLF001
    return human


class _PendingTurnReplayBlocked(RuntimeError):
    """A declared worker has uncertain execution recorded by the AG2 Hub."""


def _pending_batch_checkpoint(wal: Sequence[Envelope], channel_id: str, speaker: str) -> bool:
    """A checkpoint belongs to the pending turn only until its parent packet commits."""
    for event in reversed(wal):
        if event.event_type in {EV_TEXT, EV_PACKET}:
            break
        if event.event_type != EV_CONTEXT_SET or event.sender_id != speaker:
            continue
        updates = event.event_data.get("set")
        if not isinstance(updates, Mapping):
            continue
        for key, value in updates.items():
            meta = value.get("_meta") if isinstance(value, Mapping) else None
            if (
                isinstance(meta, Mapping)
                and meta.get("evidence_version") == 1
                and meta.get("parent_channel_id") == channel_id
                and meta.get("result_context_key") == key
                and meta.get("batch_id")
            ):
                return True
    return False


async def _resume_pending_agent_turns(
    *,
    hub: Any,
    channel_id: str,
    agent_clients: Mapping[str, Any],
    workflow_name: str,
    chat_id: str,
    pending_turn_replay: Mapping[str, str] | None = None,
) -> int:
    """Re-fire turns that AG2 persisted as pending before process loss."""

    pending_clients = []
    for name, client in agent_clients.items():
        pending = await hub.pending_turns_for(client.agent_id)
        if any(turn.channel_id == channel_id for turn in pending):
            pending_clients.append((name, client))
    blocked = []
    for name, _client in pending_clients:
        replay_policy = (pending_turn_replay or {}).get(name, "allow")
        if replay_policy not in ("allow", "block"):
            raise ValueError(f"invalid pending_turn_replay for agent {name!r}: {replay_policy!r}")
        if replay_policy == "block":
            blocked.append(name)
    if blocked:
        # Preflight every pending turn before replaying any allowed agent.
        raise _PendingTurnReplayBlocked(
            f"ag2_pending_turn_replay_blocked channel={channel_id} agents={','.join(blocked)}; "
            "interrupted worker execution is uncertain"
        )
    total = 0
    # Recovery must not rediscover downstream turns already receiving live delivery.
    for name, client in pending_clients:
        replayed = int(await client.resume_pending_turns())
        total += replayed
        if replayed:
            logger.info(
                "AG2_PENDING_TURNS_RESUMED workflow=%s chat=%s agent=%s count=%d",
                workflow_name,
                chat_id,
                name,
                replayed,
            )
    return total


def _closed_reason_from_wal(wal: Sequence[Any]) -> tuple[bool, str | None]:
    """Return the terminal channel reason after pending-turn recovery, if any."""

    closed_envelope = next(
        (
            envelope
            for envelope in reversed(wal)
            if str(getattr(envelope, "event_type", "") or "") == EV_CHANNEL_CLOSED
        ),
        None,
    )
    if closed_envelope is None:
        return False, None
    reason = str((getattr(closed_envelope, "event_data", {}) or {}).get("reason") or "")
    return True, reason or None


async def _accepted_packet_closes_channel(hub: Any, channel_id: str, envelope: Any) -> bool:
    """Ask AG2's channel adapter whether accepting ``envelope`` closes the channel.

    The hub delivers a packet before it applies the close that accepting the
    packet decided, and a durable store yields between the two. AG2 can pick
    the user as next speaker and still close on max_turns in the same accept,
    so a packet addressed to the user is not a pause until AG2 says so.
    """
    metadata = await hub.get_channel(channel_id)
    if metadata.is_terminal():
        return True
    state = hub.adapter_state(channel_id)
    if state is None:
        return False
    decision = hub.adapter_for(channel_id).on_accepted(metadata, envelope, state)
    return decision.next_state in _TERMINAL_CHANNEL_STATES


def _declared_failure_message(
    context_vars: Mapping[str, Any], *, key: str | None, close_reason: str | None,
) -> str | None:
    """Return the workflow's explanation for a graph-declared failure, if it wrote one."""
    if not key or close_reason != "workflow_failed":
        return None
    value = context_vars.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _canonical_build_context_value(value: Any) -> str:
    """Compare immutable views and stored values in the channel's JSON form."""
    return json.dumps(
        _json_safe(detach(value), reject_key_collisions=True),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _require_current_build_context(
    *,
    saved: Mapping[str, Any],
    policy: ContextAuthorityPolicy | None,
) -> None:
    """Prevent durable channel state from restoring stale projection authority."""
    if policy is None:
        return
    from mozaiksai.core.session.build_context import load_trusted_build_context

    current = load_trusted_build_context(policy)
    for key in sorted(policy.build_context_keys):
        error = f"context_authority.stale_build_context workflow={policy.workflow_name} key={key}"
        try:
            matches = (
                _canonical_build_context_value(saved.get(key))
                == _canonical_build_context_value(current.get(key))
            )
        except (TypeError, ValueError) as exc:
            raise ContextAuthorityError(error) from exc
        if not matches:
            raise ContextAuthorityError(error)


@dataclass(frozen=True, slots=True)
class AdmittedBatchDispatch:
    """A server-verified batch start on a new parent network channel."""

    trigger_agent: str
    execute: Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class AG2NetworkRunnerRequest:
    """Already-loaded workflow execution inputs for the AG2 Network runner."""

    workflow_name: str
    chat_id: str
    app_id: str
    agents: Mapping[str, Any]
    transition_rules: Sequence[Mapping[str, Any]]
    initial_agent_name: str
    initial_message: str | None
    context_variables: Mapping[str, Any] = field(default_factory=dict)
    structured_registry: Mapping[str, Any] = field(default_factory=dict)
    max_turns: int | None = None
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS
    agent_text_context_deriver: Callable[[str, str], Mapping[str, Any]] | None = None
    agent_output_handler: Callable[[str, Any], Awaitable[None]] | None = None
    admitted_batch: AdmittedBatchDispatch | None = None
    context_authority_policy: ContextAuthorityPolicy | None = None
    # ---------------------------------------------------------------------------
    # AG2 KnowledgeStore injection seam
    # ---------------------------------------------------------------------------
    # Accepts an AG2-native KnowledgeStore instance (ag2.knowledge.KnowledgeStore
    # protocol). When None the runner creates a fresh MemoryKnowledgeStore per
    # Hub — the safe default for direct local/test use. The runtime adapter
    # supplies the chat-scoped Mongo implementation for durable continuation.
    #
    # Lifecycle notes:
    #   - One Hub is created per workflow run (or per live session, kept alive for
    #     paused runs). Hub.close() does NOT close the store; store lifetime is
    #     owned by the caller that constructs it.
    #   - A durable operator-owned store (e.g. SqliteKnowledgeStore or
    #     RedisKnowledgeStore) may be intentionally shared across runs. The caller
    #     is responsible for namespace isolation and lifecycle management.
    #   - Two runs that receive distinct store instances will not share AG2
    #     workflow memory between them.
    #
    # Security notes:
    #   - Injected KnowledgeStore code and storage are trusted operator runtime
    #     configuration. The store can observe AG2 workflow/network memory for
    #     every run that uses it.
    #   - Production credentials (keys, tokens) must not flow into generated app
    #     bundles through this seam; configure the store outside bundle artifacts.
    #   - This seam does not grant production mutation authority over Mozaiks
    #     tenant or platform data; AG2 memory/knowledge controls are engine-level,
    #     not Mozaiks-level authority.
    knowledge_store: KnowledgeStore | None = None
    resume_existing_only: bool = False
    rebind_model: bool = False
    resume_context_updates: Mapping[str, Any] = field(default_factory=dict)
    persisted_replay_context: Mapping[str, Any] = field(default_factory=dict)
    # Declared by orchestrator.yaml: the context key whose text explains why
    # the transition graph ended the run as workflow_failed.
    failure_message_key: str | None = None


@dataclass(slots=True)
class AG2NetworkRunnerResult:
    """Serializable summary of one AG2 Network workflow channel run."""

    status: RunStatus
    workflow_name: str
    chat_id: str
    app_id: str
    channel_id: str | None = None
    close_reason: str | None = None
    # The workflow's own explanation of a workflow_failed close, read from its
    # declared failure_message_key. ``error`` keeps the runtime diagnostic.
    failure_message: str | None = None
    context_variables: dict[str, Any] = field(default_factory=dict)
    structured_outputs: list[dict[str, Any]] = field(default_factory=list)
    agent_name_by_id: dict[str, str] = field(default_factory=dict)
    wal: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    live_run: Any | None = None
    # Set only after the live channel accepts this specific user message.
    # Run settlement can fail after admission, so status alone is not enough.
    input_accepted: bool | None = None
    # Never inferred from transcript history, task recovery, or startup.
    committed_input_id: str | None = None


async def _idle_human_turn(hub: Any, channel_id: str, human: str, agent_ids: Sequence[str]) -> bool:
    if getattr(hub.adapter_state(channel_id), "expected_next_speaker", None) not in {"user", human}:
        return False
    for agent_id in agent_ids:
        if agent_id != human and any(t.channel_id == channel_id for t in await hub.pending_turns_for(agent_id)):
            return False
    return True


async def model_change_checkpoint(store: KnowledgeStore, workflow_name: str) -> str:
    """Inspect the persisted channel without registering agents, replaying turns or starting timers."""
    if not await store.exists("/"):
        return "new"
    hub = Hub(store, ttl_sweep_interval=0, expectation_sweep_interval=0)
    hub.register_adapter(cast(ChannelAdapter, WorkflowHistoryAdapter()))
    try:
        await hub.hydrate()
        channels = await hub.list_channels(state=ChannelState.ACTIVE)
        if len(channels) == 1:
            channel = channels[0]
            if channel.labels.get("workflow_name") in {None, "", workflow_name} and await _idle_human_turn(
                hub, channel.channel_id, channel.creator_id, [p.agent_id for p in channel.participants],
            ):
                return "idle"
        return "busy"
    finally:
        await hub.close()


class AG2NetworkRunner:
    """Execute one workflow as an AG2 1.0 Network workflow channel."""

    async def run(self, request: AG2NetworkRunnerRequest) -> AG2NetworkRunnerResult:
        # Bind workflow-level trace context so all tasks spawned during this
        # run inherit the workflow name and chat ID without parameter threading.
        from mozaiksai.core.tracing.context import bind_trace_id
        bind_trace_id(
            request.chat_id,
            workflow_name=request.workflow_name,
            chat_id=request.chat_id,
            app_id=request.app_id,
        )

        initial_agent_name = str(request.initial_agent_name or "").strip()
        validation_error = self._validate_request(request, initial_agent_name)
        if validation_error:
            await _close_owned_ag2_http_clients(_owned_ag2_http_clients(request.agents))
            return AG2NetworkRunnerResult(
                status=RunStatus.FAILED,
                workflow_name=request.workflow_name,
                chat_id=request.chat_id,
                app_id=request.app_id,
                error=validation_error,
            )

        owned_http_clients = _owned_ag2_http_clients(request.agents)
        try:
            hub = await Hub.open(
                request.knowledge_store if request.knowledge_store is not None else MemoryKnowledgeStore(),
                ttl_sweep_interval=0,
                expectation_sweep_interval=0,
            )
        except BaseException:
            await _close_owned_ag2_http_clients(owned_http_clients)
            raise
        # Native WorkflowAdapter narrows the generic protocol's state types.
        hub.register_adapter(cast(ChannelAdapter, WorkflowHistoryAdapter()))
        turn_failure_listener = _TurnFailureListener()
        hub.register_listener(turn_failure_listener)  # type: ignore[arg-type]
        progress_listener = _ChannelProgressListener()
        hub.register_listener(progress_listener)  # type: ignore[arg-type]
        idle_timeout_seconds = float(request.idle_timeout_seconds or DEFAULT_IDLE_TIMEOUT_SECONDS)
        link = LocalLink(hub)
        hub_clients: list[HubClient] = []
        channel_id: str | None = None
        keep_live_run = False
        failure_task: asyncio.Task | None = None
        event_task: asyncio.Task | None = None

        try:
            active_channels = [
                metadata
                for metadata in await hub.list_channels(state=ChannelState.ACTIVE)
                if str((getattr(metadata, "labels", {}) or {}).get("workflow_name") or "")
                in {"", request.workflow_name}
            ]
            if len(active_channels) > 1:
                raise RuntimeError("multiple_active_ag2_network_channels")
            existing_channel = active_channels[0] if active_channels else None
            if request.context_authority_policy is not None:
                try:
                    _require_current_build_context(
                        saved=(getattr(hub.adapter_state(existing_channel.channel_id), "context_vars", {}) or {}
                               if existing_channel is not None else request.context_variables),
                        policy=request.context_authority_policy,
                    )
                except ContextAuthorityError as exc:
                    logger.warning("AG2 resume rejected: %s", exc)
                    return AG2NetworkRunnerResult(
                        status=RunStatus.FAILED,
                        workflow_name=request.workflow_name,
                        chat_id=request.chat_id,
                        app_id=request.app_id,
                        channel_id=existing_channel.channel_id if existing_channel is not None else None,
                        error="ag2_network_stale_build_context",
                    )
            if existing_channel is None:
                # Never open another channel over a settled chat-scoped WAL,
                # including old sessions whose lifecycle projection stayed at 0.
                for metadata in await hub.list_channels():
                    if str((getattr(metadata, "labels", {}) or {}).get("workflow_name") or "") not in {
                        "", request.workflow_name,
                    }:
                        continue
                    closed, reason = _closed_reason_from_wal(await hub.read_wal(metadata.channel_id))
                    if closed:
                        return AG2NetworkRunnerResult(
                            status=RunStatus.FAILED,
                            workflow_name=request.workflow_name,
                            chat_id=request.chat_id,
                            app_id=request.app_id,
                            channel_id=metadata.channel_id,
                            close_reason=reason,
                            failure_message=_declared_failure_message(
                                getattr(hub.adapter_state(metadata.channel_id), "context_vars", {}) or {},
                                key=request.failure_message_key,
                                close_reason=reason,
                            ),
                            error=CHANNEL_TERMINAL_ERROR,
                        )
            if request.resume_existing_only and existing_channel is None:
                return AG2NetworkRunnerResult(
                    status=RunStatus.FAILED,
                    workflow_name=request.workflow_name,
                    chat_id=request.chat_id,
                    app_id=request.app_id,
                    error="ag2_network_channel_not_found",
                )

            initiator_hc = HubClient(link, hub=hub)
            hub_clients.append(initiator_hc)
            if hub.find_agent_id(_INITIATOR_NAME) is None:
                initiator = await initiator_hc.register_human(
                    Passport(name=_INITIATOR_NAME),
                    resume=Resume(claimed_capabilities=["workflow_start"]),
                )
            else:
                initiator = await _attach_human_client(
                    hub=hub,
                    hub_client=initiator_hc,
                    name=_INITIATOR_NAME,
                )

            agent_clients = {}
            agent_id_by_name: dict[str, str] = {
                _INITIATOR_NAME: initiator.agent_id,
                "user": initiator.agent_id,
            }
            for agent_name, agent in request.agents.items():
                name = str(agent_name or "").strip()
                if not name:
                    continue
                hub_client = HubClient(link, hub=hub)
                hub_clients.append(hub_client)
                client = await hub_client.attach(
                    agent,
                    name,
                    passport=Passport(name=name),
                    resume=Resume(claimed_capabilities=[name]),
                    # Workflow tools and topology are contract-owned. AG2's
                    # optional plugin adds undeclared channel/delegation tools.
                    attach_plugin=False,
                )
                agent_clients[name] = client
                agent_id_by_name[name] = client.agent_id

            for name, client in agent_clients.items():
                self_routing = any(
                    rule.get("source_agent") == name and rule.get("target_agent") == name
                    for rule in request.transition_rules
                )
                _install_context_update_handler(
                    agent=request.agents[name],
                    client=client,
                    agent_name=name,
                    run_identity=(request.workflow_name, request.app_id, request.chat_id),
                    agent_text_context_deriver=request.agent_text_context_deriver,
                    agent_output_handler=request.agent_output_handler,
                    context_authority_policy=request.context_authority_policy,
                    broadcast_audience=list(dict.fromkeys(agent_id_by_name.values())) if self_routing else None,
                    channel_context_provider=lambda channel: getattr(hub.adapter_state(channel), "context_vars", {}) or {},
                    structured_model=structured_model_for_agent(request.structured_registry, name),
                )

            if initial_agent_name not in agent_clients:
                raise ValueError(f"initial agent {initial_agent_name!r} did not register")

            channel: Any
            if existing_channel is None:
                graph = self._compile_graph_with_initiator(
                    transition_rules=request.transition_rules,
                    initial_agent_name=initial_agent_name,
                    agent_id_by_name=agent_id_by_name,
                    max_turns=request.max_turns,
                    context_authority_policy=request.context_authority_policy,
                    batch_trigger=request.admitted_batch.trigger_agent if request.admitted_batch else None,
                )
                channel = await initiator.open(
                    type="workflow",
                    target=[client.agent_id for client in agent_clients.values()],
                    knobs={
                        "graph": graph.to_dict(),
                        "context_vars": _json_safe_dict(request.context_variables),
                    },
                    labels={
                        "workflow_name": request.workflow_name,
                        **({"admitted_batch": request.admitted_batch.trigger_agent} if request.admitted_batch else {}),
                    },
                )
            else:
                channel = existing_channel
            channel_id = channel.channel_id
            def _agent_names() -> dict[str, str]:
                return {
                    initiator.agent_id: "user",
                    **{client.agent_id: name for name, client in agent_clients.items()},
                }

            history_cursor = 0

            async def _snapshot_result(
                *,
                status: RunStatus,
                close_reason: str | None = None,
                error: str | None = None,
            ) -> AG2NetworkRunnerResult:
                state = hub.adapter_state(channel.channel_id)
                wal = await hub.read_wal(channel.channel_id)
                # A packet can reach the observer before its subsequent close
                # event. The durable channel closure takes precedence over pause.
                channel_closed, persisted_reason = _closed_reason_from_wal(wal)
                if channel_closed:
                    close_reason = persisted_reason
                    if status is not RunStatus.FAILED:
                        status = RunStatus.COMPLETED
                if close_reason in _FAILED_CLOSE_REASONS:
                    status = RunStatus.FAILED
                    error = error or close_reason
                context_vars = getattr(state, "context_vars", {}) or {}
                failure_message = _declared_failure_message(
                    context_vars, key=request.failure_message_key, close_reason=close_reason,
                )
                agent_name_by_id = _agent_names()
                structured_outputs, validation_error = _validate_wal_structured_outputs(
                    wal=wal[history_cursor:],
                    agent_name_by_id=agent_name_by_id,
                    structured_registry=request.structured_registry,
                )
                if validation_error:
                    return AG2NetworkRunnerResult(
                        status=RunStatus.FAILED,
                        workflow_name=request.workflow_name,
                        chat_id=request.chat_id,
                        app_id=request.app_id,
                        channel_id=channel.channel_id,
                        close_reason=close_reason,
                        context_variables={},
                        structured_outputs=[],
                        agent_name_by_id=agent_name_by_id,
                        wal=[_envelope_to_dict(envelope) for envelope in wal],
                        error=validation_error,
                    )
                return AG2NetworkRunnerResult(
                    status=status,
                    workflow_name=request.workflow_name,
                    chat_id=request.chat_id,
                    app_id=request.app_id,
                    channel_id=channel.channel_id,
                    close_reason=close_reason,
                    failure_message=failure_message,
                    context_variables=_json_safe_dict(context_vars),
                    structured_outputs=structured_outputs,
                    agent_name_by_id=agent_name_by_id,
                    wal=[_envelope_to_dict(envelope) for envelope in wal],
                    error=error,
                )

            if existing_channel is None:
                if request.admitted_batch is not None:
                    try:
                        await self._start_admitted_batch(
                            request, initiator, channel_id, getattr(hub.adapter_state(channel_id), "context_vars", {}),
                        )
                    except Exception as exc:
                        logger.exception("Admitted task batch failed on channel %s", channel_id)
                        await initiator.close_channel(channel_id, reason="workflow_failed")
                        return await _snapshot_result(status=RunStatus.FAILED, error=str(exc))
                await initiator.send(channel_id, request.initial_message or ".", audience=None)
            else:
                if (existing_channel.labels or {}).get("admitted_batch") and not any(
                    entry.event_type in {EV_TEXT, EV_PACKET} for entry in await hub.read_wal(channel.channel_id)
                ):
                    # A process stopped before the first native dispatch. Some workers
                    # may already have run; only a newly admitted stage may restart them.
                    return await _snapshot_result(status=RunStatus.FAILED, error="interrupted_admitted_task_batch")
                speaker = getattr(hub.adapter_state(channel_id), "expected_next_speaker", None)
                if request.rebind_model and speaker not in {"user", initiator.agent_id}:
                    return await _snapshot_result(status=RunStatus.FAILED, error="ag2_model_rebind_requires_user_turn")
                # AG2 still expects the parent speaker during a task batch, even
                # after the last worker settles. Replaying it would ask the model
                # before the batch can reject a duplicate dispatch.
                if speaker and speaker not in {"user", initiator.agent_id} and _pending_batch_checkpoint(
                    await hub.read_wal(channel_id), channel_id, speaker,
                ):
                    paused = await _snapshot_result(
                        status=RunStatus.PAUSED, close_reason=TASK_BATCH_RECOVERY_REQUIRED,
                        error="This task batch was interrupted. Recover the saved checkpoint before continuing. "
                              "No model request was repeated.",
                    )
                    paused.input_accepted = False
                    return paused
                if request.resume_existing_only and request.structured_registry and await _idle_human_turn(
                    hub, channel_id, initiator.agent_id, [p.agent_id for p in existing_channel.participants],
                ):
                    # Settled replies predate this client's schema. Preserve the full
                    # transcript for transport repair, never promote it to new output.
                    history_cursor = len(await hub.read_wal(channel_id))
                try:
                    resumed_pending_turns = await _resume_pending_agent_turns(
                        hub=hub,
                        channel_id=channel.channel_id,
                        agent_clients=agent_clients,
                        workflow_name=request.workflow_name,
                        chat_id=request.chat_id,
                        pending_turn_replay={
                            name: ("block" if request.rebind_model else getattr(agent, "_mozaiks_pending_turn_replay", "allow"))
                            for name, agent in request.agents.items()
                        },
                    )
                except _PendingTurnReplayBlocked as exc:
                    return await _snapshot_result(status=RunStatus.FAILED, error=str(exc))
                if resumed_pending_turns:
                    resumed_wal = await hub.read_wal(channel.channel_id)
                    channel_closed, close_reason = _closed_reason_from_wal(resumed_wal)
                    if channel_closed:
                        return await _snapshot_result(
                            status=RunStatus.COMPLETED,
                            close_reason=close_reason,
                        )

                live_run = _AG2LiveWorkflowRun(
                    workflow_name=request.workflow_name,
                    chat_id=request.chat_id,
                    app_id=request.app_id,
                    hub=hub,
                    hub_clients=tuple(hub_clients),
                    initiator=initiator,
                    channel_id=channel.channel_id,
                    turn_failure_listener=turn_failure_listener,
                    progress_listener=progress_listener,
                    owned_http_clients=owned_http_clients,
                    agent_name_by_id=_agent_names(),
                    snapshot_result=_snapshot_result,
                    idle_timeout_seconds=idle_timeout_seconds,
                    context_authority_policy=request.context_authority_policy,
                    knowledge_store=request.knowledge_store,
                )
                if resumed_pending_turns:
                    recovered = await live_run._wait_for_settlement(seen_envelope_ids=set())
                    if recovered.status is not RunStatus.PAUSED:
                        return recovered
                if request.persisted_replay_context:
                    await live_run.apply_persisted_replay_context(request.persisted_replay_context)
                if request.initial_message:
                    result = await live_run.continue_with_user_message(
                        request.initial_message,
                        context_updates=request.resume_context_updates,
                    )
                    keep_live_run = result.live_run is not None
                    return result
                if request.resume_context_updates:
                    await live_run.apply_context_updates(request.resume_context_updates)
                result = await _snapshot_result(
                    status=RunStatus.PAUSED,
                    close_reason="awaiting_user_input",
                )
                if result.status is not RunStatus.PAUSED:
                    return result
                keep_live_run = True
                return live_run.hand_back(result)

            failure_task = asyncio.create_task(
                turn_failure_listener.wait_for_failure(channel.channel_id)
            )
            loop = asyncio.get_running_loop()
            wait_started = loop.time()

            while True:
                remaining = progress_listener.idle_deadline(
                    channel.channel_id, since=wait_started, idle_timeout_seconds=idle_timeout_seconds,
                ) - loop.time()
                if remaining <= 0:
                    raise TimeoutError(progress_listener.idle_error(
                        channel.channel_id,
                        idle_timeout_seconds=idle_timeout_seconds,
                        agent_name_by_id=_agent_names(),
                    ))

                event_task = asyncio.create_task(
                    initiator.wait_for_channel_event(
                        channel_id=channel.channel_id,
                        predicate=lambda envelope: envelope.event_type in {EV_CHANNEL_CLOSED, EV_PACKET},
                        timeout=remaining,
                    )
                )

                done, pending = await asyncio.wait(
                    {event_task, failure_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if failure_task in done:
                    await _cancel_and_settle(event_task)
                    failure = failure_task.result()
                    wal = await hub.read_wal(channel.channel_id)
                    state = hub.adapter_state(channel.channel_id)
                    agent_name_by_id = _agent_names()
                    failed_agent = agent_name_by_id.get(
                        failure["agent_id"], failure["agent_id"]
                    )
                    return AG2NetworkRunnerResult(
                        status=RunStatus.FAILED,
                        workflow_name=request.workflow_name,
                        chat_id=request.chat_id,
                        app_id=request.app_id,
                        channel_id=channel.channel_id,
                        context_variables=_json_safe_dict(getattr(state, "context_vars", {}) or {}),
                        agent_name_by_id=agent_name_by_id,
                        wal=[_envelope_to_dict(envelope) for envelope in wal],
                        error=_turn_failure_error(failure, failed_agent),
                    )

                if failure_task in pending:
                    pending.remove(failure_task)

                try:
                    event_env = event_task.result()
                except TimeoutError:
                    # Progress recorded during the wait moves the deadline.
                    continue
                finally:
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)

                if event_env.event_type == EV_CHANNEL_CLOSED:
                    failure_task.cancel()
                    await asyncio.gather(failure_task, return_exceptions=True)
                    return await _snapshot_result(
                        status=RunStatus.COMPLETED,
                        close_reason=str(event_env.event_data.get("reason") or "") or None,
                    )

                state = hub.adapter_state(channel.channel_id)
                expected_next_speaker = str(getattr(state, "expected_next_speaker", "") or "").strip()
                if expected_next_speaker in {"user", initiator.agent_id}:
                    if await _accepted_packet_closes_channel(hub, channel.channel_id, event_env):
                        # AG2 is closing the channel on this packet; settle on the close.
                        continue
                    failure_task.cancel()
                    await asyncio.gather(failure_task, return_exceptions=True)
                    result = await _snapshot_result(
                        status=RunStatus.PAUSED,
                        close_reason="awaiting_user_input",
                    )
                    if result.status is not RunStatus.PAUSED:
                        return result
                    keep_live_run = True
                    return _AG2LiveWorkflowRun(
                        workflow_name=request.workflow_name,
                        chat_id=request.chat_id,
                        app_id=request.app_id,
                        hub=hub,
                        hub_clients=tuple(hub_clients),
                        initiator=initiator,
                        channel_id=channel.channel_id,
                        turn_failure_listener=turn_failure_listener,
                        progress_listener=progress_listener,
                        owned_http_clients=owned_http_clients,
                        agent_name_by_id=_agent_names(),
                        snapshot_result=_snapshot_result,
                        idle_timeout_seconds=idle_timeout_seconds,
                        context_authority_policy=request.context_authority_policy,
                        knowledge_store=request.knowledge_store,
                    ).hand_back(result)
        except TimeoutError as exc:
            wal = await hub.read_wal(channel_id) if channel_id else []
            state = hub.adapter_state(channel_id) if channel_id else None
            return AG2NetworkRunnerResult(
                status=RunStatus.FAILED,
                workflow_name=request.workflow_name,
                chat_id=request.chat_id,
                app_id=request.app_id,
                channel_id=channel_id,
                context_variables=_json_safe_dict(getattr(state, "context_vars", {}) or {}),
                wal=[_envelope_to_dict(envelope) for envelope in wal],
                error=str(exc) or progress_listener.idle_error(
                    channel_id or "", idle_timeout_seconds=idle_timeout_seconds, agent_name_by_id={},
                ),
            )
        except Exception as exc:
            wal = await hub.read_wal(channel_id) if channel_id else []
            logger.error(
                "AG2 network run failed workflow=%s chat=%s: %s",
                request.workflow_name,
                request.chat_id,
                exc,
                exc_info=True,
            )
            return AG2NetworkRunnerResult(
                status=RunStatus.FAILED,
                workflow_name=request.workflow_name,
                chat_id=request.chat_id,
                app_id=request.app_id,
                channel_id=channel_id,
                wal=[_envelope_to_dict(envelope) for envelope in wal],
                error="internal_error",
            )
        finally:
            await _cancel_and_settle(failure_task, event_task)
            if not keep_live_run:
                for hub_client in reversed(hub_clients):
                    try:
                        await hub_client.close()
                    except Exception as _hc_exc:
                        logger.warning(
                            "AG2_HUB_CLIENT_CLOSE_FAILED workflow=%s chat=%s: %s",
                            request.workflow_name,
                            request.chat_id,
                            _hc_exc,
                        )
                try:
                    await hub.close()
                except Exception as _hub_exc:
                    logger.warning(
                        "AG2_HUB_CLOSE_FAILED workflow=%s chat=%s: %s",
                        request.workflow_name,
                        request.chat_id,
                        _hub_exc,
                    )
                await _close_owned_ag2_http_clients(owned_http_clients)

    @staticmethod
    async def _start_admitted_batch(
        request: AG2NetworkRunnerRequest, initiator: Any, channel_id: str, channel_context: Mapping[str, Any],
    ) -> None:
        from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge

        batch = request.admitted_batch
        assert batch is not None
        bridge = getattr(request.agents[batch.trigger_agent], "_mozaiks_context_bridge", None)
        if not isinstance(bridge, ContextVariablesBridge):
            raise ValueError("admitted batch requires its run-bound context bridge")
        identity = (request.workflow_name, request.app_id, request.chat_id)
        bridge._hydrate_channel_context(channel_context, policy=request.context_authority_policy, run_identity=identity)

        async def checkpoint() -> None:
            updates = bridge.consume_authorized_context_updates(policy=request.context_authority_policy, run_identity=identity)
            if updates.get("set") or updates.get("delete"):
                await initiator.send_envelope(Envelope(
                    channel_id=channel_id, sender_id=initiator.agent_id, audience=[],
                    event_type=EV_CONTEXT_SET, event_data=_json_safe_dict(updates),
                ))

        token = _context_checkpoint.set(checkpoint)
        try:
            await batch.execute(channel_id)
        finally:
            try:
                await checkpoint()
            finally:
                _context_checkpoint.reset(token)

    @staticmethod
    def _validate_request(request: AG2NetworkRunnerRequest, initial_agent_name: str) -> str | None:
        if request.admitted_batch and (
            request.resume_existing_only or request.admitted_batch.trigger_agent not in request.agents
        ):
            return "admitted task batch requires a registered trigger in a new run"
        if request.rebind_model and not request.resume_existing_only:
            return "a model change requires an existing-channel resume"
        if request.persisted_replay_context and not request.resume_existing_only:
            return "persisted replay requires an existing-channel resume"
        if request.persisted_replay_context and request.context_authority_policy is None:
            return "context_authority.replay_policy_unavailable"
        if not request.agents:
            return "AG2NetworkRunner requires at least one agent"
        if not initial_agent_name:
            return "AG2NetworkRunner requires initial_agent_name"
        if initial_agent_name not in request.agents:
            return f"initial agent {initial_agent_name!r} is not registered"
        for name, agent in request.agents.items():
            replay_policy = getattr(agent, "_mozaiks_pending_turn_replay", "allow")
            if replay_policy not in ("allow", "block"):
                return f"invalid pending_turn_replay for agent {name!r}: {replay_policy!r}"
        return None

    @staticmethod
    def _compile_graph_with_initiator(
        *,
        transition_rules: Sequence[Mapping[str, Any]],
        initial_agent_name: str,
        agent_id_by_name: Mapping[str, str],
        max_turns: int | None,
        context_authority_policy: ContextAuthorityPolicy | None,
        batch_trigger: str | None = None,
    ) -> TransitionGraph:
        graph = compile_transition_rules_to_graph(
            transition_rules,
            initial_agent_name=initial_agent_name,
            agent_id_by_name=agent_id_by_name,
            max_turns=max_turns,
            context_authority_policy=context_authority_policy,
        )
        initiator_id = agent_id_by_name[_INITIATOR_NAME]
        initial_agent_id = agent_id_by_name[initial_agent_name]
        bootstrap = [Transition(
            when=BootstrapInitialDispatch(source_agent_id=initiator_id),
            then=AgentTarget(initial_agent_id), priority=-1,
        )]
        if batch_trigger is not None:
            rules = [dict(rule, source_agent="user") for rule in transition_rules if rule.get("source_agent") == batch_trigger]
            if not rules:
                raise ValueError(f"admitted batch trigger {batch_trigger!r} has no declared continuation")
            continuation = compile_transition_rules_to_graph(
                rules, initial_agent_name="user", agent_id_by_name=agent_id_by_name,
                context_authority_policy=context_authority_policy,
            )
            edges = continuation.to_dict()["transitions"]
            bootstrap = [
                Transition(
                    when=BootstrapBatchTransition(initiator_id, edge["when"]), then=transition.then,
                    priority=transition.priority - 2 * len(edges) - 2,
                )
                for edge, transition in zip(edges, continuation.transitions, strict=True)
            ]
            bootstrap.append(Transition(
                when=BootstrapInitialDispatch(initiator_id), then=continuation.default_target, priority=-1,
            ))
        return TransitionGraph(
            initial_speaker=initiator_id,
            transitions=[*bootstrap, *graph.transitions],
            default_target=graph.default_target,
            max_turns=None if graph.max_turns is None else graph.max_turns + 1,
        )


class _AG2LiveWorkflowRun:
    """Process-local handle for an AG2 workflow channel paused on user input."""

    workflow_model: str | None = None

    def __init__(
        self,
        *,
        workflow_name: str,
        chat_id: str,
        app_id: str,
        hub: Any,
        hub_clients: Sequence[Any],
        initiator: Any,
        channel_id: str,
        turn_failure_listener: _TurnFailureListener,
        progress_listener: _ChannelProgressListener,
        owned_http_clients: Sequence[Any],
        agent_name_by_id: Mapping[str, str],
        snapshot_result: Callable[..., Awaitable[AG2NetworkRunnerResult]],
        idle_timeout_seconds: float,
        context_authority_policy: ContextAuthorityPolicy | None,
        knowledge_store: KnowledgeStore | None = None,
    ) -> None:
        self.workflow_name = workflow_name
        self.chat_id = chat_id
        self.app_id = app_id
        self.channel_id = str(channel_id)
        self._hub = hub
        self._hub_clients = tuple(hub_clients)
        self._initiator = initiator
        self._turn_failure_listener = turn_failure_listener
        self._progress_listener = progress_listener
        self._owned_http_clients = tuple(owned_http_clients)
        self._agent_name_by_id = dict(agent_name_by_id)
        self._snapshot_result: Callable[..., Awaitable[AG2NetworkRunnerResult]] = snapshot_result
        self._idle_timeout_seconds = idle_timeout_seconds
        self._closed = False
        self._lock = asyncio.Lock()
        self._wal_cursor = 0
        self._knowledge_store = knowledge_store
        self._context_authority_policy = context_authority_policy

    async def can_rebind_model(self) -> bool:
        """Only rebuild clients at a human turn with no unfinished agent work."""
        async with self._lock:
            return not self._closed and await _idle_human_turn(
                self._hub, self.channel_id, self._initiator.agent_id, tuple(self._agent_name_by_id),
            )

    async def continue_with_user_message(
        self,
        message: str,
        *,
        context_updates: Mapping[str, Any] | None = None,
    ) -> AG2NetworkRunnerResult:
        try:
            return await self._continue_with_user_message(message, context_updates=context_updates)
        except asyncio.CancelledError:
            await self.close()
            raise

    async def _continue_with_user_message(
        self,
        message: str,
        *,
        context_updates: Mapping[str, Any] | None = None,
    ) -> AG2NetworkRunnerResult:
        async with self._lock:
            if self._closed:
                return AG2NetworkRunnerResult(
                    status=RunStatus.FAILED,
                    workflow_name=self.workflow_name,
                    chat_id=self.chat_id,
                    app_id=self.app_id,
                    channel_id=self.channel_id,
                    error="live_ag2_channel_closed",
                    input_accepted=False,
                )

            ended = await self._ended_result()
            if ended is not None:
                return ended

            try:
                _require_current_build_context(
                    saved=getattr(self._hub.adapter_state(self.channel_id), "context_vars", {}) or {},
                    policy=self._context_authority_policy,
                )
            except ContextAuthorityError as exc:
                logger.warning("AG2 live resume rejected: %s", exc)
                await self.close()
                return AG2NetworkRunnerResult(
                    status=RunStatus.FAILED,
                    workflow_name=self.workflow_name,
                    chat_id=self.chat_id,
                    app_id=self.app_id,
                    channel_id=self.channel_id,
                    error="ag2_network_stale_build_context",
                    input_accepted=False,
                )

            prior_wal = await self._hub.read_wal(self.channel_id)
            self._wal_cursor = max(self._wal_cursor, len(prior_wal))
            seen_envelope_ids = {
                str(getattr(envelope, "envelope_id", "") or "")
                for envelope in prior_wal
            }

            try:
                if context_updates:
                    await self._apply_context_updates(context_updates)
                sent_id = await self._initiator.send(
                    self.channel_id,
                    str(message or "."),
                    audience=None,
                )
            except ProtocolError:
                ended = await self._ended_result()
                if ended is None:
                    raise
                return ended

            result = await self._wait_for_settlement(seen_envelope_ids=seen_envelope_ids)
            result.input_accepted = True
            result.wal = list(result.wal[self._wal_cursor :])
            self._wal_cursor += len(result.wal)
            if result.status is RunStatus.PAUSED:
                from .ag2_knowledge_store import MongoAG2KnowledgeStore

                store = self._knowledge_store
                if (isinstance(store, MongoAG2KnowledgeStore)
                        and store.writable_for(app_id=self.app_id, chat_id=self.chat_id)
                        and any(e["envelope_id"] == sent_id and e["sender_id"] == self._initiator.agent_id
                                and e["channel_id"] == self.channel_id and e["event_type"] == EV_TEXT
                                for e in result.wal)):
                    result.committed_input_id = sent_id
                result.live_run = self
            else:
                await self.close()
            return result

    def hand_back(self, result: AG2NetworkRunnerResult) -> AG2NetworkRunnerResult:
        """Attach this run to the paused ``result`` its caller is about to report.

        The caller projects ``result.wal``, so later results from this handle
        start after it. Without this, the first result after the pause carried
        the already-reported transcript again.
        """
        self._wal_cursor = max(self._wal_cursor, len(result.wal))
        result.live_run = self
        return result

    async def end_if_closed(self) -> AG2NetworkRunnerResult | None:
        """Return this run's terminal result when AG2 has already closed its channel.

        Releases the handle when it does. ``None`` means the channel is open and
        still waiting for the user.
        """
        async with self._lock:
            if self._closed:
                return None
            return await self._ended_result()

    async def _ended_result(self) -> AG2NetworkRunnerResult | None:
        metadata = await self._hub.get_channel(self.channel_id)
        if not metadata.is_terminal():
            return None
        # A run waiting for its user did not finish its workflow, whatever closed it.
        result = await self._snapshot_result(
            status=RunStatus.FAILED,
            close_reason=str(metadata.close_reason or "") or None,
            error=CHANNEL_TERMINAL_ERROR,
        )
        result.input_accepted = False
        result.wal = list(result.wal[self._wal_cursor :])
        self._wal_cursor += len(result.wal)
        await self.close()
        return result

    async def apply_context_updates(self, updates: Mapping[str, Any]) -> None:
        async with self._lock:
            if self._closed:
                raise RuntimeError("live_ag2_channel_closed")
            await self._apply_context_updates(updates)

    async def apply_persisted_replay_context(self, updates: Mapping[str, Any]) -> None:
        """Restore scoped durable state without treating it as user input."""
        async with self._lock:
            if self._closed:
                raise RuntimeError("live_ag2_channel_closed")
            policy = self._context_authority_policy
            if not isinstance(policy, ContextAuthorityPolicy):
                raise ContextAuthorityError("context_authority.replay_policy_unavailable")
            safe_updates = policy.filter_for_replay(
                updates,
                writer_id=PERSISTED_REPLAY_WRITER,
            )
            from mozaiksai.core.session.build_context import revalidate_build_context

            safe_updates = revalidate_build_context(policy, safe_updates)
            if safe_updates:
                await self._post_context_set(safe_updates)

    async def _apply_context_updates(self, updates: Mapping[str, Any]) -> None:
        safe_updates = _authorized_context_updates(
            updates,
            writer_id=LIVE_USER_CONTEXT_WRITER,
            context_authority_policy=self._context_authority_policy,
        )
        await self._post_context_set(safe_updates)

    async def _post_context_set(self, updates: Mapping[str, Any]) -> None:
        await self._initiator.post_envelope(
            Envelope(
                channel_id=self.channel_id,
                sender_id=self._initiator.agent_id,
                audience=[],
                event_type=EV_CONTEXT_SET,
                event_data={"set": _json_safe_dict(updates), "delete": []},
            )
        )

    async def _wait_for_settlement(
        self,
        *,
        seen_envelope_ids: set[str],
    ) -> AG2NetworkRunnerResult:
        failure_task = asyncio.create_task(
            self._turn_failure_listener.wait_for_failure(self.channel_id)
        )
        event_task: asyncio.Task | None = None
        loop = asyncio.get_running_loop()
        wait_started = loop.time()
        try:
            while True:
                remaining = self._progress_listener.idle_deadline(
                    self.channel_id, since=wait_started, idle_timeout_seconds=self._idle_timeout_seconds,
                ) - loop.time()
                if remaining <= 0:
                    break

                event_task = asyncio.create_task(
                    self._initiator.wait_for_channel_event(
                        channel_id=self.channel_id,
                        predicate=lambda envelope: envelope.event_type
                        in {EV_CHANNEL_CLOSED, EV_PACKET}
                        and str(getattr(envelope, "envelope_id", "") or "")
                        not in seen_envelope_ids,
                        timeout=remaining,
                    )
                )
                done, pending = await asyncio.wait(
                    {event_task, failure_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if failure_task in done:
                    await _cancel_and_settle(event_task)
                    failure = failure_task.result()
                    result = await self._snapshot_result(
                        status=RunStatus.FAILED,
                        error=_turn_failure_error(failure, failure["agent_id"]),
                    )
                    return result

                if failure_task in pending:
                    pending.remove(failure_task)

                try:
                    event_env = event_task.result()
                except TimeoutError:
                    # Progress recorded during the wait moves the deadline.
                    continue
                finally:
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)

                if event_env.event_type == EV_CHANNEL_CLOSED:
                    return await self._snapshot_result(
                        status=RunStatus.COMPLETED,
                        close_reason=str(event_env.event_data.get("reason") or "") or None,
                    )

                state = self._hub.adapter_state(self.channel_id)
                expected_next_speaker = str(
                    getattr(state, "expected_next_speaker", "") or ""
                ).strip()
                if expected_next_speaker in {"user", self._initiator.agent_id}:
                    if await _accepted_packet_closes_channel(self._hub, self.channel_id, event_env):
                        # AG2 is closing the channel on this packet; settle on the close.
                        continue
                    return await self._snapshot_result(
                        status=RunStatus.PAUSED,
                        close_reason="awaiting_user_input",
                    )
        finally:
            await _cancel_and_settle(failure_task, event_task)

        return await self._snapshot_result(
            status=RunStatus.FAILED,
            error=self._progress_listener.idle_error(
                self.channel_id,
                idle_timeout_seconds=self._idle_timeout_seconds,
                agent_name_by_id=self._agent_name_by_id,
            ),
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for hub_client in reversed(self._hub_clients):
            try:
                await hub_client.close()
            except Exception as exc:
                logger.warning(
                    "AG2_LIVE_HUB_CLIENT_CLOSE_FAILED workflow=%s chat=%s: %s",
                    self.workflow_name,
                    self.chat_id,
                    exc,
                )
        try:
            await self._hub.close()
        except Exception as exc:
            logger.warning(
                "AG2_LIVE_HUB_CLOSE_FAILED workflow=%s chat=%s: %s",
                self.workflow_name,
                self.chat_id,
                exc,
            )
        await _close_owned_ag2_http_clients(self._owned_http_clients)


def _packet_body_text(event_data: Mapping[str, Any]) -> str:
    body = event_data.get("body")
    if isinstance(body, str):
        return body
    if isinstance(body, (dict, list)):
        return json.dumps(body, ensure_ascii=False, default=str)
    return str(body or "")


# AG2-WP-007: AG2 packs a channel turn's raw ``reply.body``, so a reply that fails
# the agent's structured output is corrected by the factory's tool-less twin before
# AG2 packs it (see mozaiksai.core.adapters.structured_reply_correction).
_NO_INSTANCE_ASK = object()


def _correct_this_turns_ask(
    agent: Any, *, agent_name: str, structured_model: Any, correction_agent: Any,
) -> Callable[[], None]:
    """Route one turn's ``Agent.ask`` through bounded schema correction and return its restore.

    AG2's notify handler calls ``client.agent.ask`` once per turn. The override lives
    only for that turn, like the per-turn send hook, and restores whatever ``ask``
    the instance had before.
    """
    instance_ask = vars(agent).get("ask", _NO_INSTANCE_ASK)
    original_ask = agent.ask

    async def _ask_with_schema_correction(*msg: Any, **kwargs: Any) -> Any:
        reply = await original_ask(*msg, **kwargs)
        return await correct_structured_reply(
            reply, agent_name=agent_name, structured_model=structured_model,
            correction_agent=correction_agent, dependencies=kwargs.get("dependencies"),
        )

    agent.ask = _ask_with_schema_correction

    def _restore() -> None:
        if instance_ask is _NO_INSTANCE_ASK:
            del agent.ask
        else:
            agent.ask = instance_ask

    return _restore


def _install_context_update_handler(
    *,
    agent: Any,
    client: Any,
    agent_name: str,
    run_identity: tuple[str, str, str],
    agent_text_context_deriver: Callable[[str, str], Mapping[str, Any]] | None = None,
    agent_output_handler: Callable[[str, Any], Awaitable[None]] | None = None,
    context_authority_policy: ContextAuthorityPolicy | None = None,
    broadcast_audience: list[str] | None = None,
    channel_context_provider: Callable[[str], Mapping[str, Any]] | None = None,
    structured_model: Any | None = None,
) -> None:
    """Commit Mozaiks tool context mutations through AG2 workflow packets.

    AG2 Workflow routing reads ``WorkflowState.context_vars``. Mozaiks tools
    receive ``ContextVariablesBridge`` for ergonomics, so this adapter consumes
    bridge mutations and declarative agent-text state triggers at round end and
    merges them into the outgoing AG2 ``EV_PACKET.context_updates`` payload
    before AG2 selects the next speaker.
    """

    from mozaiksai.core.workflow.agents.factory import ContextVariablesBridge

    bridge = getattr(agent, "_mozaiks_context_bridge", None)
    tool_outcome = getattr(agent, "_mozaiks_tool_outcome", None)
    if bridge is not None:
        if not isinstance(bridge, ContextVariablesBridge):
            raise ContextAuthorityError("context_authority.untrusted_bridge")
        bridge._bind_run(run_identity, context_authority_policy)
    if (
        bridge is None and agent_text_context_deriver is None and context_authority_policy is None
        and agent_output_handler is None and broadcast_audience is None and structured_model is None
    ):
        return

    handler_lock = asyncio.Lock()

    async def _handle_envelope(envelope: Any) -> None:
        if bridge is not None:
            if channel_context_provider is not None:
                bridge._hydrate_channel_context(
                    channel_context_provider(envelope.channel_id),
                    policy=context_authority_policy, run_identity=run_identity,
                )
            else:
                bridge.clear_context_updates()
        original_send_envelope = client.send_envelope

        async def _send_with_context_updates(out_envelope: Any) -> str:
            if (
                str(getattr(out_envelope, "event_type", "") or "") == EV_PACKET
                and str(getattr(out_envelope, "channel_id", "") or "")
                == str(getattr(envelope, "channel_id", "") or "")
            ):
                event_data = _json_safe_dict(getattr(out_envelope, "event_data", {}) or {})
                if broadcast_audience is not None and out_envelope.audience is None:
                    # AG2 broadcasts exclude the sender. Explicit delivery enables
                    # self-edges; AG2's can_send probe still owns turn selection.
                    out_envelope.audience = list(broadcast_audience)
                if tool_outcome is not None and (event_data.get("routing") or {}).get("kind") in {"handoff", "finish"}:
                    raise ValueError(f"tool_outcome.requires_declared_graph:{agent_name}")
                if agent_output_handler is not None:
                    async def _checkpoint() -> None:
                        if bridge is None:
                            raise RuntimeError("AG2 packet checkpoint requires a bound context bridge")
                        updates = bridge.consume_authorized_context_updates(
                            policy=context_authority_policy, run_identity=run_identity,
                        )
                        if updates.get("set") or updates.get("delete"):
                            await original_send_envelope(Envelope(
                                channel_id=out_envelope.channel_id,
                                sender_id=client.agent_id,
                                audience=[],
                                event_type=EV_CONTEXT_SET,
                                event_data=_json_safe_dict(updates),
                            ))

                    checkpoint_token = _context_checkpoint.set(_checkpoint)
                    try:
                        await agent_output_handler(agent_name, out_envelope)
                    except Exception:
                        # Preserve tool/batch facts without committing a reply that
                        # would advance the graph after a failed required task.
                        if bridge is not None:
                            updates = bridge.consume_authorized_context_updates(
                                policy=context_authority_policy, run_identity=run_identity,
                            )
                            if updates.get("set") or updates.get("delete"):
                                await original_send_envelope(Envelope(
                                    channel_id=out_envelope.channel_id,
                                    sender_id=client.agent_id,
                                    audience=[],
                                    event_type=EV_CONTEXT_SET,
                                    event_data=_json_safe_dict(updates),
                                ))
                        raise
                    finally:
                        _context_checkpoint.reset(checkpoint_token)
                existing = dict(event_data.get("context_updates") or {})
                existing_set = _authorized_context_updates(
                    existing.get("set") or {},
                    writer_id=CONTEXT_BRIDGE_WRITER,
                    context_authority_policy=context_authority_policy,
                )
                existing_delete = [str(key) for key in existing.get("delete") or []]
                if context_authority_policy is not None:
                    for key in existing_delete:
                        context_authority_policy.require_can_write(
                            key, writer_id=CONTEXT_BRIDGE_WRITER, operation="delete",
                        )
                bridge_updates = (
                    bridge.consume_authorized_context_updates(
                        policy=context_authority_policy, run_identity=run_identity,
                    )
                    if bridge is not None
                    else {"set": {}, "delete": []}
                )
                if tool_outcome is not None:
                    fresh = bridge_updates.get("set") or {}
                    if (
                        fresh.get(tool_outcome.context_key) not in tool_outcome.values
                        or type(fresh.get(tool_outcome.attempts_key)) is not int
                    ):
                        raise ValueError(f"tool_outcome.missing_current_result:{agent_name}")
                derived_updates: Mapping[str, Any] = {}
                if agent_text_context_deriver is not None:
                    text = _packet_body_text(event_data)
                    if text.strip():
                        try:
                            candidate_updates = agent_text_context_deriver(agent_name, text)
                        except Exception as err:  # pragma: no cover
                            logger.debug(
                                "AG2_AGENT_TEXT_CONTEXT_DERIVE_FAILED agent=%s: %s",
                                agent_name,
                                err,
                            )
                            candidate_updates = {}
                        if isinstance(candidate_updates, Mapping):
                            derived_updates = _authorized_context_updates(
                                candidate_updates,
                                writer_id=AGENT_TEXT_WRITER,
                                context_authority_policy=context_authority_policy,
                                elevated_writer_id=SENTINEL_TEXT_TRIGGER_WRITER,
                            )
                if (
                    existing
                    or bridge_updates.get("set")
                    or bridge_updates.get("delete")
                    or derived_updates
                ):
                    merged_set = {
                        **_json_safe_dict(existing_set),
                        **_json_safe_dict(derived_updates),
                        **_json_safe_dict(bridge_updates.get("set") or {}),
                    }
                    merged_delete = [
                        *existing_delete,
                        *list(bridge_updates.get("delete") or []),
                    ]
                    event_data["context_updates"] = {
                        "set": merged_set,
                        "delete": list(dict.fromkeys(str(item) for item in merged_delete)),
                    }
                    out_envelope.event_data = event_data
            return await original_send_envelope(out_envelope)  # type: ignore[no-any-return]

        client.send_envelope = _send_with_context_updates
        correction_agent = (
            getattr(client.agent, "_mozaiks_correction_agent", None) if structured_model is not None else None
        )
        restore_ask = (
            _correct_this_turns_ask(
                client.agent, agent_name=agent_name, structured_model=structured_model,
                correction_agent=correction_agent,
            )
            if correction_agent is not None else None
        )
        try:
            await default_handler(envelope, client)
        finally:
            client.send_envelope = original_send_envelope
            if restore_ask is not None:
                restore_ask()
            if bridge is not None:
                bridge.clear_context_updates()

    async def _handler(envelope: Any) -> None:
        # The bridge and temporary send hook are shared by this client's callbacks.
        async with handler_lock:
            await _handle_envelope(envelope)

    client.on_envelope(_handler)


def _turn_failure_error(failure: Mapping[str, str], agent: str) -> str:
    """A provider refusal is reported in its own words; any other failure names its agent."""
    return failure.get("refusal") or f"AG2 turn failed for {agent}: {failure['error']}"


def _discard_task_outcome(task: asyncio.Task[Any]) -> None:
    """Mark a detached task's outcome as retrieved so it is never reported as lost."""
    if not task.cancelled():
        task.exception()


async def _cancel_and_settle(*tasks: asyncio.Task[Any] | None) -> None:
    """Cancel channel-wait tasks and keep cancelling until each one has ended.

    AG2's ``HumanClient.wait_for_channel_event`` awaits ``asyncio.wait_for``.
    Before Python 3.12, ``asyncio.wait_for`` drops a cancellation that arrives
    in the same event-loop tick as the item it is waiting for (CPython
    gh-86296), and the wait then carries on. A failed agent turn reports the
    failure and posts its envelope to the initiator's inbox in that same tick,
    so awaiting a single cancellation could hang a failed run indefinitely.
    Cancelling again until the task ends settles it; the bound keeps a run from
    ever waiting on a wait that will not stop.

    A task still running when this returns, at the bound or because the caller
    was itself cancelled, is cancelled once more and detached with its outcome
    consumed when it ends. The caller's cancellation always propagates.
    """
    live = [task for task in tasks if task is not None]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CANCEL_SETTLE_SECONDS
    try:
        while True:
            pending = [task for task in live if not task.done()]
            if not pending:
                break
            if loop.time() >= deadline:
                logger.warning(
                    "AG2 channel wait did not stop after cancellation; detaching %d task(s)",
                    len(pending),
                )
                break
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=_CANCEL_SETTLE_INTERVAL_SECONDS)
    finally:
        for task in live:
            if task.done():
                _discard_task_outcome(task)
            else:
                task.cancel()
                task.add_done_callback(_discard_task_outcome)


class _TurnFailureListener:
    """Capture AG2 turn failures so the Mozaiks runner can fail promptly."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._failures: list[dict[str, str]] = []

    async def on_turn_failed(
        self,
        channel_id: str,
        agent_id: str,
        envelope_id: str,
        exc: BaseException,
    ) -> None:
        refusal = refusal_in(exc)
        self._failures.append(
            {
                "channel_id": str(channel_id or ""),
                "agent_id": str(agent_id or ""),
                "envelope_id": str(envelope_id or ""),
                "error": str(exc),
                "refusal": refusal.message if refusal else "",
            }
        )
        self._event.set()

    async def wait_for_failure(self, channel_id: str) -> dict[str, str]:
        channel_key = str(channel_id or "")
        while True:
            for failure in self._failures:
                if failure["channel_id"] == channel_key:
                    return failure
            await self._event.wait()
            self._event.clear()


@dataclass(frozen=True, slots=True)
class _ChannelProgress:
    at: float
    event_type: str
    sender_id: str


class _ChannelProgressListener:
    """Record each channel's latest progress so its deadline measures inactivity.

    The hub reports every posted envelope, including context checkpoints whose
    empty audience never reaches the initiator.
    """

    def __init__(self) -> None:
        self._latest: dict[str, _ChannelProgress] = {}

    async def on_envelope_posted(self, envelope: Any, metadata: Any) -> None:
        event_type = str(getattr(envelope, "event_type", "") or "")
        if event_type in _PROGRESS_EVENT_TYPES:
            self._latest[str(envelope.channel_id)] = _ChannelProgress(
                at=asyncio.get_running_loop().time(),
                event_type=event_type,
                sender_id=str(getattr(envelope, "sender_id", "") or ""),
            )

    def idle_deadline(self, channel_id: str, *, since: float, idle_timeout_seconds: float) -> float:
        latest = self._latest.get(channel_id)
        return max(since, latest.at if latest is not None else since) + idle_timeout_seconds

    def idle_error(
        self,
        channel_id: str,
        *,
        idle_timeout_seconds: float,
        agent_name_by_id: Mapping[str, str],
    ) -> str:
        latest = self._latest.get(channel_id)
        last_progress = (
            "none"
            if latest is None
            else f"{latest.event_type} from {agent_name_by_id.get(latest.sender_id, latest.sender_id)}"
        )
        return (
            f"workflow channel made no progress for {idle_timeout_seconds} seconds "
            f"(last progress: {last_progress})"
        )


def _envelope_to_dict(envelope: Any) -> dict[str, Any]:
    return {
        "envelope_id": str(getattr(envelope, "envelope_id", "") or ""),
        "channel_id": str(getattr(envelope, "channel_id", "") or ""),
        "sender_id": str(getattr(envelope, "sender_id", "") or ""),
        "audience": _json_safe(list(getattr(envelope, "audience", None) or [])),
        "event_type": str(getattr(envelope, "event_type", "") or ""),
        "event_data": _json_safe_dict(getattr(envelope, "event_data", {}) or {}),
        "causation_id": _json_safe(getattr(envelope, "causation_id", None)),
    }


def _validate_wal_structured_outputs(
    *,
    wal: Sequence[Any],
    agent_name_by_id: Mapping[str, str],
    structured_registry: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str | None]:
    # AG2 Network WAL packets expose serialized body data, not the original
    # AgentReply. Without that supported AG2 handle this runner cannot invoke
    # AgentReply.content(retries=...) for schema-correction turns. It therefore
    # performs post-hoc structured-output validation and fails the run closed.
    structured_outputs: list[dict[str, Any]] = []
    if not structured_registry:
        return structured_outputs, None

    for envelope in wal:
        if str(getattr(envelope, "event_type", "") or "") != EV_PACKET:
            continue
        agent_name = agent_name_by_id.get(str(getattr(envelope, "sender_id", "") or ""))
        if not agent_name:
            continue
        event_data = getattr(envelope, "event_data", {}) or {}
        if not isinstance(event_data, Mapping):
            continue
        validation = validate_agent_structured_output(
            agent_name=agent_name,
            reply=event_data.get("body"),
            structured_registry=structured_registry,
        )
        if validation is None:
            continue
        if not validation.validation_passed or validation.structured_data is None:
            return [], (
                f"structured output validation failed for {agent_name}: {validation.error}"
            )
        structured_outputs.append(
            {
                "agent": agent_name,
                "model_name": validation.model_name,
                "structured_data": validation.structured_data,
            }
        )
    return structured_outputs, None


__all__ = [
    "AG2NetworkRunner",
    "AG2NetworkRunnerRequest",
    "AG2NetworkRunnerResult",
    "CHANNEL_TERMINAL_ERROR",
    "TASK_BATCH_RECOVERY_REQUIRED",
    "checkpoint_agent_context",
]
