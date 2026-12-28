from __future__ import annotations

import importlib
import inspect
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import uuid4

from pydantic import TypeAdapter

from logs.logging_config import get_core_logger
from mozaiksai.core.data.persistence.persistence_manager import (
    SERVER_OWNED_SESSION_FIELDS,
    AG2PersistenceManager,
    _context_authority_policy_for_workflow,
)
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.workflow.context.authority import (
    CALLER_INPUT_WRITER,
    TRANSITION_ROUTER_WRITER,
    ContextAuthorityError,
    ContextWriterId,
    build_context_authority_policy,
)
from mozaiksai.core.workflow.pack.config import get_transition, load_global_pack_graph
from mozaiksai.core.workflow.pack.schema import WorkflowTransition

from .build_binding import (
    BuildIdentity,
    ExpectedBuildBaseline,
    RefinementModel,
    RetryPlanSource,
    RunBuildBinding,
)
from .build_context import revalidate_build_context
from .model import RoutingDecision, TriggerInput
from .trigger_routing import TriggerRoutingContribution

if TYPE_CHECKING:
    from mozaiksai.core.runtime.composition.workflow_result import WorkflowResultGrant

logger = get_core_logger("session_launcher")
_PERSISTENCE_MANAGER = AG2PersistenceManager()


class _SessionOptions(TypedDict, total=False):
    run_model: RefinementModel
    workflow_result_grant: WorkflowResultGrant
    journey_parent_chat_id: str
    retry_plan_source: RetryPlanSource


@dataclass(slots=True)
class PreparedWorkflowLaunch:
    app_id: str
    user_id: str
    trigger_source: str
    workflow_id: str
    requested_workflow_id: str | None
    validated_context: dict[str, Any]
    trigger_meta: dict[str, Any]
    routing_decision: RoutingDecision
    session_router: Any
    journey_id: str | None = None
    chat_id: str | None = None
    session_fields: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorkflowLaunchResult:
    chat_id: str
    app_id: str
    user_id: str
    workflow_id: str
    requested_workflow_id: str | None
    websocket_url: str
    trigger_source: str
    routing_explanation: str
    rerouted_by_dependency: bool
    journey_id: str | None
    validated_context: dict[str, Any]
    trigger_meta: dict[str, Any]
    routing_decision: RoutingDecision


@dataclass(slots=True)
class TransitionLaunchResult:
    resolution_type: str
    transition_id: str
    option_id: str | None
    context_variables: dict[str, Any]
    journey_id: str | None = None
    next_transition_id: str | None = None
    transition: WorkflowTransition | None = None
    workflow_launch: WorkflowLaunchResult | None = None


_CONTEXT_MAX_KEYS = 50
_CONTEXT_MAX_VALUE_BYTES = 65_536  # 64 KB per value


def validate_context_for_workflow(
    workflow_id: str,
    merged_context: dict[str, Any],
    *,
    writer_id: ContextWriterId = TRANSITION_ROUTER_WRITER,
) -> dict[str, Any]:
    validated_context: dict[str, Any] = {}
    if not merged_context:
        return validated_context

    try:
        from mozaiksai.core.workflow.workflow_manager import workflow_manager

        wf_cfg = workflow_manager.get_config(workflow_id) or {}
        definitions = (wf_cfg.get("context_variables") or {}).get("definitions", {})
        declared_keys = set(definitions.keys())
        transition_rules = (wf_cfg.get("transition_graph") or {}).get("transition_rules") or []
        policy = (
            build_context_authority_policy(
                workflow_name=workflow_id,
                definitions=definitions,
                transition_rules=transition_rules,
            )
            if definitions
            else None
        )
    except Exception as exc:
        logger.error(
            "SESSION_LAUNCH_CONTEXT_AUTHORITY_LOAD_FAILED: workflow=%s error=%s",
            workflow_id,
            exc,
        )
        raise ContextAuthorityError(
            f"Unable to load context authority for workflow '{workflow_id}'"
        ) from exc

    for key, value in merged_context.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if declared_keys and key not in declared_keys:
            logger.warning("SESSION_LAUNCH_CONTEXT_KEY_REJECTED: key=%s workflow=%s", key, workflow_id)
            continue
        if policy is not None:
            try:
                policy.require_can_write(key, writer_id=writer_id)
            except ContextAuthorityError:
                logger.warning("SESSION_LAUNCH_CONTEXT_AUTHORITY_REJECTED: key=%s workflow=%s writer=%s", key, workflow_id, writer_id)
                raise
        if isinstance(value, str) and len(value.encode()) > _CONTEXT_MAX_VALUE_BYTES:
            logger.warning(
                "SESSION_LAUNCH_CONTEXT_VALUE_TOO_LARGE: key=%s workflow=%s size=%d limit=%d",
                key,
                workflow_id,
                len(value.encode()),
                _CONTEXT_MAX_VALUE_BYTES,
            )
            continue
        if len(validated_context) >= _CONTEXT_MAX_KEYS:
            logger.warning(
                "SESSION_LAUNCH_CONTEXT_TOO_MANY_KEYS: workflow=%s limit=%d",
                workflow_id,
                _CONTEXT_MAX_KEYS,
            )
            break
        validated_context[key] = value
    return validated_context


