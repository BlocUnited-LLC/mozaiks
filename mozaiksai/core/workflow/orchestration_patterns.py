# ==============================================================================
# FILE: mozaiksai/core/workflow/orchestration_patterns.py
# DESCRIPTION: Workflow orchestration entry point.
#
# Wires together the AG2 1.0 agent factory, run bootstrap, AG2 Network
# execution, persistence, transport, lifecycle, and observability into a single
# async function that callers use to start or re-enter a workflow run.
#
# Internals are in focused execution sub-modules:
#   execution/stream_bridge.py  — AG2 MemoryStream → UI transport bridge
#   execution/run_bootstrap.py  — run start / event-history bootstrap logic
# ==============================================================================

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Callable, Mapping
from functools import partial
from time import perf_counter
from typing import Any, Literal, cast

from logs.logging_config import get_workflow_logger
from logs.runtime_artifacts import get_agent_outputs_dir
from mozaiksai.core.adapters.ag2_network_runner import (
    CHANNEL_TERMINAL_ERROR,
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    TASK_BATCH_RECOVERY_REQUIRED,
    AdmittedBatchDispatch,
    AG2NetworkRunner,
    AG2NetworkRunnerRequest,
)
from mozaiksai.core.data.persistence.persistence_manager import (
    SERVER_OWNED_SESSION_FIELDS,
    AG2PersistenceManager,
)
from mozaiksai.core.ports.orchestration import RunStatus
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.runtime.persistence.distributed_lock import ChatLeaseLostError
from mozaiksai.core.tokens.guard import TokenUsageDenied
from mozaiksai.core.workflow.execution.network_graph import (
    WorkflowGraphCompileError,
    compile_transition_rules_to_graph,
    resolve_next_agent,
)
from mozaiksai.core.workflow.outputs.runtime_validation import (
    normalize_json_candidate_text,
    structured_model_for_agent,
    validate_agent_structured_output,
)

from .context import DerivedContextManager
from .context.authority import TASK_BATCH_WRITER, require_unchanged_runtime_authority
from .context.frozen import detach
from .execution.run_bootstrap import merge_persisted_extra_context, prepare_network_trigger
from .orchestration_utils import _load_workflow_config

logger = logging.getLogger(__name__)

chat_logger = get_workflow_logger("orchestration")
performance_logger = get_workflow_logger("performance.orchestration")
_conv_logger = logging.getLogger("mozaiks.workflow.agent_messages")

__all__ = [
    "run_workflow_orchestration",
]


# ---------------------------------------------------------------------------
# AG2 Network orchestration helpers
# ---------------------------------------------------------------------------

_SPECIAL_USER_AGENT_NAMES = frozenset({"user"})


def _require_frontend_context_scope(frontend_context: Mapping[str, Any] | None, config: Mapping[str, Any]) -> None:
    """Caller UI projections cannot seed a persisted router-owned snapshot."""
    if not frontend_context:
        return
    definitions = (config.get("context_variables") or {}).get("definitions") or {}
    roots = {
        source["snapshot"].get("context_key")
        for definition in definitions.values() if isinstance(definition, Mapping)
        if isinstance(source := definition.get("source"), Mapping) and isinstance(source.get("snapshot"), Mapping)
    }
    projected = {key if key.startswith("ui_") else f"ui_{key}" for key in frontend_context}
    if roots.intersection(projected):
        raise ValueError("Saved workflow input snapshots cannot be supplied by frontend context")


async def _fetch_chat_session_extra_context(
    persistence_manager: Any,
    *,
    chat_id: str,
    app_id: str,
    workflow_name: str,
    user_id: str,
) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        await persistence_manager.fetch_chat_session_extra_context(
            chat_id=chat_id,
            app_id=app_id,
            workflow_name=workflow_name,
            user_id=user_id,
        ),
    )


async def _persist_context_variables(
    persistence_manager: Any,
    *,
    chat_id: str,
    app_id: str,
    workflow_name: str,
    variables: dict[str, Any],
) -> None:
    await persistence_manager.persist_context_variables(
        chat_id=chat_id,
        app_id=app_id,
        workflow_name=workflow_name,
        variables={key: value for key, value in variables.items() if key not in SERVER_OWNED_SESSION_FIELDS},
    )




def _resolve_executable_initial_agent(
    *,
    initial_agent_name: str,
    configured_initial_agent_name: str,
    agents: dict[str, Any],
    transition_rules: list[dict[str, Any]],
    context_variables: dict[str, Any],
    wf_logger: Any,
    workflow_name_upper: str,
) -> str:
    """Resolve symbolic user re-entry to the next executable workflow agent."""

    normalized_initial = str(initial_agent_name or "").strip()
    if normalized_initial.lower() not in _SPECIAL_USER_AGENT_NAMES:
        return normalized_initial

    agent_id_by_name = {str(name): str(name) for name in agents}
    agent_id_by_name["user"] = "user"
    agent_name_by_id = {agent_id: name for name, agent_id in agent_id_by_name.items()}
    try:
        graph = compile_transition_rules_to_graph(
            transition_rules,
            initial_agent_name="user",
            agent_id_by_name=agent_id_by_name,
        )
        next_agent = resolve_next_agent(
            graph,
            current_agent_name="user",
            context_variables=context_variables,
            agent_name_by_id=agent_name_by_id,
            participant_order=["user", *agents.keys()],
        )
    except WorkflowGraphCompileError as err:
        wf_logger.warning(
            "[%s] USER_REENTRY_RESOLUTION_FAILED configured_initial=%s: %s",
            workflow_name_upper,
            configured_initial_agent_name,
            err,
        )
        return normalized_initial

    if next_agent and next_agent.lower() not in _SPECIAL_USER_AGENT_NAMES and next_agent != "terminate":
        wf_logger.debug(
            "[%s] Resolved user re-entry to executable initial agent %s",
            workflow_name_upper,
            next_agent,
        )
        return next_agent

    wf_logger.warning(
        "[%s] User re-entry did not resolve to an executable agent; next_agent=%s configured_initial=%s",
        workflow_name_upper,
        next_agent,
        configured_initial_agent_name,
    )
    return normalized_initial




def _apply_derived_agent_text_from_runner_result(
    *,
    runner_result: Any,
    derived_context_manager: Any | None,
    context_variables: dict[str, Any],
) -> dict[str, Any]:
    if derived_context_manager is None or not hasattr(derived_context_manager, "apply_agent_text"):
        return {}

    updated: dict[str, Any] = {}
    for envelope in runner_result.wal or []:
        if not isinstance(envelope, dict) or envelope.get("event_type") != "ag2.packet":
            continue
        agent_name = runner_result.agent_name_by_id.get(str(envelope.get("sender_id") or ""))
        if not agent_name:
            continue
        event_data = envelope.get("event_data")
        if not isinstance(event_data, dict):
            continue
        body = event_data.get("body")
        if isinstance(body, (dict, list)):
            text = json.dumps(body, ensure_ascii=False, default=str)
        else:
            text = str(body or "")
        if not text.strip():
            continue
        agent_updates = derived_context_manager.apply_agent_text(str(agent_name), text)
        if isinstance(agent_updates, dict) and agent_updates:
            updated.update(agent_updates)

    if updated:
        context_variables.update(updated)
    return updated


