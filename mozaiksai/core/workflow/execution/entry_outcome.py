"""Factory workflows' entry outcome: finish a run from code before any agent turn.

An ``orchestrator.yaml`` ``entry_outcome`` names a function that the runtime
calls once per new run. It runs after context load, ``before_chat`` lifecycle
tools and the runtime authority check, and before any agent, model
configuration or AG2 channel exists. The function returns None to run the
declared graph, or one of the declared ``terminal_values``. For a terminal
value, the runtime writes it to ``context_key`` with deterministic_tool
authority, persists the context, marks the chat completed and announces the
completion. No agent runs and no model is called.

Generated workflows cannot use it. The AgentGenerator quality gate and the
generated-bundle validator refuse the field with ``ENTRY_OUTCOME_FACTORY_ONLY``.
The workflow manager refuses to load it, and this module refuses to run it, for
a workflow served from the active app's own workflows root. That root is where
generated and product workflows run. A copy of the Factory workflows served
from another path, such as a bind mount, or as the workflows root of an active
Factory bundle (``factory_app/app``), stays a Factory workflow.
"""

from __future__ import annotations

import importlib.util
import inspect
import logging
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from mozaiksai.resources import resolve_factory_workflows_root

from ..context.authority import DETERMINISTIC_TOOL_WRITER, require_unchanged_runtime_authority
from ..context.frozen import detach
from ..contract_validation import ENTRY_OUTCOME_FACTORY_ONLY, resolve_entry_outcome_file
from ..paths import candidate_app_workflows_roots, resolve_active_app_root

logger = logging.getLogger(__name__)


def _is_factory_app_bundle(app_root: Path) -> bool:
    """The Factory's own bundle, recognised the way ``mozaiks serve`` and the host bootstrap select it."""
    return app_root.name == "app" and app_root.parent.name == "factory_app"


def require_factory_entry_outcome(workflow_name: str, workflow_path: Path) -> None:
    """Refuse an entry outcome on a workflow the active app owns.

    The packaged Factory workflows root is always Factory, and so is the
    workflows root of an active Factory bundle (``factory_app/app``), such as
    the copy a container serves with ``mozaiks serve .`` over a wheel install.
    Otherwise the workflow is refused when it sits under the active app's own
    workflows root, where generated and product workflows are served.
    """
    path = workflow_path.resolve()
    factory_root = resolve_factory_workflows_root()
    factory = factory_root.resolve() if factory_root is not None else None
    if factory is not None and path.is_relative_to(factory):
        return
    active_app = resolve_active_app_root()
    if _is_factory_app_bundle(active_app):
        return
    for app_root in candidate_app_workflows_roots(active_app):
        if app_root != factory and path.is_relative_to(app_root):
            raise ValueError(
                f"{ENTRY_OUTCOME_FACTORY_ONLY}: {workflow_name} is served from the app's own workflows "
                f"root {app_root}, and entry_outcome is reserved for Factory workflows. If that root is "
                "a copy of the Factory workflows, set MOZAIKS_FACTORY_APP_PATH to its factory_app folder"
            )


def _entry_function(workflow_name: str, spec: Mapping[str, Any]) -> Callable[..., Any]:
    """Load the declared function the way workflow tools are loaded, for Factory workflows only."""
    from ..agents.tools import _ensure_workflow_import_paths
    from ..workflow_manager import workflow_manager

    workflow_path = workflow_manager.resolve_workflow_path(workflow_name)
    if workflow_path is None:
        raise ValueError(f"entry_outcome workflow {workflow_name!r} is not loaded")
    require_factory_entry_outcome(workflow_name, workflow_path)
    file_path = resolve_entry_outcome_file(workflow_path, str(spec["file"]))
    _ensure_workflow_import_paths(base_dir=workflow_path, file_path=file_path)
    module_name = f"workflows.{workflow_name}.tools.{file_path.stem}"
    module_spec = importlib.util.spec_from_file_location(module_name, file_path)
    if module_spec is None or module_spec.loader is None:
        raise ValueError(f"entry_outcome file {spec['file']!r} cannot be imported")
    module = importlib.util.module_from_spec(module_spec)
    # Register before execution, as the tools loader does, so postponed
    # annotations resolve through sys.modules.
    sys.modules[module_name] = module
    try:
        module_spec.loader.exec_module(module)
    except BaseException:
        if sys.modules.get(module_name) is module:
            sys.modules.pop(module_name, None)
        raise
    function = getattr(module, str(spec["function"]), None)
    if not callable(function) or "context_variables" not in inspect.signature(function).parameters:
        raise ValueError(f"entry_outcome {spec['function']!r} must be a function that accepts context_variables")
    return cast(Callable[..., Any], function)