def admit_launch_context(
    workflow_id: str, context: dict[str, Any], *, writer_id: ContextWriterId = TRANSITION_ROUTER_WRITER,
) -> dict[str, Any]:
    """Validate ordinary launch input separately from trusted registry projections."""
    policy = _context_authority_policy_for_workflow(workflow_id)
    admitted = revalidate_build_context(policy, context, reject_overrides=True)
    ordinary = {key: value for key, value in admitted.items() if key not in policy.build_context_keys}
    return {
        **validate_context_for_workflow(workflow_id, ordinary, writer_id=writer_id),
        **{key: value for key, value in admitted.items() if key in policy.build_context_keys},
    }


async def apply_launch_context_provider(
    *,
    workflow_id: str,
    context_variables: dict[str, Any],
    app_id: str,
    user_id: str,
    trigger_source: str,
    trigger_payload: dict[str, Any] | None = None,
    requested_workflow_id: str | None = None,
    journey_id: str | None = None,
) -> dict[str, Any]:
    """Apply an optional launch context provider before workflow validation."""
    provider_spec = str(os.getenv("MOZAIKS_LAUNCH_CONTEXT_PROVIDER") or "").strip()
    if not provider_spec:
        return dict(context_variables or {})
    if ":" not in provider_spec:
        raise ValueError("MOZAIKS_LAUNCH_CONTEXT_PROVIDER must declare module:function")

    module_name, function_name = provider_spec.split(":", 1)
    module_name = module_name.strip()
    function_name = function_name.strip()
    if not module_name or not function_name:
        raise ValueError("MOZAIKS_LAUNCH_CONTEXT_PROVIDER must declare module:function")

    try:
        provider = getattr(importlib.import_module(module_name), function_name)
        result = provider(
            workflow_id=workflow_id,
            requested_workflow_id=requested_workflow_id,
            context_variables=dict(context_variables or {}),
            trigger_payload=dict(trigger_payload or {}),
            app_id=app_id,
            user_id=user_id,
            trigger_source=trigger_source,
            journey_id=journey_id,
        )
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            raise TypeError(
                f"Launch context provider {provider_spec} must return a mapping, "
                f"got {type(result).__name__}"
            )
        return dict(result)
    except Exception as exc:
        logger.warning(
            "SESSION_LAUNCH_CONTEXT_PROVIDER_FAILED: provider=%s workflow=%s error=%s",
            provider_spec,
            workflow_id,
            exc,
        )
        raise