def _last_agent_name_from_runner_result(runner_result: Any) -> str | None:
    for envelope in reversed(runner_result.wal or []):
        if not isinstance(envelope, dict) or envelope.get("event_type") != "ag2.packet":
            continue
        sender_id = str(envelope.get("sender_id") or "")
        agent_name = runner_result.agent_name_by_id.get(sender_id)
        if agent_name:
            return str(agent_name)
    return None


def _structured_agent_json_visibility_reason(
    *,
    agent_name: str,
    content: str,
    structured_registry: dict[str, Any] | None,
) -> str | None:
    if not structured_registry:
        return None

    if structured_model_for_agent(structured_registry, agent_name) is None:
        return None

    candidate = normalize_json_candidate_text(str(content or ""))
    if not candidate or candidate[0] not in "{[":
        return None
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return "malformed_structured_output"
    if isinstance(parsed, (dict, list)):
        return "structured_output_artifact"
    return None


def _agent_text_visibility_reason(
    *,
    agent_name: str,
    content: str,
    derived_context_manager: Any | None,
    structured_registry: dict[str, Any] | None,
) -> str | None:
    if derived_context_manager is not None and hasattr(derived_context_manager, "is_agent_text_ui_hidden"):
        try:
            if derived_context_manager.is_agent_text_ui_hidden(agent_name, content):
                return "ui_hidden_agent_text"
        except Exception:
            pass
    return _structured_agent_json_visibility_reason(
        agent_name=agent_name,
        content=content,
        structured_registry=structured_registry,
    )


_SENSITIVE_CONTEXT_KEY_PARTS = (
    "authorization",
    "cookie",
    "credential",
    "key",
    "password",
    "secret",
    "token",
)

_HANDOFF_CONTEXT_LOG_KEYS = (
    "app_type",
    "app_name",
    "github_repo",
    "brownfield_build_path",
    "workflow_sequence",
    "build_mode",
    "revision_scope",
    "current_app_context_version_id",
    "app_intelligence_ready",
    "app_intelligence_status",
)


def _safe_context_keys(context_variables: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for key in sorted(str(raw_key) for raw_key in context_variables):
        lowered = key.lower()
        if any(part in lowered for part in _SENSITIVE_CONTEXT_KEY_PARTS):
            continue
        keys.append(key)
    return keys


def _safe_handoff_context_preview(
    context_variables: dict[str, Any],
    extra_context: dict[str, Any],
) -> dict[str, Any]:
    preview: dict[str, Any] = {}
    for key in _HANDOFF_CONTEXT_LOG_KEYS:
        if key not in context_variables:
            continue
        value = context_variables.get(key)
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, str):
            preview[key] = value[:160]
        elif isinstance(value, (bool, int, float)):
            preview[key] = value
        elif isinstance(value, dict):
            preview[key] = f"dict:{len(value)}"
        elif isinstance(value, list):
            preview[key] = f"list:{len(value)}"
        else:
            preview[key] = type(value).__name__

    trigger_meta = extra_context.get("trigger_meta") if isinstance(extra_context, dict) else None
    if isinstance(trigger_meta, dict):
        for source_key, preview_key in (
            ("trigger_source", "trigger_source"),
            ("transition_id", "transition_id"),
            ("option_id", "transition_option"),
            ("journey_id", "journey_id"),
            ("resolved_workflow_id", "resolved_workflow"),
        ):
            value = trigger_meta.get(source_key)
            if isinstance(value, str) and value.strip():
                preview[preview_key] = value.strip()[:160]

    return preview


def _structured_output_validation_failed(runner_result: Any) -> bool:
    return (
        getattr(runner_result, "status", None) is RunStatus.FAILED
        and "structured output validation failed" in str(getattr(runner_result, "error", "") or "")
    )


async def _dispatch_agent_packet_output(
    *,
    agent_name: str,
    packet: Any,
    workflow_name: str,
    chat_id: str,
    app_id: str,
    user_id: str | None,
    context_bridge: Any,
    structured_registry: dict[str, Any],
    auto_tool_agents: set[str],
    wf_logger: Any,
) -> None:
    """Validate and dispatch this turn's output before AG2 folds its packet."""
    from .outputs.runtime_events import emit_validated_agent_output

    model_cls = structured_model_for_agent(structured_registry, agent_name)
    if model_cls is None:
        return
    causation_id = str(getattr(packet, "causation_id", "") or "")
    channel_id = str(getattr(packet, "channel_id", "") or "")
    if not causation_id or not channel_id:
        raise ValueError("structured_output_missing_packet_identity")
    payload = (getattr(packet, "event_data", {}) or {}).get("body")
    snapshot = context_bridge.snapshot() if context_bridge is not None else {}
    accepted = await emit_validated_agent_output(
        current_agent_name=agent_name,
        last_reply=payload,
        workflow_name=workflow_name,
        chat_id=chat_id,
        app_id=app_id,
        user_id=user_id,
        turn_sequence=0,
        turn_idempotency_key=f"{chat_id}:{channel_id}:{agent_name}:{causation_id}",
        context_vars_dict=snapshot,
        context_bridge=context_bridge,
        structured_registry={agent_name: model_cls},
        auto_tool_agents=auto_tool_agents,
        wf_logger=wf_logger,
    )
    if accepted is None:
        raise ValueError(f"structured output validation failed for {agent_name}: invalid packet output")


def _visual_agent_message(
    workflow_name: str,
    agent_name: str,
    body: Any,
    structured_registry: dict[str, Any] | None,
) -> str | None:
    """Expose only the declared reply of this packet. Auto tools own their own presentation."""
    from .workflow_manager import workflow_manager

    model = structured_model_for_agent(structured_registry, agent_name)
    if "agent_message" not in getattr(model, "model_fields", {}):
        return None
    if agent_name not in workflow_manager.get_visual_agents(workflow_name):
        return None
    if agent_name in workflow_manager.get_auto_tool_agents(workflow_name):
        return None
    result = validate_agent_structured_output(
        agent_name=agent_name, reply=body, structured_registry={agent_name: model}
    )
    if not result or not result.validation_passed or not result.structured_data:
        return None
    message = result.structured_data.get("agent_message")
    if not isinstance(message, str) or not message.strip():
        return None
    if AG2PersistenceManager._is_ui_hidden_run_message(message, {"source": "ag2_network_wal"}):
        return None
    return message.strip()


