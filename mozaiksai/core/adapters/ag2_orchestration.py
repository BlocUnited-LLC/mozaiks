# FILE: mozaiksai/core/adapters/ag2_orchestration.py
# DESCRIPTION: AG2-specific implementation of OrchestrationPort.
#
# This is one of the narrow files allowed to import AG2 types directly.
# When AG2 ships bidirectional streaming or a new engine is added, the adapter
# boundary changes instead of transport/runtime callers.
#
# Consumers (transport, runtime routes, workflow callers) interact
# exclusively through the OrchestrationPort protocol and never import AG2.
# ==============================================================================
"""AG2OrchestrationAdapter — wraps AG2 Network execution behind OrchestrationPort.

Responsibilities:
    - run()    → delegates to orchestration_patterns.run_workflow_orchestration()
    - resume() → same call with initial_agent_name_override set to resume_agent
    - cancel() → delegates to SimpleTransport.pause_background_workflow()
    - capabilities() → reports engine version and supported features

This adapter does not own workflow-specific task planning. AG2 1.0 provides the
agent and network execution substrate; Mozaiks owns deterministic contracts
around AG2, such as workflow YAML loading, structured-output validation, context
persistence, artifact materialization, and task-batch dependency contracts.

Architecture (Layer 1.5):

    ┌─────────────┐      ┌────────────────────────────────┐
    │  Transport   │─────►│  OrchestrationPort (protocol)  │
    │ (websocket)  │      │    run / resume / cancel        │
    └─────────────┘      └───────────────┬────────────────┘
                                         │
                          ┌──────────────▼──────────────┐
                          │  AG2OrchestrationAdapter     │
                          │  (this file)                 │
                          │  ┌────────────────────────┐  │
                          │  │ orchestration_patterns  │  │
                          │  │ + AG2NetworkRunner      │  │
                          │  └────────────────────────┘  │
                          └──────────────┬──────────────┘
                                         │ emits events
                          ┌──────────────▼──────────────┐
                          │ UnifiedEventDispatcher       │
                          │  ├─ Task batch observers     │
                          │  ├─ Workflow sequence hooks  │
                          │  └─ AutoToolHandler          │
                          └─────────────────────────────┘
"""

from __future__ import annotations

import asyncio
from typing import Any

from logs.logging_config import get_core_logger
from mozaiksai.core.ports.orchestration import (
    ResumeRequest,
    RunRequest,
    RunResult,
    RunStatus,
)
from mozaiksai.core.runtime.persistence.distributed_lock import assert_chat_mutable

logger = get_core_logger("ag2_orchestration_adapter")


def _ag2_version() -> str:
    """Return the installed AG2 version string."""
    import ag2

    return str(getattr(ag2, "__version__", "unknown"))