async def create_routed_chat_session(
    *,
    workflow_id: str,
    app_id: str,
    user_id: str,
    context_variables: dict[str, Any],
    trigger_meta: dict[str, Any],
    session_router: Any | None = None,
    journey_id: str | None = None,
    chat_id: str | None = None,
    session_fields: dict[str, Any] | None = None,
    build_registry_id: str | None = None,
    source_chat_id: str | None = None,
    persistence_manager: Any | None = None,
    run_model: RefinementModel | None = None,
    workflow_result_grant: WorkflowResultGrant | None = None,
    journey_parent_chat_id: str | None = None,
    retry_plan_source: RetryPlanSource | None = None,
) -> str:
    persistence = persistence_manager if persistence_manager is not None else _PERSISTENCE_MANAGER
    chat_id = chat_id or str(uuid4())
    if SERVER_OWNED_SESSION_FIELDS.intersection(context_variables):
        raise ContextAuthorityError("Caller context cannot contain server-owned session fields")
    if session_fields is None:
        allowed, reason = await get_platform_hooks().call_chat_prereqs(
            app_id, user_id, workflow_id, persistence,
        )
        if not allowed:
            raise ValueError(reason or "Chat prerequisites not met")
        session_fields = await get_platform_hooks().call_chat_session_fields(
            app_id=app_id,
            user_id=user_id,
            workflow_name=workflow_id,
            chat_id=chat_id,
            trigger_source=str(trigger_meta.get("trigger_source") or "chat"),
            build_registry_id=build_registry_id,
            source_chat_id=source_chat_id,
        )
    if "workflow_run_model" in session_fields:
        raise ValueError("Bind the workflow run model through the session creation argument")
    if run_model is not None and (
        session_fields.get("run_build_binding") is not None or context_variables.get("transport_purpose") == "ask_carrier"
    ):
        raise ValueError("This workflow session cannot select a run model")
    extra_fields: dict[str, Any] = {"trigger_meta": trigger_meta}
    extra_fields.update(context_variables)
    extra_fields.update({key: value for key, value in session_fields.items() if key not in SERVER_OWNED_SESSION_FIELDS})
    # Direct host/journey creation and session hooks share the launch trust boundary.
    policy = _context_authority_policy_for_workflow(workflow_id)
    extra_fields = revalidate_build_context(policy, extra_fields, reject_overrides=True)

    options: _SessionOptions = {}
    if run_model is not None:
        options["run_model"] = run_model
    if workflow_result_grant is not None:
        options["workflow_result_grant"] = workflow_result_grant
    if journey_parent_chat_id is not None:
        options["journey_parent_chat_id"] = journey_parent_chat_id
    if retry_plan_source is not None:
        options["retry_plan_source"] = retry_plan_source
    await persistence.create_chat_session(
        chat_id=chat_id,
        app_id=app_id,
        workflow_name=workflow_id,
        user_id=user_id,
        extra_fields=extra_fields or None,
        **options,
    )
    # Creation may return an existing row. Never attach a new build to a
    # different chat that happened to occupy the preassigned id.
    writer = getattr(getattr(session_router, "_store", None), "_overview_writer", None)
    if isinstance(writer, str):
        chats = await persistence._coll()
        if not await chats.find_one({
            "_id": chat_id, "app_id": app_id, "user_id": user_id, "workflow_name": workflow_id,
            "trigger_meta.overview_attempt_id": writer,
        }, {"_id": 1}):
            raise ValueError("Overview launch identity was not persisted")
    server_fields = {key: value for key, value in session_fields.items() if key in SERVER_OWNED_SESSION_FIELDS}
    if server_fields:
        await persistence.persist_server_owned_session_fields(
            chat_id=chat_id, app_id=app_id, user_id=user_id, workflow_name=workflow_id, fields=server_fields,
        )

    if session_router is not None:
        if server_fields.get("run_build_binding") is not None:
            binding = RunBuildBinding.model_validate(server_fields["run_build_binding"])
            session_router = session_router.for_target(binding.target_app_id)
        await session_router.bind_workflow_session(
            app_id=app_id,
            user_id=user_id,
            workflow_id=workflow_id,
            chat_id=chat_id,
            journey_id=journey_id,
        )
    return chat_id