async def _project_ag2_wal_to_mozaiks_transport(
    *,
    runner_result: Any,
    transport: Any,
    persistence_manager: AG2PersistenceManager,
    chat_id: str,
    app_id: str,
    agent_name_by_id: dict[str, str],
    initial_sequence: int,
    derived_context_manager: Any | None = None,
    structured_registry: dict[str, Any] | None = None,
) -> int:
    """Project AG2 round-end packets into Mozaiks chat events and run storage."""

    sequence = initial_sequence
    runner_workflow_name = str(getattr(runner_result, "workflow_name", "") or "workflow")
    for envelope in runner_result.wal:
        if not isinstance(envelope, dict) or envelope.get("event_type") != "ag2.packet":
            continue
        agent_name = agent_name_by_id.get(str(envelope.get("sender_id") or ""))
        if not agent_name:
            continue
        event_data = envelope.get("event_data")
        if not isinstance(event_data, dict):
            continue
        body = event_data.get("body")
        if isinstance(body, (dict, list)):
            content = json.dumps(body, ensure_ascii=False, default=str)
        else:
            content = str(body or "").strip()
        if not content:
            continue

        metadata: dict[str, Any] = {"source": "ag2_network_wal", "channel_id": runner_result.channel_id}
        envelope_id = envelope.get("envelope_id")
        packet_key = f"wal:{runner_result.channel_id}:{envelope_id}" if envelope_id else None
        hidden_reason = _agent_text_visibility_reason(
            agent_name=agent_name,
            content=content,
            derived_context_manager=derived_context_manager,
            structured_registry=structured_registry,
        )
        if hidden_reason:
            _conv_logger.info(
                "[%s] AGENT_REPLY_HIDDEN agent=%s reason=%s chars=%s",
                runner_workflow_name,
                agent_name,
                hidden_reason,
                len(content),
                extra={
                    "agent_transcript_scope": "summary",
                    "workflow_name": runner_workflow_name,
                    "chat_id": chat_id,
                    "app_id": app_id,
                    "agent_name": agent_name,
                },
            )
            await persistence_manager.append_run_assistant_message(
                chat_id=chat_id,
                app_id=app_id,
                content=content,
                agent_name=agent_name,
                metadata={
                    **metadata,
                    "ui_visibility": "hidden",
                    "trace_reason": hidden_reason,
                },
                idempotency_key=f"{packet_key}:trace" if packet_key else None,
            )
            if hidden_reason != "structured_output_artifact":
                continue
            message = _visual_agent_message(runner_workflow_name, agent_name, body, structured_registry)
            if not message or _agent_text_visibility_reason(
                agent_name=agent_name,
                content=message,
                derived_context_manager=derived_context_manager,
                structured_registry=None,
            ):
                continue
            content = message
            metadata["presentation_only"] = True

        # A cold resume may include the entire channel. Persist before delivery
        # so an already projected packet is available through history exactly once.
        inserted = await persistence_manager.append_run_assistant_message(
            chat_id=chat_id,
            app_id=app_id,
            content=content,
            agent_name=agent_name,
            metadata=metadata,
            idempotency_key=f"{packet_key}:text" if packet_key else None,
        )
        if inserted is False:
            continue
        _conv_logger.info(
            "[%s] AGENT_REPLY_VISIBLE agent=%s chars=%s",
            runner_workflow_name,
            agent_name,
            len(content),
            extra={
                "agent_transcript_scope": "summary",
                "workflow_name": runner_workflow_name,
                "chat_id": chat_id,
                "app_id": app_id,
                "agent_name": agent_name,
            },
        )
        await transport.send_event_to_ui(
            {
                "kind": "chat.text",
                "agent": agent_name,
                "role": "assistant",
                "content": content,
                "sequence": sequence,
                "source": "ag2_network_wal",
            },
            chat_id,
        )
        sequence += 1
    return sequence




async def _run_ag2_network_phase(
    *,
    workflow_name: str,
    chat_id: str,
    app_id: str,
    agents: dict[str, Any],
    transition_rules: list[dict[str, Any]],
    initial_agent_name: str,
    initial_message: str,
    context_variables: dict[str, Any],
    structured_registry: dict[str, Any],
    max_turns: int,
    agent_text_context_deriver: Callable[[str, str], dict[str, Any]] | None = None,
    knowledge_store: Any = None,
    context_authority_policy: Any = None,
    resume_existing_only: bool = False,
    rebind_model: bool = False,
    resume_context_updates: Mapping[str, Any] | None = None,
    persisted_replay_context: Mapping[str, Any] | None = None,
    agent_output_handler: Callable | None = None,
    admitted_batch: AdmittedBatchDispatch | None = None,
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
    failure_message_key: str | None = None,
) -> Any:
    return await AG2NetworkRunner().run(
        AG2NetworkRunnerRequest(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=app_id,
            agents=agents,
            transition_rules=transition_rules,
            initial_agent_name=initial_agent_name,
            initial_message=None if resume_existing_only else initial_message,
            context_variables=context_variables,
            structured_registry=structured_registry,
            max_turns=max_turns,
            agent_text_context_deriver=agent_text_context_deriver,
            agent_output_handler=agent_output_handler,
            admitted_batch=admitted_batch,
            idle_timeout_seconds=idle_timeout_seconds,
            knowledge_store=knowledge_store,
            context_authority_policy=context_authority_policy,
            resume_existing_only=resume_existing_only,
            rebind_model=rebind_model,
            resume_context_updates=dict(resume_context_updates or {}),
            persisted_replay_context=dict(persisted_replay_context or {}),
            failure_message_key=failure_message_key,
        )
    )


def _run_failure_text(runner_result: Any) -> str | None:
    """What a failed run tells its user: the workflow's own explanation, else the diagnostic.

    A channel that had already closed reports the reason AG2 closed it, not the
    marker for the refused call.
    """
    failure_message = getattr(runner_result, "failure_message", None)
    if failure_message:
        return str(failure_message)
    error = getattr(runner_result, "error", None)
    if error == CHANNEL_TERMINAL_ERROR:
        error = getattr(runner_result, "close_reason", None) or error
    return str(error) if error else None


def _run_complete_event(
    *,
    workflow_name: str,
    chat_id: str,
    runner_result: Any,
    pause_agent: str | None,
) -> dict[str, Any]:
    """One ``chat.run_complete`` payload for an AG2 runner outcome.

    Initial runs and live continuations both announce through this, so a
    failed run always carries the same fields: ``error`` for the user and the
    AG2 ``close_reason`` that ended the channel, when one did.
    """
    run_failed = runner_result.status is RunStatus.FAILED
    awaiting_user_input = runner_result.status is RunStatus.PAUSED
    run_completed = runner_result.status is RunStatus.COMPLETED
    error = _run_failure_text(runner_result)
    close_reason = runner_result.close_reason if run_failed else None
    return {
        "kind": "run_complete",
        "workflow": workflow_name,
        "chat_id": chat_id,
        "run_completed": bool(run_completed and not run_failed),
        "awaiting_user_input": awaiting_user_input,
        "status": (
            "failed" if run_failed
            else "paused" if awaiting_user_input
            else "completed" if run_completed
            else "in_progress"
        ),
        "reason": "failed" if run_failed else ("awaiting_user_input" if awaiting_user_input else "finished"),
        **({"agent": pause_agent} if pause_agent else {}),
        **({"error": error} if error else {}),
        **({"close_reason": close_reason} if close_reason else {}),
    }