class AG2OrchestrationAdapter:
    """Implements :class:`OrchestrationPort` for the AG2 engine.

    Lifecycle:
        1. Singleton per process — the runtime host creates one instance at startup.
        2. Transport calls ``run()`` / ``resume()`` / ``cancel()`` on it.
        3. Events flow to listeners through the UnifiedEventDispatcher, NOT through
           return values.  ``run()`` / ``resume()`` return a summary ``RunResult``.
    """

    def __init__(self) -> None:
        self._version = _ag2_version()

    # ------------------------------------------------------------------
    # OrchestrationPort.run
    # ------------------------------------------------------------------

    async def run(self, request: RunRequest) -> RunResult:
        """Start a workflow orchestration.

        Delegates to ``orchestration_patterns.run_workflow_orchestration()``
        which creates beta Agents, opens an AG2 Network workflow channel, runs
        the compiled transition graph through AG2, and projects resulting WAL
        packets through Mozaiks persistence/transport.

        The function is long-running (blocks until the loop finishes or pauses).
        Callers should wrap in ``asyncio.create_task()`` when fire-and-forget
        semantics are desired (e.g. ``_run_workflow_background``).
        """
        try:
            from mozaiksai.core.workflow.orchestration_patterns import (
                run_workflow_orchestration,
            )

            result = await run_workflow_orchestration(
                workflow_name=request.workflow_name,
                app_id=request.app_id,
                chat_id=request.chat_id,
                user_id=request.user_id,
                initial_message=request.initial_message,
                initial_agent_name_override=request.initial_agent_name_override,
                **self._with_network_store(request.app_id, request.chat_id, request.extra),
            )

            return self._interpret_result(request, result)

        except asyncio.CancelledError:
            logger.info(
                "AG2 run cancelled (paused) workflow=%s chat=%s",
                request.workflow_name,
                request.chat_id,
            )
            return RunResult(
                status=RunStatus.CANCELLED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
            )

        except Exception as exc:
            logger.error(
                "AG2 run failed workflow=%s chat=%s: %s",
                request.workflow_name,
                request.chat_id,
                exc,
                exc_info=True,
            )
            return RunResult(
                status=RunStatus.FAILED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
                error="internal_error",
            )

    # ------------------------------------------------------------------
    # OrchestrationPort.resume
    # ------------------------------------------------------------------

    async def resume(self, request: ResumeRequest) -> RunResult:
        """Resume a paused workflow.

        The Network runner reopens the chat-scoped AG2 KnowledgeStore, lets AG2
        hydrate the Hub/WAL, and reattaches the human and Agent identities. If
        ``injected_context`` is provided, it is persisted before reconnection so
        the next turn sees it in ``context_variables``.
        """
        try:
            # If injected_context is provided (e.g. task batch results),
            # persist it BEFORE resuming so the next agent sees it.
            if request.injected_context:
                await self._inject_context_before_resume(request)

            from mozaiksai.core.workflow.orchestration_patterns import (
                run_workflow_orchestration,
            )

            extra = self._with_network_store(request.app_id, request.chat_id, request.extra)
            extra["resume_existing_only"] = True
            result = await run_workflow_orchestration(
                workflow_name=request.workflow_name,
                app_id=request.app_id,
                chat_id=request.chat_id,
                user_id=request.user_id,
                initial_message=None,
                initial_agent_name_override=request.resume_agent,
                **extra,
            )

            return self._interpret_result(
                RunRequest(
                    workflow_name=request.workflow_name,
                    app_id=request.app_id,
                    chat_id=request.chat_id,
                    user_id=request.user_id,
                ),
                result,
            )

        except asyncio.CancelledError:
            return RunResult(
                status=RunStatus.CANCELLED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
            )

        except Exception as exc:
            logger.error(
                "AG2 resume failed workflow=%s chat=%s: %s",
                request.workflow_name,
                request.chat_id,
                exc,
                exc_info=True,
            )
            return RunResult(
                status=RunStatus.FAILED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
                error="internal_error",
            )

    # ------------------------------------------------------------------
    # OrchestrationPort.cancel
    # ------------------------------------------------------------------

    async def cancel(self, run_id: str) -> None:
        """Abort a running workflow by cancelling its background task.

        ``run_id`` is the ``chat_id``.
        """
        try:
            from mozaiksai.core.transport.simple_transport import SimpleTransport

            transport = await SimpleTransport.get_instance()
            if transport:
                cancelled = await transport.pause_background_workflow(
                    chat_id=run_id, reason="cancel_requested"
                )
                if cancelled:
                    logger.info("Cancelled AG2 run chat=%s", run_id)
                else:
                    logger.debug("No active task to cancel for chat=%s", run_id)
        except Exception as exc:
            logger.warning("Cancel failed for chat=%s: %s", run_id, exc)

    # ------------------------------------------------------------------
    # OrchestrationPort.capabilities
    # ------------------------------------------------------------------

    async def has_persisted_execution(self, *, app_id: str, chat_id: str) -> bool:
        """Query AG2's chat namespace without hydrating a Hub or loading agents."""
        store = self._with_network_store(app_id, chat_id, {})["knowledge_store"]
        return bool(await store.exists("/"))

    def capabilities(self) -> dict[str, Any]:
        return {
            "engine": "ag2",
            "version": self._version,
            "supports_pause": True,
            "supports_resume": True,
            "supports_task_batches": True,
            "supports_cancel": True,
            "supports_structured_outputs": True,
            "supports_network_transition_graph": True,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _with_network_store(app_id: str, chat_id: str, extra: dict[str, Any]) -> dict[str, Any]:
        resolved = dict(extra)
        if "knowledge_store" not in resolved:
            from mozaiksai.core.adapters.ag2_knowledge_store import MongoAG2KnowledgeStore

            resolved["knowledge_store"] = MongoAG2KnowledgeStore(
                app_id=app_id,
                chat_id=chat_id,
            )
        return resolved

    def _interpret_result(
        self, request: RunRequest, raw: dict[str, Any] | None
    ) -> RunResult:
        """Convert the raw dict from ``run_workflow_orchestration`` into a typed RunResult."""
        if raw is None:
            return RunResult(
                status=RunStatus.COMPLETED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
            )

        run_completed = bool(raw.get("run_completed", False))
        awaiting_user_input = bool(raw.get("awaiting_user_input", False))
        run_status = raw.get("run_status")
        normalized_run_status = str(run_status or "").strip().lower()
        failed = bool(raw.get("failed")) or normalized_run_status == "failed"

        if failed:
            return RunResult(
                status=RunStatus.FAILED,
                chat_id=request.chat_id,
                workflow_name=request.workflow_name,
                usage=raw.get("usage"),
                error=str(raw.get("error") or "") or None,
            )

        if run_completed and not awaiting_user_input and normalized_run_status not in {"0", "in_progress", "paused"}:
            status = RunStatus.COMPLETED
        elif awaiting_user_input or not run_completed:
            status = RunStatus.PAUSED
        else:
            status = RunStatus.COMPLETED

        blocked = status is RunStatus.PAUSED and not awaiting_user_input and raw.get("error_code")
        return RunResult(
            status=status,
            chat_id=request.chat_id,
            workflow_name=request.workflow_name,
            usage=raw.get("usage"),
            error=raw.get("error") if blocked else None,
            error_code=raw.get("error_code") if blocked else None,
        )

    async def _inject_context_before_resume(self, request: ResumeRequest) -> None:
        """Persist injected context into the chat session before resume.

        This ensures the next agent's prompt middleware can read the
        injected outputs from ``context_variables``.
        """
        if not request.injected_context:
            return
        # Guard before the try: a lease-loss refusal must abort the resume,
        # never degrade into the warning path below.
        assert_chat_mutable(app_id=request.app_id, chat_id=request.chat_id)
        from mozaiksai.core.data.persistence import AG2PersistenceManager

        pm = AG2PersistenceManager()
        await pm.assert_chat_resumable(request.chat_id, request.app_id)
        try:
            from mozaiksai.core.multitenant import build_app_scope_filter

            coll = await pm._coll()
            await coll.update_one(
                {"_id": request.chat_id, **build_app_scope_filter(request.app_id)},
                {"$set": {f"extra_context.{k}": v for k, v in request.injected_context.items()}},
            )
            logger.debug(
                "Injected %d context keys before resume chat=%s",
                len(request.injected_context),
                request.chat_id,
            )
        except Exception as exc:
            logger.warning(
                "Failed to inject context before resume chat=%s: %s",
                request.chat_id,
                exc,
            )


# ---------------------------------------------------------------------------
# Module-level singleton accessor
# ---------------------------------------------------------------------------

_adapter: AG2OrchestrationAdapter | None = None


def get_ag2_adapter() -> AG2OrchestrationAdapter:
    """Return the process-wide AG2 adapter singleton."""
    global _adapter
    if _adapter is None:
        _adapter = AG2OrchestrationAdapter()
    return _adapter


__all__ = ["AG2OrchestrationAdapter", "get_ag2_adapter"]