def _build_trigger_meta(
    *,
    trigger_source: str,
    routing_decision: RoutingDecision,
    extra_trigger_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    trigger_meta: dict[str, Any] = {
        "trigger_source": trigger_source,
        "requested_workflow_id": routing_decision.requested_workflow_id,
        "resolved_workflow_id": routing_decision.workflow_id,
        "rerouted_by_dependency": bool(routing_decision.rerouted_by_dependency),
    }
    if routing_decision.journey_id:
        trigger_meta["journey_id"] = routing_decision.journey_id
    for key, value in (extra_trigger_meta or {}).items():
        if value is None:
            continue
        trigger_meta[key] = value
    return trigger_meta


async def prepare_routed_workflow_launch(
    *,
    workflow_id: str | None,
    app_id: str,
    user_id: str,
    trigger_source: str = "chat",
    context_variables: dict[str, Any] | None = None,
    trigger_payload: dict[str, Any] | None = None,
    journey_id: str | None = None,
    session_router: Any | None = None,
    extra_trigger_meta: dict[str, Any] | None = None,
    build_registry_id: str | None = None,
    source_chat_id: str | None = None,
    routing_contribution: TriggerRoutingContribution | None = None,
    refinement_model: RefinementModel | None = None,
    chat_id: str | None = None,
    expected_baseline: ExpectedBuildBaseline | None = None,
    _before_allocation: Callable[[str], Awaitable[None]] | None = None,
) -> PreparedWorkflowLaunch:
    # Reject unsupported individual entry into a parallel phase before host hooks
    # allocate a build. Fan-out belongs to the existing journey advancement owner.
    from mozaiksai.core.workflow.pack.config import (
        get_workflow_sequence,
        infer_auto_workflow_sequence_for_start,
        load_global_pack_graph,
        normalize_step_groups,
        require_workflow_sequence_member,
    )

    from .router import get_session_router

    pack = load_global_pack_graph()
    initial_workflow = workflow_id or (routing_contribution.workflow_id if routing_contribution else None)
    initial_journey = journey_id or (routing_contribution.journey_id if routing_contribution else None)
    if initial_workflow:
        # A public trigger label never grants router write authority. Reject
        # protected caller state before host hooks can allocate a build.
        validate_context_for_workflow(initial_workflow, dict(context_variables or {}), writer_id=CALLER_INPUT_WRITER)
    if initial_journey and initial_workflow:
        require_workflow_sequence_member(pack, initial_journey, initial_workflow)
    if pack is not None and initial_workflow and trigger_source != "run_complete":
        sequence = (get_workflow_sequence(pack, initial_journey) if initial_journey
                    else infer_auto_workflow_sequence_for_start(pack, initial_workflow))
        if sequence is not None and any(initial_workflow in group and len(group) > 1
                                        for group in normalize_step_groups(sequence.steps, pack=pack)):
            raise ValueError("Parallel workflow phases require journey advancement before initial allocation")
    if (initial_journey and initial_workflow and trigger_source in {"page", "action"}
            and routing_contribution is None and build_registry_id is None and source_chat_id is None):
        await (session_router or get_session_router()).route_trigger(
            TriggerInput(
                app_id=app_id, user_id=user_id, trigger_source=trigger_source, workflow_id=initial_workflow,
                journey_id=initial_journey, context_variables=dict(context_variables or {}),
                trigger_payload=dict(trigger_payload or {}),
            ),
            persist=False,
        )
    chat_id = chat_id or str(uuid4())
    allowed, reason = await get_platform_hooks().call_chat_prereqs(
        app_id, user_id, workflow_id or "", _PERSISTENCE_MANAGER,
    )
    if not allowed:
        raise ValueError(reason or "Chat prerequisites not met")
    if expected_baseline is not None:
        if routing_contribution is None or not routing_contribution.require_exact_route:
            raise ValueError("An exact build selection requires a bounded workflow route")
        # The existing route phase verifies ownership without allocating a run.
        fields = await get_platform_hooks().call_chat_session_fields(
            app_id=app_id, user_id=user_id, workflow_name=workflow_id or "", chat_id=chat_id,
            phase="route", trigger_source=trigger_source, build_registry_id=build_registry_id,
        )
        if not fields.get("target_app_id"):
            raise ValueError("The selected build target is unavailable")
        preflight_router = (session_router or get_session_router()).for_target(fields["target_app_id"])
        await preflight_router.route_trigger(
            TriggerInput(app_id=app_id, user_id=user_id, trigger_source=trigger_source, workflow_id=workflow_id,
                         journey_id=journey_id, context_variables=context_variables or {}, trigger_payload=trigger_payload or {}),
            contribution=routing_contribution, persist=False,
        )
        if _before_allocation is not None:
            # Preflight above is read-only. Fence one winner immediately
            # before the first hook that can allocate a new build.
            await _before_allocation(fields["target_app_id"])
    elif _before_allocation is not None:
        raise ValueError("An allocation fence requires an exact build baseline")
    baseline_kwargs: dict[str, Any] = {"expected_baseline": expected_baseline} if expected_baseline is not None else {}
    session_fields = await get_platform_hooks().call_chat_session_fields(
        app_id=app_id,
        user_id=user_id,
        workflow_name=workflow_id or "",
        chat_id=chat_id,
        trigger_source=trigger_source,
        build_registry_id=build_registry_id,
        source_chat_id=source_chat_id,
        **baseline_kwargs,
    )
    router = session_router or get_session_router()
    if session_fields.get("run_build_binding") is not None:
        binding = RunBuildBinding.model_validate(session_fields["run_build_binding"])
        if refinement_model is not None:
            if source_chat_id is not None and trigger_source != "refinement" and binding.refinement_model != refinement_model:
                raise ValueError("The selected model does not match the source build session")
            if binding.refinement_model not in (None, refinement_model):
                raise ValueError("The selected model does not match this build session")
            binding = RunBuildBinding.model_validate({**binding.model_dump(), "refinement_model": refinement_model})
            session_fields["run_build_binding"] = binding.model_dump()
        router = router.for_target(binding.target_app_id)
    elif refinement_model is not None:
        raise ValueError("A model selection requires a registered build session")
    routing_kwargs: dict[str, Any] = {"contribution": routing_contribution} if routing_contribution is not None else {}
    routing_decision = await router.route_trigger(
        TriggerInput(
            app_id=app_id,
            user_id=user_id,
            trigger_source=trigger_source,
            workflow_id=workflow_id,
            journey_id=journey_id,
            context_variables=context_variables or {},
            trigger_payload=trigger_payload or {},
        ),
        **routing_kwargs,
    )
    resolved_workflow_id = routing_decision.workflow_id
    policy = _context_authority_policy_for_workflow(resolved_workflow_id)
    for key in policy.build_context_keys.intersection(context_variables or {}):
        policy.require_can_write(key, writer_id=CALLER_INPUT_WRITER)
    for key in policy.build_context_keys.intersection(routing_decision.context_seed):
        policy.require_can_write(key, writer_id=TRANSITION_ROUTER_WRITER)
    caller_context = validate_context_for_workflow(
        resolved_workflow_id, dict(context_variables or {}), writer_id=CALLER_INPUT_WRITER,
    )
    router_context = validate_context_for_workflow(
        resolved_workflow_id, dict(routing_decision.context_seed), writer_id=TRANSITION_ROUTER_WRITER,
    )
    merged_context = {**caller_context, **router_context}
    merged_context = await apply_launch_context_provider(
        workflow_id=resolved_workflow_id,
        requested_workflow_id=routing_decision.requested_workflow_id,
        context_variables=merged_context,
        trigger_payload=trigger_payload,
        app_id=app_id,
        user_id=user_id,
        trigger_source=trigger_source,
        journey_id=routing_decision.journey_id,
    )
    # Provider contributions are trusted router input. Preserve unchanged caller
    # values under their own writer rather than upgrading them with the seed.
    caller_values = {key: value for key, value in merged_context.items()
                     if key in caller_context and key not in router_context and value == caller_context[key]}
    router_values = {key: value for key, value in merged_context.items() if key not in caller_values}
    validated_context = {
        **admit_launch_context(resolved_workflow_id, caller_values, writer_id=CALLER_INPUT_WRITER),
        **admit_launch_context(resolved_workflow_id, router_values, writer_id=TRANSITION_ROUTER_WRITER),
    }
    trigger_meta = _build_trigger_meta(
        trigger_source=trigger_source,
        routing_decision=routing_decision,
        extra_trigger_meta=extra_trigger_meta,
    )
    return PreparedWorkflowLaunch(
        app_id=app_id,
        user_id=user_id,
        trigger_source=trigger_source,
        workflow_id=resolved_workflow_id,
        requested_workflow_id=routing_decision.requested_workflow_id,
        validated_context=validated_context,
        trigger_meta=trigger_meta,
        routing_decision=routing_decision,
        session_router=router,
        journey_id=routing_decision.journey_id,
        chat_id=chat_id,
        session_fields=session_fields,
    )


async def launch_prepared_workflow(
    launch: PreparedWorkflowLaunch, *, journey_parent_chat_id: str | None = None, retry_plan_source: RetryPlanSource | None = None,
) -> WorkflowLaunchResult:
    options: _SessionOptions = {"journey_parent_chat_id": journey_parent_chat_id} if journey_parent_chat_id is not None else {}
    if retry_plan_source is not None:
        options["retry_plan_source"] = retry_plan_source
    chat_id = await create_routed_chat_session(
        workflow_id=launch.workflow_id,
        app_id=launch.app_id,
        user_id=launch.user_id,
        context_variables=launch.validated_context,
        trigger_meta=launch.trigger_meta,
        session_router=launch.session_router,
        journey_id=launch.journey_id,
        chat_id=launch.chat_id,
        session_fields=launch.session_fields,
        **options,
    )
    return WorkflowLaunchResult(
        chat_id=chat_id,
        app_id=launch.app_id,
        user_id=launch.user_id,
        workflow_id=launch.workflow_id,
        requested_workflow_id=launch.requested_workflow_id,
        websocket_url=f"/ws/{launch.workflow_id}/{launch.app_id}/{chat_id}/{launch.user_id}",
        trigger_source=launch.trigger_source,
        routing_explanation=launch.routing_decision.explanation,
        rerouted_by_dependency=bool(launch.routing_decision.rerouted_by_dependency),
        journey_id=launch.journey_id,
        validated_context=dict(launch.validated_context),
        trigger_meta=dict(launch.trigger_meta),
        routing_decision=launch.routing_decision,
    )


async def launch_routed_workflow(
    *,
    workflow_id: str | None,
    app_id: str,
    user_id: str,
    trigger_source: str = "chat",
    context_variables: dict[str, Any] | None = None,
    trigger_payload: dict[str, Any] | None = None,
    journey_id: str | None = None,
    session_router: Any | None = None,
    extra_trigger_meta: dict[str, Any] | None = None,
    build_registry_id: str | None = None,
    source_chat_id: str | None = None,
    refinement_model: RefinementModel | None = None,
    routing_contribution: TriggerRoutingContribution | None = None,
) -> WorkflowLaunchResult:
    launch = await prepare_routed_workflow_launch(
        workflow_id=workflow_id,
        app_id=app_id,
        user_id=user_id,
        trigger_source=trigger_source,
        context_variables=context_variables,
        trigger_payload=trigger_payload,
        journey_id=journey_id,
        session_router=session_router,
        extra_trigger_meta=extra_trigger_meta,
        build_registry_id=build_registry_id,
        source_chat_id=source_chat_id,
        refinement_model=refinement_model,
        routing_contribution=routing_contribution,
    )
    return await launch_prepared_workflow(launch)


async def launch_transition(
    *,
    app_id: str,
    user_id: str,
    transition_id: str,
    option_id: str | None = None,
    context_variables: dict[str, Any] | None = None,
    journey_id: str | None = None,
    session_router: Any | None = None,
    extra_trigger_meta: dict[str, Any] | None = None,
    build_registry_id: str | None = None,
    source_chat_id: str | None = None,
    refinement_model: RefinementModel | None = None,
) -> TransitionLaunchResult:
    from .router import get_session_router, get_session_router_for_chat

    # Keep the authenticated execution host separate from the build target used
    # to scope router state and artifact queries.
    host_app_id = app_id
    caller_context = dict(context_variables or {})
    router = session_router or get_session_router()
    if source_chat_id is not None:
        router = await get_session_router_for_chat(
            app_id=app_id, user_id=user_id, chat_id=source_chat_id, session_router=router,
        )
    elif build_registry_id is not None:
        fields = await get_platform_hooks().call_chat_session_fields(
            app_id=app_id, user_id=user_id, workflow_name="", chat_id=str(uuid4()),
            phase="route", trigger_source="transition", build_registry_id=build_registry_id,
        )
        target_app_id = TypeAdapter(BuildIdentity).validate_python(fields.get("target_app_id"))
        router = router.for_target(target_app_id)

    pack = load_global_pack_graph()
    source_transition = get_transition(pack, transition_id) if pack is not None else None
    is_chat_session = (
        source_transition is not None
        and getattr(source_transition, "transition_type", None) == "chat_session"
    )

    resolution = await router.resolve_transition(
        app_id=app_id,
        user_id=user_id,
        transition_id=transition_id,
        option_id=option_id,
        journey_id=journey_id,
        context_seed=caller_context,
    )

    if resolution.resolution_type == "transition":
        next_transition = get_transition(pack, resolution.target_id) if pack is not None else None
        if next_transition is None:
            raise ValueError(
                f"Transition '{resolution.target_id}' could not be loaded after resolution"
            )
        return TransitionLaunchResult(
            resolution_type="transition",
            transition_id=transition_id,
            option_id=resolution.option_id,
            journey_id=resolution.journey_id,
            next_transition_id=resolution.target_id,
            transition=next_transition,
            context_variables=dict(resolution.context_seed),
        )

    route_decision = resolution.routing_decision
    if route_decision is None:
        raise ValueError("Workflow transition resolution is missing routing decision")

    source_context: dict[str, Any] = {}
    if source_chat_id is not None:
        from mozaiksai.core.workflow.pack.journey_orchestrator import _project_launch_context

        source_document = await router._find_chat_doc(
            coll=await router._persistence._coll(), app_id=app_id, user_id=user_id, chat_id=source_chat_id,
        )
        if source_document is None:
            raise ValueError("The transition source session is no longer available")
        source_context = _project_launch_context(source_document, route_decision.workflow_id)
    workflow_launch = await launch_routed_workflow(
        workflow_id=route_decision.requested_workflow_id,
        app_id=host_app_id,
        user_id=user_id,
        trigger_source="transition",
        context_variables=caller_context,
        routing_contribution=TriggerRoutingContribution(
            workflow_id=route_decision.workflow_id, journey_id=route_decision.journey_id,
            context_seed={
                **source_context,
                **{key: value for key, value in resolution.context_seed.items()
                   if key not in caller_context or value != caller_context[key]},
                **dict(route_decision.context_seed),
            },
            explanation=route_decision.explanation, lifecycle_state=route_decision.lifecycle_state,
            require_exact_route=True,
        ),
        journey_id=route_decision.journey_id,
        session_router=router,
        build_registry_id=build_registry_id,
        source_chat_id=source_chat_id,
        refinement_model=refinement_model,
        extra_trigger_meta={
            "transition_id": transition_id,
            "option_id": resolution.option_id,
            **(extra_trigger_meta or {}),
        },
    )
    effective_resolution_type = "chat_session" if is_chat_session else "workflow"
    return TransitionLaunchResult(
        resolution_type=effective_resolution_type,
        transition_id=transition_id,
        option_id=resolution.option_id,
        context_variables=dict(resolution.context_seed),
        journey_id=resolution.journey_id,
        workflow_launch=workflow_launch,
    )


async def emit_workflow_launch_navigation(
    *,
    source_chat_id: str | None,
    workflow_launch: WorkflowLaunchResult,
) -> bool:
    chat_id = str(source_chat_id or "").strip()
    if not chat_id:
        return False

    try:
        from mozaiksai.core.transport.simple_transport import SimpleTransport

        transport = await SimpleTransport.get_instance()
        await transport.send_event_to_ui(
            {
                "schema_version": "mozaiks.ui.event.v1",
                "type": "chat.navigate",
                "data": {
                    "chat_id": workflow_launch.chat_id,
                    "workflow_name": workflow_launch.workflow_id,
                    "requested_workflow_name": workflow_launch.requested_workflow_id
                    or workflow_launch.workflow_id,
                    "app_id": workflow_launch.app_id,
                    "websocket_url": workflow_launch.websocket_url,
                },
                "timestamp": datetime.now(UTC).isoformat(),
            },
            chat_id,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Failed to emit workflow launch navigation from source chat %s to launched chat %s: %s",
            chat_id,
            workflow_launch.chat_id,
            exc,
        )
        return False


__all__ = [
    "emit_workflow_launch_navigation",
    "PreparedWorkflowLaunch",
    "TransitionLaunchResult",
    "WorkflowLaunchResult",
    "create_routed_chat_session",
    "launch_prepared_workflow",
    "launch_routed_workflow",
    "launch_transition",
    "prepare_routed_workflow_launch",
    "validate_context_for_workflow",
]