async def finish_with_entry_outcome(
    *,
    workflow_name: str,
    app_id: str,
    chat_id: str,
    user_id: str | None,
    spec: Mapping[str, Any],
    context_variables: dict[str, Any],
    policy: Any,
    persistence_manager: Any,
    transport: Any,
    started_at: float,
) -> dict[str, Any] | None:
    """Run the entry function. Return the completed run's result, or None to run the graph.

    Any other return value, or context written alongside None, raises, so a
    defect fails the run instead of falling back to a model turn.
    """
    from logs.logging_config import get_workflow_logger

    from ..agents.factory import ContextVariablesBridge, _workflow_tool_invocation
    from ..orchestration_patterns import (
        _assemble_result_payload,
        _persist_context_variables,
        chat_logger,
    )

    function = _entry_function(workflow_name, spec)
    context_key = str(spec["context_key"])
    run_identity = (workflow_name, app_id, chat_id)
    before = detach(dict(context_variables))
    bridge = ContextVariablesBridge(context_variables, authority_policy=policy)
    # Without the bound run, closed writes fall back to the context_bridge
    # writer and are refused.
    bridge._bind_run(run_identity, policy)
    with _workflow_tool_invocation(bridge, writer_id=DETERMINISTIC_TOOL_WRITER):
        value = function(context_variables=bridge)
        if inspect.isawaitable(value):
            value = await value
        if value is None:
            updates = bridge.consume_authorized_context_updates(policy=policy, run_identity=run_identity)
            if updates["set"] or updates["delete"]:
                raise ValueError("entry_outcome wrote context without ending the run")
            logger.info("ENTRY_OUTCOME_CONTINUED workflow=%s chat=%s", workflow_name, chat_id)
            return None
        if not isinstance(value, str) or value not in spec["terminal_values"]:
            raise ValueError(f"entry_outcome returned undeclared value {value!r}")
        # The runtime records the outcome, under the same deterministic_tool authority.
        bridge[context_key] = value
        bridge.consume_authorized_context_updates(policy=policy, run_identity=run_identity)
        snapshot = bridge.snapshot()
        require_unchanged_runtime_authority(before, snapshot, policy=policy)

    # Durable first: the journey advances only once the chat is stored as completed.
    await _persist_context_variables(
        persistence_manager, chat_id=chat_id, app_id=app_id, workflow_name=workflow_name, variables=snapshot,
    )
    await persistence_manager.mark_chat_completed(chat_id, app_id=app_id)
    try:
        await transport.send_event_to_ui(
            {
                "kind": "run_complete",
                "workflow": workflow_name,
                "chat_id": chat_id,
                "run_completed": True,
                "awaiting_user_input": False,
                "status": "completed",
                "reason": "finished",
                "entry_outcome": value,
            },
            chat_id,
        )
    except Exception as announce_error:
        # The completed chat is already stored; the workflow bridge announces
        # a completed run that sent no run_complete of its own.
        logger.warning("ENTRY_OUTCOME_ANNOUNCE_FAILED workflow=%s chat=%s: %s", workflow_name, chat_id, announce_error)
    logger.info(
        "ENTRY_OUTCOME_COMPLETED workflow=%s chat=%s key=%s value=%s", workflow_name, chat_id, context_key, value,
    )
    # The same settle lines as a run that went through its agents.
    duration = perf_counter() - started_at
    get_workflow_logger(workflow_name, chat_id=chat_id).info(
        "[%s] Workflow settled", workflow_name.upper(), duration_sec=duration, event_count=0, agent_count=0,
        chat_id=chat_id, app_id=app_id, result_status="completed",
    )
    chat_logger.info(
        "[%s] WORKFLOW_COMPLETED chat_id=%s duration=%.2fs agents=0 entry_outcome=%s",
        workflow_name.upper(), chat_id, duration, value,
    )
    return {
        **_assemble_result_payload(
            workflow_name=workflow_name,
            chat_id=chat_id,
            app_id=app_id,
            user_id=user_id,
            workflow_complete=True,
            awaiting_user_input=False,
            run_failed=False,
            run_error=None,
            workflow_status_value=1,
            agents_created=0,
            agent_turns=0,
            ag2_channel_id=None,
            ag2_close_reason=None,
            structured_outputs=[],
        ),
        "entry_outcome": value,
    }


__all__ = ["finish_with_entry_outcome", "require_factory_entry_outcome"]