def _assemble_result_payload(
    *,
    workflow_name: str,
    chat_id: str,
    app_id: str,
    user_id: str | None,
    workflow_complete: bool,
    awaiting_user_input: bool,
    run_failed: bool,
    run_error: Any,
    workflow_status_value: int | Literal["paused"],
    agents_created: int,
    agent_turns: int,
    ag2_channel_id: Any,
    ag2_close_reason: Any,
    structured_outputs: Any,
) -> dict[str, Any]:
    """Final orchestration result contract handed back to callers (Studio, CLI).

    ``agents_created`` and ``agent_turns`` are the evidence a caller needs to
    distinguish a real generation from a silent no-op where the graph loaded
    but no agent ever produced a reply (issue #379).
    """
    return {
        "workflow_name": workflow_name,
        "chat_id": chat_id,
        "app_id": app_id,
        "user_id": user_id,
        "messages": None,
        "max_turns_reached": ag2_close_reason == "max_turns",
        "response": None,
        "run_completed": workflow_complete,
        "awaiting_user_input": awaiting_user_input,
        "run_status": "failed" if run_failed else workflow_status_value,
        "failed": run_failed,
        "error": run_error,
        "agents_created": agents_created,
        "agent_turns": agent_turns,
        "ag2_channel_id": ag2_channel_id,
        "ag2_close_reason": ag2_close_reason,
        "structured_outputs": structured_outputs,
    }


def _unregister_derived_context_manager(transport: Any, chat_id: str) -> None:
    try:
        if hasattr(transport, "unregister_derived_context_manager"):
            transport.unregister_derived_context_manager(chat_id)
    except Exception as exc:
        logger.debug("DERIVED_CONTEXT_MANAGER_CLEANUP_FAILED chat=%s: %s", chat_id, exc)


# ---------------------------------------------------------------------------
# Main orchestration entry point
# ---------------------------------------------------------------------------

async def run_workflow_orchestration(
    workflow_name: str,
    app_id: str,
    chat_id: str,
    user_id: str | None = None,
    initial_message: str | None = None,
    initial_agent_name_override: str | None = None,
    agents_factory: Callable | None = None,
    context_factory: Callable | None = None,
    knowledge_store: Any = None,
    resume_existing_only: bool = False,
    rebind_model: bool = False,
    **kwargs: Any,
) -> dict[str, Any] | None:
    start_time = perf_counter()
    workflow_name_upper = workflow_name.upper()
    agents: dict[str, Any] = {}
    stream_state: dict[str, Any] = {}
    result_payload: dict[str, Any] | None = None
    workflow_status_value = 0

    wf_logger = get_workflow_logger(workflow_name, chat_id=chat_id, app_id=app_id)
    wf_lifecycle_logger = get_workflow_logger(workflow_name, chat_id=chat_id)
    logger.info("[ORCHESTRATION] Starting %s workflow", workflow_name)

    persistence_manager = AG2PersistenceManager()
    # Refusing re-entry is not another failed execution or lifecycle trigger.
    preference = await persistence_manager.assert_chat_resumable(chat_id, app_id)
    workflow_model = preference.selected if preference else None

    from mozaiksai.core.transport.simple_transport import SimpleTransport

    transport = await SimpleTransport.get_instance()
    if not transport:
        raise RuntimeError(f"SimpleTransport not available for {workflow_name}")

    lifecycle_manager = None

    try:
        # 1) Load configuration
        cfg = _load_workflow_config(workflow_name)
        config = cfg["config"]
        max_turns = cfg["max_turns"]
        workflow_startup_mode = cfg["workflow_startup_mode"]
        configured_initial_agent_name: str = cfg["initial_agent_name"]
        initial_agent_name: str = configured_initial_agent_name
        transition_rules: list[dict[str, Any]] = (
            (config.get("transition_graph") or {}).get("transition_rules") or []
        )

        if initial_agent_name_override:
            initial_agent_name = str(initial_agent_name_override)

        wf_logger.debug(
            "[%s] CONFIG: mode=%s pattern=beta initial_agent=%s",
            workflow_name_upper, workflow_startup_mode, initial_agent_name,
        )

        # 2) Prepare the new trigger; AG2 Hub hydration owns Network history.
        network_trigger = await prepare_network_trigger(
            persistence_manager=persistence_manager,
            config=config,
            chat_id=chat_id,
            app_id=app_id,
            workflow_name=workflow_name,
            user_id=user_id,
            initial_message=initial_message,
            wf_logger=wf_logger,
            resume_existing_only=resume_existing_only,
        )
        # 3) Cache seed
        try:
            cache_seed = await persistence_manager.get_or_assign_cache_seed(chat_id, app_id)
        except Exception:
            cache_seed = None

        # 4) Structured outputs and task batch contract check
        structured_registry: dict[str, Any] = {}
        try:
            from .outputs.structured import load_workflow_structured_outputs as _preload_so

            _, structured_registry = _preload_so(workflow_name)
        except Exception as so_err:
            wf_logger.warning("[%s] Structured outputs preload failed: %s", workflow_name_upper, so_err)

        try:
            from .task_batches import load_task_batches_config

            task_batches_config = load_task_batches_config(workflow_name)
        except Exception as tb_err:
            task_batches_config = None
            wf_logger.warning("[%s] task_batches.yaml preload failed: %s", workflow_name_upper, tb_err)

        chat_logger.info(
            "[%s] WORKFLOW_STARTED chat_id=%s mode=%s",
            workflow_name_upper, chat_id, workflow_startup_mode,
        )

        # 5) Build context
        context_start = perf_counter()
        frontend_context: dict[str, Any] | None = None
        try:
            if transport and hasattr(transport, "connections") and chat_id in transport.connections:
                frontend_context = transport.connections[chat_id].get("frontend_context")
        except Exception as _fe_err:
            wf_logger.debug("[%s] frontend_context lookup failed: %s", workflow_name_upper, _fe_err)

        context: Any = None
        persisted_extra_ctx = await _fetch_chat_session_extra_context(
            persistence_manager,
            chat_id=chat_id,
            app_id=app_id,
            workflow_name=workflow_name,
            user_id=user_id or "anonymous",
        )
        server_fields = {
            key: value for key, value in persisted_extra_ctx.items()
            if key in SERVER_OWNED_SESSION_FIELDS
        }
        await get_platform_hooks().call_chat_session_fields(
            app_id=app_id,
            user_id=user_id or "anonymous",
            workflow_name=workflow_name,
            chat_id=chat_id,
            phase="resume",
            session_fields=server_fields,
        )
        runtime_context = {
            **server_fields,
            "app_id": app_id,
            "chat_id": chat_id,
            "user_id": user_id or "anonymous",
            "workflow_name": workflow_name,
        }
        if context_factory:
            result_ctx = context_factory()
            if inspect.isawaitable(result_ctx):
                context = await result_ctx
            else:
                context = result_ctx
        else:
            from .context.variables import _load_context_async
            context = await _load_context_async(
                workflow_name, app_id, runtime_context=runtime_context, persisted_context=persisted_extra_ctx,
            )

        _require_frontend_context_scope(frontend_context, config)
        if frontend_context and context is not None:
            for key, value in frontend_context.items():
                prefixed = f"ui_{key}" if not key.startswith("ui_") else key
                try:
                    if hasattr(context, "set"):
                        context.set(prefixed, value)
                    elif hasattr(context, "__setitem__"):
                        context[prefixed] = value
                except Exception as _ctx_err:
                    wf_logger.debug("[%s] frontend_context inject failed key=%s: %s", workflow_name_upper, prefixed, _ctx_err)

        if context is not None:
            merge_persisted_extra_context(
                context,
                {key: value for key, value in persisted_extra_ctx.items() if key not in SERVER_OWNED_SESSION_FIELDS},
            )

        context_time = (perf_counter() - context_start) * 1000
        performance_logger.info("context_load_duration_ms", extra={
            "metric_name": "context_load_duration_ms", "value": float(context_time),
            "unit": "ms", "workflow_name": workflow_name, "app_id": app_id,
        })

        # Flatten context to a plain dict for beta Agent
        if context is None:
            ctx_dict: dict[str, Any] = {}
        elif hasattr(context, "to_dict"):
            ctx_dict = context.to_dict()
        elif hasattr(context, "snapshot") and callable(getattr(context, "snapshot", None)):
            ctx_dict = context.snapshot()
        elif isinstance(context, dict):
            ctx_dict = context
        else:
            ctx_dict = {}

        ctx_dict.update({
            "workflow_name": workflow_name,
            "app_id": app_id,
            "chat_id": chat_id,
            "user_id": user_id or "anonymous",
        })
        if context is not None:
            for key in ("workflow_name", "app_id", "chat_id", "user_id"):
                if key not in ctx_dict:
                    continue
                try:
                    if hasattr(context, "set"):
                        context.set(key, ctx_dict[key])
                    elif hasattr(context, "__setitem__"):
                        context[key] = ctx_dict[key]
                except Exception as _ctx_exc:
                    wf_logger.debug("[%s] CONTEXT_SEED_FAILED key=%s: %s", workflow_name_upper, key, _ctx_exc)

        if persisted_extra_ctx:
            wf_logger.info(
                "[%s] SESSION_CONTEXT_MERGED extra_keys=%s handoff=%s",
                workflow_name_upper,
                _safe_context_keys(persisted_extra_ctx),
                _safe_handoff_context_preview(ctx_dict, persisted_extra_ctx),
            )

        # 6) Preload deterministic context before agent prompts are composed.
        pre_lifecycle_context = detach(ctx_dict)
        try:
            from mozaiksai.core.workflow.execution.lifecycle import get_lifecycle_manager

            lifecycle_manager = get_lifecycle_manager(workflow_name)
            if not (resume_existing_only and rebind_model):
                wf_logger.info("[%s] PRE_AGENT_LIFECYCLE_START", workflow_name_upper)
                await lifecycle_manager.trigger_before_chat(context_variables=context)
                wf_logger.info("[%s] PRE_AGENT_LIFECYCLE_DONE", workflow_name_upper)
        except Exception as lifecycle_error:
            wf_logger.warning(
                "[%s] PRE_AGENT_LIFECYCLE_FAILED: %s",
                workflow_name_upper,
                lifecycle_error,
            )

        # Lifecycle tools mutate the context container in place. Refresh the
        # bridge source before agent prompts and AG2 channel state are created.
        if context is not None:
            if hasattr(context, "to_dict"):
                ctx_dict = context.to_dict()
            elif hasattr(context, "snapshot") and callable(getattr(context, "snapshot", None)):
                ctx_dict = context.snapshot()
            elif isinstance(context, dict):
                ctx_dict = dict(context)

        # Hooks can catch their own errors; validate the resulting snapshot
        # outside the best-effort hook block before agent creation and AG2 dispatch.
        require_unchanged_runtime_authority(
            pre_lifecycle_context,
            ctx_dict,
            policy=getattr(context, "_mozaiks_context_authority_policy", None),
        )
        # A Factory entry outcome decides from code whether the graph runs at all,
        # before any agent, model config or AG2 channel exists. Resumes never re-run it.
        if config.get("entry_outcome") and not resume_existing_only:
            from .execution.entry_outcome import finish_with_entry_outcome

            entry_result = await finish_with_entry_outcome(
                workflow_name=workflow_name, app_id=app_id, chat_id=chat_id, user_id=user_id,
                spec=config["entry_outcome"], context_variables=ctx_dict,
                policy=getattr(context, "_mozaiks_context_authority_policy", None),
                persistence_manager=persistence_manager, transport=transport, started_at=start_time,
            )
            if entry_result is not None:
                workflow_status_value = 1
                return entry_result
        from .task_batches import take_task_batch_start

        admitted_start = None if resume_existing_only else take_task_batch_start(
            context, workflow_name=workflow_name, required=persisted_extra_ctx.get("retry_plan_source") is not None,
        )

        _conv_logger.info(
            "[%s] PRE_AGENT_CONTEXT_READY keys=%s key_count=%s",
            workflow_name,
            _safe_context_keys(ctx_dict),
            len(_safe_context_keys(ctx_dict)),
            extra={
                "agent_transcript_scope": "summary",
                "workflow_name": workflow_name,
                "chat_id": chat_id,
                "app_id": app_id,
            },
        )

        if workflow_name == "ExistingAppDiscovery":
            repo_summary = ctx_dict.get("repo_summary")
            app_intelligence_catalog = ctx_dict.get("app_intelligence_catalog")
            wf_logger.info(
                "[EXISTING_APP_DISCOVERY_PRELOAD] preload_status=%s intake_ready=%s "
                "app_intelligence_status=%s app_intelligence_ready=%s app_intelligence_present=%s "
                "repo_metadata_present=%s summary_present=%s unresolved_count=%s",
                ctx_dict.get("preload_status"),
                bool(ctx_dict.get("preloaded_context_ready")),
                ctx_dict.get("app_intelligence_status"),
                bool(ctx_dict.get("app_intelligence_ready")),
                bool(isinstance(app_intelligence_catalog, dict) and app_intelligence_catalog.get("present")),
                bool(isinstance(repo_summary, dict) and repo_summary.get("success")),
                bool(ctx_dict.get("preload_summary")),
                len(ctx_dict.get("unresolved_questions") or []),
            )

        # 7) Create agents after deterministic preloads have populated context.
        if agents_factory is None:
            from .agents import create_agents

            agents_factory = partial(create_agents, workflow_model=workflow_model) if workflow_model else create_agents
        agents = await agents_factory(workflow_name, context, cache_seed)

        agents = agents or {}
        if not agents:
            raise RuntimeError(f"No agents defined for workflow '{workflow_name}'")

        # Get context_bridge from any local agent (they all share the same bridge)
        context_bridge = None
        for ag in agents.values():
            cb = getattr(ag, "_mozaiks_context_bridge", None)
            if cb is not None:
                context_bridge = cb
                bridge_state = context_bridge.snapshot() if hasattr(context_bridge, "snapshot") else {}
                if bridge_state != ctx_dict:
                    for key, value in ctx_dict.items():
                        if bridge_state.get(key) == value:
                            continue
                        try:
                            context_bridge.set(key, value)
                        except Exception as sync_err:
                            wf_logger.debug(
                                "[%s] CONTEXT_BRIDGE_SYNC_SKIPPED key=%s: %s",
                                workflow_name_upper,
                                key,
                                sync_err,
                            )
                    bridge_state = context_bridge.snapshot() if hasattr(context_bridge, "snapshot") else bridge_state
                ctx_dict = bridge_state
                break

        if context_bridge is None:
            from .agents.factory import ContextVariablesBridge
            context_bridge = ContextVariablesBridge(
                ctx_dict,
                authority_policy=getattr(context, "_mozaiks_context_authority_policy", None),
            )

        context_authority_policy = getattr(context_bridge, "_mozaiks_context_authority_policy", None) or getattr(
            context,
            "_mozaiks_context_authority_policy",
            None,
        )

        initial_agent_name = _resolve_executable_initial_agent(
            initial_agent_name=initial_agent_name,
            configured_initial_agent_name=configured_initial_agent_name,
            agents=agents,
            transition_rules=transition_rules,
            context_variables=ctx_dict,
            wf_logger=wf_logger,
            workflow_name_upper=workflow_name_upper,
        )

        try:
            if not rebind_model and transport and hasattr(transport, "connections") and chat_id in transport.connections:
                transport.connections[chat_id]["agents"] = agents
                transport.connections[chat_id]["context"] = ctx_dict
        except Exception as _conn_err:
            wf_logger.debug("[%s] Failed to store agents/context in connection registry: %s", workflow_name_upper, _conn_err)

        # 7) Derived context manager
        derived_context_manager: Any | None = None
        try:
            derived_context_manager = DerivedContextManager(workflow_name, agents, context)  # type: ignore[misc]
            if derived_context_manager.has_trigger_bindings():
                derived_context_manager.seed_defaults()

                def _derived_listener(payload: dict[str, Any]) -> None:
                    try:
                        var_name = payload.get("variable")
                        value = payload.get("value")
                        if var_name and transport:
                            def _derived_emit_done(task: asyncio.Task[Any]) -> None:
                                if task.cancelled():
                                    return
                                exc = task.exception()
                                if exc is not None:
                                    wf_logger.debug(
                                        "[%s] DERIVED_CONTEXT_UI_EMIT_FAILED var=%s: %s",
                                        workflow_name_upper,
                                        var_name,
                                        exc,
                                    )

                            _ui_task = asyncio.create_task(transport.send_event_to_ui({
                                "kind": "context_update",
                                "variable": var_name,
                                "value": value,
                            }, chat_id))
                            _ui_task.add_done_callback(_derived_emit_done)
                    except Exception as _dl_err:
                        wf_logger.debug("[%s] Derived context listener error var=%s: %s", workflow_name_upper, payload.get("variable"), _dl_err)

                derived_context_manager.add_listener(_derived_listener)
            else:
                derived_context_manager = None
        except Exception as dcm_err:
            wf_logger.debug("[%s] DerivedContextManager setup failed: %s", workflow_name_upper, dcm_err)
            derived_context_manager = None

        if not rebind_model and derived_context_manager and transport and hasattr(transport, "register_derived_context_manager"):
            try:
                transport.register_derived_context_manager(chat_id, derived_context_manager)
            except Exception as _dcm_reg_err:
                wf_logger.debug("[%s] Failed to register derived context manager: %s", workflow_name_upper, _dcm_reg_err)

        try:
            from .agents.transition_graph import wire_transition_graph_with_debugging
            wire_transition_graph_with_debugging(workflow_name, agents)
        except Exception as hw_err:
            wf_logger.debug("[%s] Transition graph validation failed: %s", workflow_name_upper, hw_err)

        wf_lifecycle_logger.info(
            "[%s] Starting beta agent orchestration",
            workflow_name_upper,
            agent_count=len(agents),
            max_turns=max_turns,
        )

        from .workflow_manager import workflow_manager

        auto_tool_agents = workflow_manager.get_auto_tool_agents(workflow_name)
        # UI tools wait for a person, so those channels have no idle deadline.
        idle_timeout_seconds = (
            float("inf")
            if any(tool.get("tool_type") == "UI_Tool" for tool in config.get("tools", []))
            else DEFAULT_IDLE_TIMEOUT_SECONDS
        )

        async def _run_agent_batches(agent_name: str, channel_id: str, body: Any, *, admitted: bool = False) -> None:
            matching_batches = [
                batch for batch in task_batches_config.batches
                if batch.trigger_agent == agent_name
                or (batch.recovery and batch.recovery.trigger_agent == agent_name)
            ] if task_batches_config is not None else []
            if not matching_batches:
                if admitted:
                    raise ValueError("admitted batch trigger is missing")
                return

            from .agents.factory import _workflow_tool_invocation
            from .task_batches import execute_task_batches_for_trigger

            def _batch_written_keys(batch: Any) -> tuple[str, ...]:
                return (batch.result.context_key, batch.result.status_key) + (
                    (batch.recovery.outcome_key, batch.recovery.status_key) if batch.recovery else ()
                )

            async def _checkpoint_batch(updates: dict[str, Any]) -> None:
                from mozaiksai.core.adapters.ag2_network_runner import checkpoint_agent_context

                allowed = {key for batch in matching_batches for key in _batch_written_keys(batch)}
                if set(updates) - allowed:
                    raise ValueError("task batch checkpoint contains undeclared result keys")
                with _workflow_tool_invocation(context_bridge, writer_id=TASK_BATCH_WRITER):
                    for key, value in updates.items():
                        context_bridge.set(key, value)
                await checkpoint_agent_context()

            batch_context = context_bridge.snapshot()
            if admitted:
                from .task_batches import resolve_path_value, task_evidence_digest

                source = persisted_extra_ctx["retry_plan_source"]
                primary = matching_batches[0]
                rows = resolve_path_value(batch_context, primary.source.path)
                if (
                    len(matching_batches) != 1 or primary.trigger_agent != agent_name
                    or primary.source.kind != "context_variable"
                    or not isinstance(rows, list) or not rows
                    or not isinstance(source, Mapping) or task_evidence_digest(rows) != source.get("dispatch_sha256")
                    or admitted_start is None or primary.recovery is None
                    or admitted_start.plan_context_key not in primary.recovery.input_keys
                    or not isinstance(plan := batch_context.get(admitted_start.plan_context_key), Mapping)
                    or task_evidence_digest(plan) != source.get("plan_sha256")
                ):
                    raise ValueError("admitted batch requires the exact verified plan and dispatch rows on the AG2 channel")
            try:
                await execute_task_batches_for_trigger(
                    workflow_name=workflow_name,
                    trigger_agent=agent_name,
                    batches_config=task_batches_config,
                    agents=agents,
                    context_variables=batch_context,
                    structured_output=body if isinstance(body, dict) else None,
                    chat_id=chat_id,
                    app_id=app_id,
                    user_id=user_id,
                    transport=transport,
                    wf_logger=wf_logger,
                    fresh_agents_per_task=True,
                    agents_factory=agents_factory,
                    context_authority_policy=context_authority_policy,
                    checkpoint=_checkpoint_batch,
                    parent_channel_id=channel_id,
                )
            finally:
                # Only the declared batch results may enter the parent workflow.
                with _workflow_tool_invocation(context_bridge, writer_id=TASK_BATCH_WRITER):
                    for batch in matching_batches:
                        for key in _batch_written_keys(batch):
                            if key in batch_context:
                                context_bridge.set(key, batch_context[key])

        async def _before_agent_packet(agent_name: str, packet: Any) -> None:
            await _dispatch_agent_packet_output(
                agent_name=agent_name,
                packet=packet,
                workflow_name=workflow_name,
                chat_id=chat_id,
                app_id=app_id,
                user_id=user_id,
                context_bridge=context_bridge,
                structured_registry=structured_registry,
                auto_tool_agents=auto_tool_agents,
                wf_logger=wf_logger,
            )
            body = (getattr(packet, "event_data", {}) or {}).get("body")
            if isinstance(body, str):
                try:
                    body = json.loads(normalize_json_candidate_text(body))
                except json.JSONDecodeError:
                    body = None
            await _run_agent_batches(agent_name, str(getattr(packet, "channel_id", "") or ""), body)

        # AG2 owns the declared graph, including user pauses and later batch triggers.
        agent_text_context_deriver = (
            getattr(derived_context_manager, "preview_agent_text_updates", None)
            if derived_context_manager is not None else None
        )
        if not callable(agent_text_context_deriver):
            agent_text_context_deriver = None
        runner_result = await _run_ag2_network_phase(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=app_id,
            agents=agents,
            transition_rules=transition_rules,
            initial_agent_name=initial_agent_name,
            initial_message=network_trigger,
            context_variables=ctx_dict,
            agent_output_handler=_before_agent_packet,
            admitted_batch=AdmittedBatchDispatch(
                admitted_start.trigger_agent, partial(_run_agent_batches, admitted_start.trigger_agent, body=None, admitted=True),
            ) if admitted_start is not None else None,
            idle_timeout_seconds=idle_timeout_seconds,
            structured_registry=structured_registry,
            max_turns=max_turns,
            agent_text_context_deriver=agent_text_context_deriver,
            knowledge_store=knowledge_store,
            context_authority_policy=context_authority_policy,
            resume_existing_only=resume_existing_only,
            rebind_model=rebind_model,
            persisted_replay_context=(
                {key: value for key, value in persisted_extra_ctx.items() if key not in SERVER_OWNED_SESSION_FIELDS}
                if resume_existing_only and not rebind_model else None
            ),
            failure_message_key=config.get("failure_message_key"),
        )

        if rebind_model:
            # Reattaching a paused channel is configuration only. Do not project its
            # WAL again, announce another lifecycle outcome or advance the workflow.
            replacement = runner_result.live_run
            if runner_result.status is not RunStatus.PAUSED or replacement is None:
                return {"failed": True, "error": "workflow_model_rebind_unavailable"}
            replacement.workflow_model = workflow_model
            if chat_id in getattr(transport, "connections", {}):
                transport.connections[chat_id].update(agents=agents, context=ctx_dict)
            transport.register_live_ag2_workflow_run(chat_id, replacement)
            if derived_context_manager:
                transport.register_derived_context_manager(chat_id, derived_context_manager)
            return {"awaiting_user_input": True, "run_status": "paused"}

        if runner_result.status is RunStatus.PAUSED and runner_result.close_reason == TASK_BATCH_RECOVERY_REQUIRED:
            # A blocked re-entry neither asks for user input nor finishes the
            # run. Leave the channel and session intact for verified recovery.
            wf_logger.warning("[%s] Task batch recovery required chat=%s", workflow_name_upper, chat_id)
            error_code = TASK_BATCH_RECOVERY_REQUIRED.upper()
            try:
                await transport.send_event_to_ui({
                    "kind": "error", "workflow": workflow_name, "chat_id": chat_id,
                    "status": "paused", "error_code": error_code,
                    "message": runner_result.error,
                }, chat_id)
            except Exception:
                wf_logger.warning("[%s] Recovery pause notification failed", workflow_name_upper, exc_info=True)
            finally:
                _unregister_derived_context_manager(transport, chat_id)
            payload = _assemble_result_payload(
                workflow_name=workflow_name, chat_id=chat_id, app_id=app_id, user_id=user_id,
                workflow_complete=False, awaiting_user_input=False, run_failed=False, run_error=runner_result.error,
                workflow_status_value="paused", agents_created=len(agents), agent_turns=0,
                ag2_channel_id=runner_result.channel_id, ag2_close_reason=runner_result.close_reason,
                structured_outputs=runner_result.structured_outputs,
            )
            payload["error_code"] = error_code
            return payload

        structured_validation_failed = _structured_output_validation_failed(runner_result)

        if not structured_validation_failed:
            sequence_counter = await _project_ag2_wal_to_mozaiks_transport(
                runner_result=runner_result,
                transport=transport,
                persistence_manager=persistence_manager,
                chat_id=chat_id,
                app_id=app_id,
                agent_name_by_id=runner_result.agent_name_by_id,
                initial_sequence=0,
                derived_context_manager=derived_context_manager,
                structured_registry=structured_registry,
            )
            _apply_derived_agent_text_from_runner_result(
                runner_result=runner_result,
                derived_context_manager=derived_context_manager,
                context_variables=ctx_dict,
            )
        else:
            sequence_counter = 0

        ctx_dict.update(dict(runner_result.context_variables or {}))
        run_failed = runner_result.status is RunStatus.FAILED
        run_error = _run_failure_text(runner_result)
        awaiting_user_input = runner_result.status is RunStatus.PAUSED
        run_completed = runner_result.status is RunStatus.COMPLETED
        if run_failed:
            await persistence_manager.mark_chat_failed(chat_id, app_id=app_id)
        pause_agent = _last_agent_name_from_runner_result(runner_result) if awaiting_user_input else None
        run_status = (
            "failed" if run_failed
            else "paused" if awaiting_user_input
            else "completed" if run_completed
            else "in_progress"
        )
        if awaiting_user_input:
            live_run = getattr(runner_result, "live_run", None)
            if live_run is not None and hasattr(transport, "register_live_ag2_workflow_run"):
                try:
                    live_run.workflow_model = workflow_model
                    transport.register_live_ag2_workflow_run(chat_id, live_run)
                except Exception as live_reg_err:
                    wf_logger.debug(
                        "[%s] LIVE_AG2_RUN_REGISTER_FAILED chat=%s: %s",
                        workflow_name_upper,
                        chat_id,
                        live_reg_err,
                    )
            await transport.send_event_to_ui(
                {
                    "kind": "awaiting_reply",
                    "workflow": workflow_name,
                    "chat_id": chat_id,
                    "source_agent": pause_agent or initial_agent_name,
                    "reason": "awaiting_user_reply",
                    "display": "composer",
                    "interaction_type": "input_request",
                },
                chat_id,
            )
        await transport.send_event_to_ui(
            _run_complete_event(
                workflow_name=workflow_name,
                chat_id=chat_id,
                runner_result=runner_result,
                pause_agent=pause_agent,
            ),
            chat_id,
        )
        if runner_result.error == CHANNEL_TERMINAL_ERROR:
            # The resumed channel had already ended; tell the caller why.
            await transport.send_session_ended_error(chat_id=chat_id)
        stream_state = {
            "run_completed": bool(run_completed and not run_failed),
            "awaiting_user_input": awaiting_user_input,
            "failed": run_failed,
            "error": run_error,
            "run_status": run_status,
            "sequence_counter": sequence_counter,
        }

        # 11) Persist the final AG2 orchestration/network snapshot. The agent
        # context bridge is a detached store and is intentionally not overlaid
        # here; unifying those stores is a separate runtime architecture change.
        await _persist_context_variables(
            persistence_manager,
            chat_id=chat_id,
            app_id=app_id,
            workflow_name=workflow_name,
            variables=dict(ctx_dict),
        )

        workflow_complete = run_completed and not awaiting_user_input and not run_failed
        workflow_status_value = 1 if workflow_complete else 0

        if run_failed:
            wf_logger.error("[%s] Run failed%s", workflow_name_upper, f": {run_error}" if run_error else "")
            if lifecycle_manager is not None:
                try:
                    await lifecycle_manager.execute_trigger(
                        "on_fail",
                        context_variables=context_bridge,
                        app_id=app_id,
                        execution_id=chat_id,
                        chat_id=chat_id,
                        user_id=user_id,
                        workflow_name=workflow_name,
                        error=run_error,
                    )
                except Exception as fail_lifecycle_err:
                    wf_logger.debug("[%s] Lifecycle on_fail failed: %s", workflow_name_upper, fail_lifecycle_err)
        elif awaiting_user_input:
            wf_logger.info("[%s] Run paused awaiting user input", workflow_name_upper)
        else:
            wf_logger.info("[%s] Run completed", workflow_name_upper)

        duration_sec = perf_counter() - start_time
        wf_logger.info("[EXECUTION_COMPLETE] Duration: %.2fs", duration_sec)

        result_payload = _assemble_result_payload(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=app_id,
            user_id=user_id,
            workflow_complete=workflow_complete,
            awaiting_user_input=awaiting_user_input,
            run_failed=run_failed,
            run_error=run_error,
            workflow_status_value=workflow_status_value,
            agents_created=len(agents),
            agent_turns=sequence_counter,
            ag2_channel_id=runner_result.channel_id,
            ag2_close_reason=runner_result.close_reason,
            structured_outputs=runner_result.structured_outputs,
        )

    except (ChatLeaseLostError, TokenUsageDenied):
        # Lease loss and admission pauses must not terminalize a resumable run.
        raise
    except Exception as e:
        logger.error("[%s] Orchestration failed: %s", workflow_name_upper, e, exc_info=True)
        if rebind_model:
            return {"failed": True, "error": "workflow_model_rebind_unavailable"}
        await persistence_manager.mark_chat_failed(chat_id, app_id=app_id)
        if lifecycle_manager is not None:
            try:
                await lifecycle_manager.execute_trigger(
                    "on_fail",
                    app_id=app_id,
                    execution_id=chat_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    workflow_name=workflow_name,
                    error=str(e),
                )
            except Exception as _lc_err:
                wf_logger.debug("[%s] on_fail lifecycle trigger failed: %s", workflow_name_upper, _lc_err)
        try:
            await transport.send_event_to_ui(
                {"kind": "error", "workflow": workflow_name, "chat_id": chat_id, "message": "An internal error occurred.", "error": "internal_error", "status": "failed"},
                chat_id,
            )
        except Exception as _ev_err:
            wf_logger.debug("[%s] Failed to emit error event: %s", workflow_name_upper, _ev_err)
        try:
            await transport.send_event_to_ui(
                {"kind": "run_complete", "workflow": workflow_name, "chat_id": chat_id, "run_completed": False, "awaiting_user_input": False, "status": "failed", "reason": "failed", "error": "internal_error"},
                chat_id,
            )
        except Exception as _rc_err:
            wf_logger.debug("[%s] Failed to emit run_complete event: %s", workflow_name_upper, _rc_err)
        raise
    finally:
        try:
            if workflow_status_value == 1:
                await persistence_manager.mark_chat_completed(chat_id, app_id=app_id)
        except Exception as _persist_exc:
            wf_logger.warning("[%s] MARK_CHAT_COMPLETED_FAILED chat=%s: %s", workflow_name_upper, chat_id, _persist_exc)

    # Post-run cleanup and final logging
    try:
        duration = perf_counter() - start_time
        failed_label = bool(isinstance(result_payload, dict) and result_payload.get("failed"))
        final_label = "completed" if workflow_status_value == 1 else ("failed" if failed_label else "awaiting_input")
        wf_lifecycle_logger.info(
            "[%s] Workflow settled",
            workflow_name_upper,
            duration_sec=duration,
            event_count=stream_state.get("sequence_counter", 0) if isinstance(stream_state, dict) else 0,
            agent_count=len(agents),
            chat_id=chat_id,
            app_id=app_id,
            result_status=final_label if result_payload else "empty",
        )
        chat_logger.info(
            "[%s] WORKFLOW_%s chat_id=%s duration=%.2fs agents=%d",
            workflow_name_upper,
            "COMPLETED" if workflow_status_value == 1 else ("FAILED" if failed_label else "AWAITING_INPUT"),
            chat_id, duration, len(agents),
        )
        try:
            agent_outputs_file = get_agent_outputs_dir() / f"agent_outputs_{chat_id}.jsonl"
            if agent_outputs_file.exists():
                file_size = agent_outputs_file.stat().st_size
                with open(agent_outputs_file, encoding="utf-8") as f:
                    line_count = sum(1 for _ in f)
                print("\n" + "=" * 80)
                print(f"AGENT OUTPUTS LOG: {agent_outputs_file.resolve()}")
                print(f"Outputs: {line_count}  Size: {file_size:,} bytes")
                print("=" * 80 + "\n")
        except Exception:
            pass
    finally:
        if not stream_state.get("awaiting_user_input"):
            _unregister_derived_context_manager(transport, chat_id)

    return result_payload
