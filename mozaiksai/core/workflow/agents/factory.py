# ==============================================================================
# FILE: mozaiksai/core/workflow/agents/factory.py
# DESCRIPTION: AG2 Agent factory for workflow orchestration.
# ==============================================================================
from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial, wraps
from typing import Annotated, Any, Literal, get_args, get_origin, get_type_hints

from ag2 import Agent
from ag2.middleware.builtin import RetryMiddleware
from pydantic import Field

from mozaiksai.core.adapters.llm_fallback import (
    llm_config_to_ag2_config,
    resolve_structured_output_mode,
    response_schema_to_ag2,
)
from mozaiksai.core.media.ag2 import (
    build_ag2_image_generation_tools,
    image_generation_enabled,
    prepare_llm_config_for_media,
)
from mozaiksai.core.media.middleware import build_ag2_media_harvest_middleware

from ..context.authority import (
    CONTEXT_BRIDGE_WRITER,
    DETERMINISTIC_TOOL_WRITER,
    ContextAuthorityError,
    ContextAuthorityPolicy,
    ContextWriterId,
    resolve_declared_context_writer,
)
from ..context.context_utils import (
    apply_context_exposures as _apply_context_exposures,
)
from ..context.context_utils import (
    context_to_dict as _context_to_dict,
)
from ..context.frozen import detach, freeze
from ..context.schema import load_context_variables_config
from ..context.structured_output_overlay import StructuredOutputOverlay
from ..outputs.runtime_validation import structured_model_for_agent
from ..outputs.structured import (
    get_provider_response_model,
    get_structured_outputs_for_workflow,
    supports_provider_response_format,
)
from ..workflow_manager import workflow_manager
from .a2a import create_a2a_remote_agent, load_a2a_agent_specs

logger = logging.getLogger(__name__)
_conv_logger = logging.getLogger("mozaiks.workflow.agent_messages")

_SENSITIVE_CONTEXT_KEY_PARTS = (
    "authorization",
    "cookie",
    "credential",
    "key",
    "password",
    "secret",
    "token",
)


def _safe_context_keys(context_dict: dict[str, Any]) -> list[str]:
    """Return context keys that are useful for debugging and safe to list."""

    keys: list[str] = []
    for key in sorted(str(raw_key) for raw_key in context_dict):
        lowered = key.lower()
        if any(part in lowered for part in _SENSITIVE_CONTEXT_KEY_PARTS):
            continue
        keys.append(key)
    return keys


def _supports_ag2_native_web_tool(
    tool: Literal["web_search", "web_fetch"],
    llm_config: Mapping[str, Any] | None,
    model_config: Any | None = None,
) -> bool:
    """Return whether one AG2 native hosted web tool fits the active provider.

    AG2 web tools use provider-specific schemas. The capped Studio gateway
    and OpenAI Chat Completions accept only local function declarations here.
    The OpenAI Responses API hosts web search but no fetch tool: AG2 rejects
    ``WebFetchTool`` on that route, and its web search opens pages itself.
    """
    if "MOZAIKS_JOURNEY_GATEWAY_BASE_URL" in os.environ:
        # The capped Luna route funds text and local function calls only.
        return False

    config = dict(llm_config or {})
    entry = ((config.get("config_list") or [{}])[0] or {})
    api_type = str(entry.get("api_type") or "openai").strip().lower()
    if api_type != "openai":
        return bool(config.get("ag2_native_web_tools"))

    from ag2.config import OpenAIResponsesConfig

    # Only the host can opt in to a separately billed tool. Trust the adapter's
    # resolved route, including explicit False, over any conflicting raw flags.
    return (
        tool == "web_search"
        and isinstance(model_config, OpenAIResponsesConfig)
        and config.get("ag2_native_web_tools", True) is True
        and os.getenv("MOZAIKS_ALLOW_PAID_OPENAI_WEB_SEARCH") == "1"
    )


def _log_existing_app_discovery_projection(
    *,
    agent_name: str,
    agent_variables: list[str],
    context_dict: dict[str, Any],
    system_message: str,
) -> None:
    """Log evidence coverage without writing repository content or credentials."""
    if agent_name != "DiscoveryHostAgent":
        return

    evidence_keys = (
        "app_intelligence_summary",
        "app_intelligence_catalog",
        "app_intelligence_progress",
        "app_intelligence_health",
        "source_context_catalog",
        "context_graph_pack",
        "preload_summary",
        "repo_summary",
        "frontend_repo_summary",
        "backend_repo_summary",
        "api_inventory",
        "runtime_observations",
        "auth_hypothesis",
        "app_name",
        "tech_stack",
        "existing_experience_summary",
    )
    present = [key for key in evidence_keys if context_dict.get(key)]
    missing = [key for key in evidence_keys if key not in present]
    prompt_markers = [key for key in evidence_keys if f"{key.upper()}:" in system_message]
    repo_summary = context_dict.get("repo_summary")
    app_intelligence_catalog = context_dict.get("app_intelligence_catalog")
    logger.info(
        "[EXISTING_APP_DISCOVERY_CONTEXT_PROJECTION] agent=%s preload_status=%s "
        "intake_ready=%s app_intelligence_status=%s app_intelligence_ready=%s "
        "app_intelligence_present=%s declared=%s evidence_present=%s evidence_missing=%s "
        "prompt_markers=%s repo_metadata_present=%s prompt_chars=%s",
        agent_name,
        context_dict.get("preload_status"),
        bool(context_dict.get("preloaded_context_ready")),
        context_dict.get("app_intelligence_status"),
        bool(context_dict.get("app_intelligence_ready")),
        bool(isinstance(app_intelligence_catalog, dict) and app_intelligence_catalog.get("present")),
        len(agent_variables),
        present,
        missing,
        prompt_markers,
        bool(isinstance(repo_summary, dict) and repo_summary.get("success")),
        len(system_message),
    )


# ------------------------------------------------------------------
# CONTEXT BRIDGE
# ------------------------------------------------------------------

@dataclass(slots=True)
class _WorkflowToolInvocation:
    bridge: ContextVariablesBridge
    policy: ContextAuthorityPolicy | None
    run_identity: tuple[str, str, str] | None
    user_id: str | None
    writer_id: ContextWriterId = DETERMINISTIC_TOOL_WRITER
    active: bool = True
    validated_output: StructuredOutputOverlay | None = None
    result_agent: str | None = None


_WORKFLOW_TOOL_INVOCATION: ContextVar[_WorkflowToolInvocation | None] = ContextVar(
    "mozaiks_workflow_tool_invocation", default=None
)


def active_workflow_tool_run() -> tuple[str, str, str, str]:
    """Return runtime-owned workflow/app/chat/actor identity for this invocation."""
    invocation = _WORKFLOW_TOOL_INVOCATION.get()
    if (
        invocation is None
        or not invocation.active
        or invocation.run_identity is None
        or invocation.policy is None
        or invocation.user_id is None
        or invocation.bridge._authority_policy is not invocation.policy
        or invocation.bridge._run_identity != invocation.run_identity
        or invocation.bridge.get("user_id") != invocation.user_id
    ):
        raise PermissionError("workflow_tool_invocation_unavailable")
    return (*invocation.run_identity, invocation.user_id)


def active_workflow_result_input() -> tuple[str, dict[str, Any]]:
    """The canonical automatic result operation's producer and validated output."""
    active_workflow_tool_run()
    invocation = _WORKFLOW_TOOL_INVOCATION.get()
    if invocation is None or invocation.result_agent is None or invocation.validated_output is None:
        raise PermissionError("Workflow results require validated automatic tool output")
    return invocation.result_agent, invocation.validated_output.get("structured_output")


@contextmanager
def _workflow_tool_invocation(
    bridge: ContextVariablesBridge, *, writer_id: ContextWriterId = DETERMINISTIC_TOOL_WRITER,
    validated_output: StructuredOutputOverlay | None = None,
    result_agent: str | None = None,
):
    actor = bridge.get("user_id")
    invocation = _WorkflowToolInvocation(
        bridge, bridge._authority_policy, bridge._run_identity,
        actor if isinstance(actor, str) and actor.strip() else None,
        writer_id=writer_id, validated_output=validated_output, result_agent=result_agent,
    )
    token = _WORKFLOW_TOOL_INVOCATION.set(invocation)
    try:
        yield
    finally:
        # Revocation also invalidates records inherited by unfinished child tasks.
        invocation.active = False
        _WORKFLOW_TOOL_INVOCATION.reset(token)


class ContextVariablesBridge:
    """Shared workflow context exposed to tools and committed through AG2.

    Tool code mutates this bridge with a small dict-like API. During an AG2
    Network turn, the runner consumes the recorded mutations and injects them
    into the AG2 workflow packet's ``context_updates`` payload so AG2 routing
    conditions see the same state that tools just wrote.
    """

    __slots__ = (
        "__data",
        "_pending_set",
        "_pending_delete",
        "_pending_writers",
        "_authority_policy",
        "_run_identity",
        "_mozaiks_context_authority_policy",
    )

    def __init__(
        self,
        data: dict[str, Any],
        *,
        authority_policy: ContextAuthorityPolicy | None = None,
    ) -> None:
        self.__data: dict[str, Any] = detach(data)  # type: ignore[assignment]
        self._pending_set: dict[str, Any] = {}
        self._pending_delete: set[str] = set()
        self._pending_writers: dict[str, ContextWriterId] = {}
        self._authority_policy = authority_policy
        self._run_identity: tuple[str, str, str] | None = None
        self._mozaiks_context_authority_policy = authority_policy

    def _bind_run(
        self, run_identity: tuple[str, str, str], policy: ContextAuthorityPolicy | None,
    ) -> None:
        if policy is not self._authority_policy:
            raise ContextAuthorityError("context_authority.bridge_policy_mismatch")
        if policy is not None and policy.workflow_name != run_identity[0]:
            raise ContextAuthorityError("context_authority.bridge_workflow_mismatch")
        if self._run_identity is not None and self._run_identity != run_identity:
            raise ContextAuthorityError("context_authority.bridge_run_mismatch")
        self._run_identity = run_identity

    def _effective_writer(self, key: str) -> ContextWriterId:
        invocation = _WORKFLOW_TOOL_INVOCATION.get()
        if (
            invocation is not None
            and invocation.active
            and invocation.bridge is self
            and invocation.policy is self._authority_policy
            and invocation.run_identity is not None
            and invocation.run_identity == self._run_identity
        ):
            return resolve_declared_context_writer(
                key, base_writer=CONTEXT_BRIDGE_WRITER,
                declared_writer=invocation.writer_id, policy=self._authority_policy,
            )
        return CONTEXT_BRIDGE_WRITER

    # AG2-compatible read/write API
    def get(self, key: str, default: Any = None) -> Any:
        return freeze(self.__data.get(key, default))

    def set(self, key: str, value: Any) -> None:
        self[key] = value

    def __getitem__(self, key: str) -> Any:
        return freeze(self.__data[key])

    def __setitem__(self, key: str, value: Any) -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise KeyError("context variable key must be non-empty")
        writer = self._effective_writer(clean_key)
        if self._authority_policy is not None:
            self._authority_policy.require_can_write(clean_key, writer_id=writer, operation="set")
        self.__data[clean_key] = detach(value)
        self._pending_set[clean_key] = detach(value)
        self._pending_delete.discard(clean_key)
        self._pending_writers[clean_key] = writer

    def pop(self, key: str, default: Any = None) -> Any:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise KeyError("context variable key must be non-empty")
        writer = self._effective_writer(clean_key)
        if self._authority_policy is not None:
            self._authority_policy.require_can_write(clean_key, writer_id=writer, operation="delete")
        existed = clean_key in self.__data
        value = self.__data.pop(clean_key, default)
        if existed:
            self._pending_set.pop(clean_key, None)
            self._pending_delete.add(clean_key)
            self._pending_writers[clean_key] = writer
        return detach(value)

    def delete(self, key: str) -> None:
        self.pop(key, None)

    def __contains__(self, key: str) -> bool:
        return key in self.__data

    def __iter__(self):
        return iter(self.__data)

    def keys(self):
        """Return canonical context keys (strings are immutable — no wrapping needed)."""
        return self.__data.keys()

    def items(self):
        """Return (key, frozen_value) pairs. Values are recursively immutable views."""
        return ((k, freeze(v)) for k, v in self.__data.items())

    def values(self):
        """Return frozen values. Each value is a recursively immutable view."""
        return (freeze(v) for v in self.__data.values())

    def to_dict(self) -> dict[str, Any]:
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        """Return a deep copy of canonical state with no shared references.

        Use this for serialization, persistence, logging, and prompt rendering.
        The returned dict is a plain mutable copy — mutations to it cannot
        reach canonical state. Only ScopedContextWriter / ContextAuthorityPolicy
        can mutate canonical state.
        """
        return detach(self.__data)

    def _hydrate_channel_context(
        self, data: Mapping[str, Any], *, policy: ContextAuthorityPolicy | None,
        run_identity: tuple[str, str, str],
    ) -> None:
        """Restore the trusted AG2 channel snapshot before executing a turn.

        Hydration is not a tool mutation: the Hub already authorized and stored
        these facts. Replacement also removes stale seed keys absent from AG2.
        """
        self._bind_run(run_identity, policy)
        self.__data = detach(dict(data))
        self.clear_context_updates()

    @property
    def data(self) -> dict[str, Any]:
        raise AttributeError(
            "ContextVariablesBridge.data has been removed to prevent mutable-reference "
            "exposure. Use bridge.snapshot() for a detached serializable copy, "
            "bridge[key] / bridge.get(key) for frozen reads, or bridge.keys() to "
            "iterate keys."
        )

    def clear_context_updates(self) -> None:
        self._pending_set.clear()
        self._pending_delete.clear()
        self._pending_writers.clear()

    def consume_authorized_context_updates(
        self, *, policy: ContextAuthorityPolicy | None, run_identity: tuple[str, str, str],
    ) -> dict[str, Any]:
        self._bind_run(run_identity, policy)
        for operation, keys in (("set", self._pending_set), ("delete", self._pending_delete)):
            for key in keys:
                writer = self._pending_writers.get(key)
                if writer is None:
                    raise ContextAuthorityError("context_authority.missing_mutation_provenance")
                if policy is not None:
                    policy.require_can_write(key, writer_id=writer, operation=operation)
        return self.consume_context_updates()

    def consume_context_updates(self) -> dict[str, Any]:
        updates = {
            "set": detach(self._pending_set),
            "delete": sorted(self._pending_delete),
        }
        self.clear_context_updates()
        return updates


# ------------------------------------------------------------------
# PROMPT SECTION COMPOSITION
# ------------------------------------------------------------------

def _compose_prompt_sections(sections: Sequence[dict[str, Any]] | dict[str, Any]) -> str:
    """Reconstruct the system message string from structured prompt sections."""
    parts: list[str] = []

    if isinstance(sections, dict) and not any(k in sections for k in ("heading", "content")):
        section_order = [
            "role", "objective", "context", "runtime_integrations",
            "guidelines", "instructions", "examples", "json_output_compliance", "output_format",
        ]
        array_sections = []
        for key in section_order:
            section_data = sections.get(key)
            if section_data and isinstance(section_data, dict):
                array_sections.append(section_data)
        sections = array_sections

    for section in sections:
        if not isinstance(section, dict):
            continue
        heading = section.get("heading")
        content = section.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        content = content.strip()
        if heading:
            parts.append(f"{heading}\n{content}" if content else heading)
        elif content:
            parts.append(content)

    return "\n\n".join(part.strip() for part in parts if part).strip()


# ------------------------------------------------------------------
# TOOL CONTEXT INJECTION
# ------------------------------------------------------------------

def _resolved_tool_annotations(fn: Callable, sig: inspect.Signature) -> dict[str, Any]:
    """Return the evaluated parameter annotations of ``sig``, by name.

    ``sig`` is the signature AG2 reads, so annotations come from it, never from
    ``fn.__annotations__``: a decorator may declare a different signature than
    the function it wraps, and that signature's constraints must survive.

    Tool modules commonly use ``from __future__ import annotations``, so string
    annotations are evaluated in the tool module's globals, the namespace AG2
    itself uses. Each is evaluated on its own, so one unresolvable annotation
    (for example a ``TYPE_CHECKING``-only name) does not stop the others; it is
    left as written. Annotations that are already objects are used as they are.
    """
    globalns = getattr(inspect.unwrap(fn), "__globals__", {})
    resolved: dict[str, Any] = {}
    for name, param in sig.parameters.items():
        annotation = param.annotation
        if not isinstance(annotation, str):
            continue

        def _holder() -> None:
            return None

        _holder.__annotations__ = {name: annotation}
        try:
            resolved[name] = get_type_hints(_holder, globalns=globalns, include_extras=True)[name]
        except Exception:
            continue
    return resolved


def _describe_with_field(annotation: Any) -> Any:
    """Turn plain-text ``Annotated`` metadata into a pydantic ``Field`` description.

    Tools describe a parameter as ``Annotated[T, "what it is"]``. AG2 builds a
    tool's schema through fast_depends, which evaluates every string inside
    ``Annotated`` as a forward reference, so any description that is not a
    Python expression raises ``SyntaxError`` and the agent cannot be created.
    ``Field(description=...)`` carries the same text into the tool schema.
    """
    if get_origin(annotation) is not Annotated:
        return annotation
    base, *metadata = get_args(annotation)
    if not any(isinstance(item, str) for item in metadata):
        return annotation
    described = tuple(
        Field(description=item) if isinstance(item, str) else item for item in metadata
    )
    return Annotated[(base, *described)]


def _llm_tool_signature(fn: Callable, sig: inspect.Signature) -> tuple[inspect.Signature, bool]:
    """Return the signature AG2 should build the tool schema from, and whether it changed."""
    if not any(
        param.annotation is not inspect.Parameter.empty for param in sig.parameters.values()
    ):
        return sig, False

    resolved = _resolved_tool_annotations(fn, sig)
    changed = False
    params: list[inspect.Parameter] = []
    for name, param in sig.parameters.items():
        annotation = resolved.get(name, param.annotation)
        described = _describe_with_field(annotation)
        if described is not annotation:
            changed = True
            params.append(param.replace(annotation=described))
        else:
            params.append(param)
    if not changed:
        return sig, False
    return sig.replace(parameters=params), True


def _wrap_tool_with_context(fn: Callable, context_bridge: ContextVariablesBridge) -> Callable:
    """Prepare a tool function for AG2.

    A tool with a ``context_variables`` parameter is wrapped so it receives a
    ContextVariablesBridge, and that parameter is hidden from the model. Any
    plain-text ``Annotated`` parameter description is presented to AG2 as a
    pydantic ``Field`` description (see ``_describe_with_field``). A function
    that needs neither change is returned unchanged.
    """
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return fn

    llm_sig, described = _llm_tool_signature(fn, sig)

    if "context_variables" not in sig.parameters:
        if not described:
            return fn
        return _with_signature(fn, llm_sig)

    # Hide context_variables from the schema exposed to the LLM.
    new_params = [p for name, p in llm_sig.parameters.items() if name != "context_variables"]
    new_sig = llm_sig.replace(parameters=new_params)

    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_wrapper(*args, **kwargs):
            if "context_variables" in kwargs:
                raise ContextAuthorityError("context_authority.tool_context_override")
            bound = new_sig.bind(*args, **kwargs)
            bound.arguments["context_variables"] = context_bridge
            call = inspect.BoundArguments(sig, bound.arguments)
            with _workflow_tool_invocation(context_bridge):
                return await fn(*call.args, **call.kwargs)

        async_wrapper.__signature__ = new_sig  # type: ignore[attr-defined]
        return async_wrapper
    else:
        @wraps(fn)
        def sync_wrapper(*args, **kwargs):
            if "context_variables" in kwargs:
                raise ContextAuthorityError("context_authority.tool_context_override")
            bound = new_sig.bind(*args, **kwargs)
            bound.arguments["context_variables"] = context_bridge
            call = inspect.BoundArguments(sig, bound.arguments)
            with _workflow_tool_invocation(context_bridge):
                return fn(*call.args, **call.kwargs)

        sync_wrapper.__signature__ = new_sig  # type: ignore[attr-defined]
        return sync_wrapper


def _with_signature(fn: Callable, sig: inspect.Signature) -> Callable:
    """Wrap ``fn`` without changing its behavior, so AG2 reads ``sig``."""
    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_passthrough(*args, **kwargs):
            return await fn(*args, **kwargs)

        async_passthrough.__signature__ = sig  # type: ignore[attr-defined]
        return async_passthrough

    @wraps(fn)
    def sync_passthrough(*args, **kwargs):
        return fn(*args, **kwargs)

    sync_passthrough.__signature__ = sig  # type: ignore[attr-defined]
    return sync_passthrough


def _structured_outputs_required(agent_config: Mapping[str, Any]) -> bool:
    if "structured_outputs_required" not in agent_config:
        raise ValueError(
            "Agent config must explicitly declare structured_outputs_required as true or false"
        )
    value = agent_config.get("structured_outputs_required")
    if not isinstance(value, bool):
        raise ValueError("Agent config structured_outputs_required must be a boolean")
    return value is True


def _required_structured_agent_names(
    agent_configs: Mapping[str, Any],
    *,
    local_agent_names: Sequence[str],
) -> set[str]:
    local_names = set(local_agent_names)
    return {
        str(agent_name)
        for agent_name, agent_config in agent_configs.items()
        if agent_name in local_names
        and isinstance(agent_config, Mapping)
        and _structured_outputs_required(agent_config)
    }


def _prepare_response_schema_for_agent(
    *,
    workflow_name: str,
    agent_name: str,
    agent_config: Mapping[str, Any],
    structured_model_cls: Any,
    llm_config_dict: Mapping[str, Any] | None,
) -> Any:
    mode = resolve_structured_output_mode(llm_config_dict)
    if structured_model_cls is None:
        if _structured_outputs_required(agent_config):
            raise ValueError(
                f"[AGENTS] Agent '{agent_name}' in workflow '{workflow_name}' declares "
                "structured_outputs_required: true but has no structured output registry entry"
            )
        return None

    if mode == "prompted":
        return response_schema_to_ag2(structured_model_cls, llm_config_dict)

    api_type = (
        ((llm_config_dict or {}).get("config_list") or [{}])[0].get("api_type")
        or "openai"
    ).lower()
    if api_type == "openai":
        supports_strict, offending_path = supports_provider_response_format(structured_model_cls)
        if not supports_strict:
            if _structured_outputs_required(agent_config):
                raise ValueError(
                    f"[AGENTS] Agent '{agent_name}' in workflow '{workflow_name}' requires "
                    "structured outputs, but its model cannot be prepared for provider "
                    f"strict response_schema: {offending_path} uses an untyped value or open-ended object"
                )
            return None
        return get_provider_response_model(structured_model_cls)

    if api_type == "google":
        # Gemini decodes against the schema and may leave out any property it
        # marks optional, including a nullable field a workflow validator needs
        # in some states: PatternAgent dropped pack_partition_reason in 10 of 15
        # samples. The wire projection requires every key (null stays allowed
        # where declared); the acceptance model still owns validation.
        return get_provider_response_model(structured_model_cls)

    # Anthropic / Ollama: pass the schema directly; AG2 routes it through the
    # provider's structured-output/tool mechanism.
    return structured_model_cls


# ------------------------------------------------------------------
# AGENT CREATION
# ------------------------------------------------------------------

async def create_agents(
    workflow_name: str,
    context_variables: Any | None = None,
    cache_seed: int | None = None,
    *,
    workflow_model: str | None = None,
) -> dict[str, Agent]:
    """Create AG2 Agent instances for a workflow."""

    logger.debug("[AGENTS] Creating AG2 agents for workflow: %s", workflow_name)

    from time import perf_counter

    start_time = perf_counter()
    workflow_config = workflow_manager.get_config(workflow_name) or {}
    agent_configs = workflow_config.get("agents", {})
    if "agents" in agent_configs:
        agent_configs = agent_configs["agents"]

    if isinstance(agent_configs, list):
        normalized: dict[str, Any] = {}
        for item in agent_configs:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                normalized[name.strip()] = item
        agent_configs = normalized

    if not isinstance(agent_configs, dict):
        logger.warning("[AGENTS] Invalid agents config for '%s'", workflow_name)
        agent_configs = {}

    # Normalise context to a mutable dict for the bridge
    if context_variables is None:
        ctx_dict: dict[str, Any] = {}
    elif isinstance(context_variables, dict):
        ctx_dict = context_variables
    elif hasattr(context_variables, "to_dict"):
        ctx_dict = context_variables.to_dict()
    elif hasattr(context_variables, "snapshot") and callable(getattr(context_variables, "snapshot", None)):
        ctx_dict = context_variables.snapshot()
    else:
        ctx_dict = {}

    authority_policy = getattr(context_variables, "_mozaiks_context_authority_policy", None)
    context_bridge = ContextVariablesBridge(ctx_dict, authority_policy=authority_policy)
    context_bridge._mozaiks_context_authority_policy = authority_policy

    a2a_specs = load_a2a_agent_specs(workflow_config)
    local_agent_names = [n for n in agent_configs if n not in a2a_specs]
    model_agent_names = [n for n in local_agent_names if not agent_configs[n].get("reply_tool")]

    llm_overrides = {"cache_seed": cache_seed} if cache_seed is not None else {}
    raw_binding = ctx_dict.get("run_build_binding")
    if model_agent_names and raw_binding is not None:
        from mozaiksai.core.session.build_binding import RunBuildBinding, refinement_model_config

        selected = RunBuildBinding.model_validate(raw_binding).refinement_model
        if selected is not None:
            from mozaiksai.core.adapters.llm_fallback import resolve_configured_provider_key

            selected_config = refinement_model_config(selected)
            key = resolve_configured_provider_key(selected_config["api_type"])
            if not key:
                raise ValueError("The selected refinement provider has no configured API key")
            llm_overrides["config_list"] = [{**selected_config, "api_key": key}]

    if model_agent_names and workflow_model is not None and "config_list" not in llm_overrides:
        from ..llm_config import resolve_workflow_model

        provider = await resolve_workflow_model(workflow_model)
        if provider is None:
            raise ValueError("The selected workflow model is no longer configured.")
        llm_overrides["config_list"] = [provider]

    base_llm_config: dict[str, Any] = {}
    if model_agent_names:
        try:
            from ..llm_config import get_llm_config as _get_base_llm_config

            extra = llm_overrides or None
            _, base_llm_config = await _get_base_llm_config(extra_config=extra)
        except Exception as err:
            logger.error("[AGENTS] Failed to load base LLM config: %s", err)
            return {}

    try:
        from .tools import load_agent_tool_functions

        agent_tool_functions = load_agent_tool_functions(workflow_name)
    except Exception as tool_err:
        logger.warning("[AGENTS] Failed loading tool functions: %s", tool_err)
        agent_tool_functions = {}

    auto_tool_agent_names = workflow_manager.get_auto_tool_agents(workflow_name)
    from ..declarative.contracts import ToolOutcomeSpec

    tool_outcomes = {
        tool["agent"]: ToolOutcomeSpec.model_validate(tool["outcome"])
        for tool in workflow_config.get("tools", [])
        if tool.get("outcome") is not None and isinstance(tool.get("agent"), str)
    }

    required_structured_agents = _required_structured_agent_names(
        agent_configs,
        local_agent_names=local_agent_names,
    )
    try:
        structured_registry = get_structured_outputs_for_workflow(workflow_name)
    except Exception as err:
        if required_structured_agents:
            raise ValueError(
                f"[AGENTS] Workflow '{workflow_name}' has required structured-output agents "
                f"{sorted(required_structured_agents)} but its structured output registry "
                f"could not load: {err}"
            ) from err
        structured_registry = {}

    context_dict: dict[str, Any] = {}
    if context_variables is not None:
        try:
            context_dict = _context_to_dict(context_variables)
        except Exception:
            pass

    # Task workers receive detached snapshots, not context-container attributes.
    # Resolve their prompt views from the same canonical YAML as network agents.
    agent_plan_map = load_context_variables_config(
        workflow_config.get("context_variables") or {},
    ).agents
    from ..contract_validation import validate_workflow_statusbar_contract
    from ..declarative.contracts import MiddlewareConfig

    statusbar_entries = MiddlewareConfig.model_validate(workflow_config.get("middleware") or {}).statusbar_middleware
    if statusbar_entries:
        validate_workflow_statusbar_contract(
            workflow_name=workflow_name, workflow_config=workflow_config,
            workflow_path=workflow_manager.resolve_workflow_path(workflow_name),
        )
    statusbar_views = {
        entry.agent: entry.variables for entry in statusbar_entries
    }

    agents: dict[str, Agent] = {}

    for agent_name, agent_config in agent_configs.items():
        # A2A remote agents
        a2a_spec = a2a_specs.get(agent_name)
        if a2a_spec is not None:
            try:
                remote = create_a2a_remote_agent(a2a_spec, context_variables=context_variables)
                remote._mozaiks_agent_kind = "a2a_remote"
                remote._mozaiks_pending_turn_replay = agent_config.get("pending_turn_replay", "allow")
                agents[agent_name] = remote
                continue
            except Exception as a2a_err:
                logger.error("[AGENTS] A2A agent '%s' failed: %s", agent_name, a2a_err)
                raise

        if reply_tool := agent_config.get("reply_tool"):
            from .reply_tool import create_reply_tool_agent

            functions = [_wrap_tool_with_context(fn, context_bridge) for fn in agent_tool_functions.get(agent_name, [])]
            agent = create_reply_tool_agent(agent_name, reply_tool, functions)
            agent._mozaiks_agent_kind = "local"
            agent._mozaiks_context_bridge = context_bridge
            agent._mozaiks_pending_turn_replay = agent_config.get("pending_turn_replay", "allow")
            agents[agent_name] = agent
            continue

        # Per-agent LLM config → AG2 ModelConfig
        try:
            from ..outputs.structured import get_llm_for_workflow as _get_structured_llm

            extra = llm_overrides or None
            _, llm_config_dict = await _get_structured_llm(
                workflow_name, "base", agent_name=agent_name, extra_config=extra,
            )
        except asyncio.CancelledError:
            from mozaiksai.core.adapters.llm_fallback import close_ag2_session_http_client

            for created_agent in agents.values():
                created_config = getattr(created_agent, "config", None)
                await close_ag2_session_http_client(getattr(created_config, "http_client", None))
            raise
        except Exception:
            llm_config_dict = base_llm_config

        try:
            if agent_name not in auto_tool_agent_names:
                llm_config_dict = prepare_llm_config_for_media(agent_config, llm_config_dict)
            model_config = llm_config_to_ag2_config(llm_config_dict)
        except Exception as cfg_err:
            logger.error("[AGENTS] Cannot build AG2 ModelConfig for '%s': %s", agent_name, cfg_err)
            raise

        # System prompt
        prompt_sections = agent_config.get("prompt_sections") or agent_config.get("prompt_sections_custom")
        if prompt_sections:
            system_message = _compose_prompt_sections(prompt_sections)
        else:
            system_message = agent_config.get("system_message", "You are a helpful AI assistant.")

        # Apply context exposures to the base prompt
        unprojected_system_message = system_message
        agent_plan = (agent_plan_map or {}).get(agent_name)
        agent_variables = list(getattr(agent_plan, "variables", []) or [])
        statusbar_variables = statusbar_views.get(agent_name, [])
        prompt_variables = [key for key in agent_variables if key not in statusbar_variables]

        if prompt_variables:
            system_message = _apply_context_exposures(
                system_message, [], context_dict, prompt_variables,
            )

        _log_existing_app_discovery_projection(
            agent_name=agent_name,
            agent_variables=agent_variables,
            context_dict=context_dict,
            system_message=system_message,
        )
        visible_context_keys = _safe_context_keys(context_dict)
        _conv_logger.info(
            "[%s] AGENT_CONTEXT_READY agent=%s context_keys=%s declared=%s "
            "prompt_chars=%s",
            workflow_name,
            agent_name,
            visible_context_keys,
            agent_variables,
            len(system_message),
            extra={
                "agent_transcript_scope": "summary",
                "workflow_name": workflow_name,
                "agent_name": agent_name,
                "context_key_count": len(visible_context_keys),
            },
        )

        # Full prompt transcripts are only written when their dedicated logger
        # has been explicitly enabled by the local operator.
        _conv_logger.info(
            "[%s] AGENT_SYSTEM_PROMPT agent=%s\n%s",
            workflow_name,
            agent_name,
            system_message,
            extra={
                "agent_transcript_scope": "full",
                "workflow_name": workflow_name,
                "agent_name": agent_name,
            },
        )

        # Tool binding (skip for auto_tool_call agents — they don't call tools directly)
        auto_tool_call_enabled = agent_name in auto_tool_agent_names
        structured_model_cls = structured_model_for_agent(structured_registry, agent_name)

        if auto_tool_call_enabled and structured_model_cls is None:
            raise ValueError(
                f"[AGENTS] Agent '{agent_name}' has auto_tool_call but no structured output model"
            )

        raw_tool_fns: list[Callable] = [] if auto_tool_call_enabled else agent_tool_functions.get(agent_name, [])

        # Inject SandboxShellTool when agent declares sandbox_shell: true.
        # SandboxShellTool is an AG2 Tool subclass and does not need context wrapping.
        shell_tools: list[Any] = []
        if not auto_tool_call_enabled and agent_config.get("sandbox_shell"):
            try:
                from ag2.tools.shell import SandboxShellTool
                shell_tools = [SandboxShellTool()]
                logger.debug("[AGENTS] SandboxShellTool attached to '%s'", agent_name)
            except Exception as shell_err:
                logger.warning(
                    "[AGENTS] sandbox_shell requested for '%s' but SandboxShellTool unavailable: %s",
                    agent_name,
                    shell_err,
                )

        native_web_search_supported = _supports_ag2_native_web_tool(
            "web_search", llm_config_dict, model_config,
        )
        native_web_fetch_supported = _supports_ag2_native_web_tool(
            "web_fetch", llm_config_dict, model_config,
        )

        # Inject AG2 built-in WebSearchTool when agent declares web_search: true.
        # These are provider-native hosted tools; skip them for providers such as
        # OpenAI Chat Completions that only accept function tools.
        web_tools: list[Any] = []
        if not auto_tool_call_enabled and agent_config.get("web_search") and native_web_search_supported:
            try:
                from ag2.tools import WebSearchTool
                web_tools.append(WebSearchTool())
                logger.debug("[AGENTS] WebSearchTool attached to '%s'", agent_name)
            except Exception as ws_err:
                logger.warning(
                    "[AGENTS] web_search requested for '%s' but WebSearchTool unavailable: %s",
                    agent_name,
                    ws_err,
                )
        elif not auto_tool_call_enabled and agent_config.get("web_search"):
            logger.warning(
                "[AGENTS] web_search requested for '%s' but skipped: hosted search is disabled or unsupported on this route",
                agent_name,
            )

        # Inject AG2 built-in WebFetchTool when agent declares web_fetch: true.
        # Allows agents to retrieve full page content from URLs discovered via search.
        if not auto_tool_call_enabled and agent_config.get("web_fetch") and native_web_fetch_supported:
            try:
                from ag2.tools import WebFetchTool
                web_tools.append(WebFetchTool())
                logger.debug("[AGENTS] WebFetchTool attached to '%s'", agent_name)
            except Exception as wf_err:
                logger.warning(
                    "[AGENTS] web_fetch requested for '%s' but WebFetchTool unavailable: %s",
                    agent_name,
                    wf_err,
                )
        elif not auto_tool_call_enabled and agent_config.get("web_fetch"):
            logger.warning(
                "[AGENTS] web_fetch requested for '%s' but skipped: the selected route "
                "has no provider-hosted fetch tool",
                agent_name,
            )

        # Inject DuckDuckSearchTool when agent declares duck_search: true.
        # No API key required — works with any model. Good fit for interview and
        # design agents that need quick market lookups, not deep research crawls.
        if not auto_tool_call_enabled and agent_config.get("duck_search"):
            try:
                from ag2.tools import DuckDuckSearchTool
                web_tools.append(DuckDuckSearchTool())
                logger.debug("[AGENTS] DuckDuckSearchTool attached to '%s'", agent_name)
            except Exception as dd_err:
                logger.warning(
                    "[AGENTS] duck_search requested for '%s' but DuckDuckSearchTool unavailable: %s",
                    agent_name,
                    dd_err,
                )

        image_generation_tools: list[Any] = []
        if not auto_tool_call_enabled:
            image_generation_tools = build_ag2_image_generation_tools(
                agent_config,
                llm_config_dict,
                logger=logger,
                agent_name=agent_name,
            )
            if image_generation_tools:
                logger.debug("[AGENTS] ImageGenerationTool attached to '%s'", agent_name)
        elif image_generation_enabled(agent_config):
            logger.warning(
                "[AGENTS] image_generation_enabled ignored for auto_tool_call agent '%s'",
                agent_name,
            )

        # Wrap tools to inject context_variables
        wrapped_tools: list[Any] = [
            _wrap_tool_with_context(fn, context_bridge) for fn in raw_tool_fns
        ] + shell_tools + web_tools + image_generation_tools

        # Load workflow-local AG2 1.0 prompt middleware declarations.
        prompt_middleware_functions: list[Callable] = []
        try:
            from ..execution.middleware import _resolve_import, load_prompt_middleware_entries
            workflow_path = workflow_manager.resolve_workflow_path(workflow_name)
            if workflow_path is not None:
                for entry in load_prompt_middleware_entries(workflow_name, base_path=str(workflow_path.parent)):
                    if (
                        isinstance(entry, dict)
                        and entry.get("agent") in (agent_name, "all")
                    ):
                        fn, qual = _resolve_import(workflow_name, entry.get("filename"), entry["function"], workflow_path)
                        if fn:
                            prompt_middleware_functions.append(fn)
                            logger.debug(
                                "[AGENTS] Loaded prompt middleware %s for %s",
                                qual,
                                agent_name,
                            )
        except Exception as middleware_err:
            logger.debug("[AGENTS] Prompt middleware pre-load failed for '%s': %s", agent_name, middleware_err)

        _cfg_entry = ((llm_config_dict or {}).get("config_list") or [{}])[0]
        _api_type = str(_cfg_entry.get("api_type") or "openai").lower()
        # An agent declares the providers whose native compiler rejects its schema;
        # both its own turns and its task-batch workers use the same transport.
        _schema_mode = (
            "prompted" if _api_type in (agent_config.get("prompted_schema_providers") or [])
            else resolve_structured_output_mode(llm_config_dict)
        )
        # Keep only schema transport settings on the worker, never its credential-bearing config.
        prepare_response_schema = partial(
            _prepare_response_schema_for_agent,
            workflow_name=workflow_name,
            agent_name=agent_name,
            llm_config_dict={
                "structured_output_mode": _schema_mode,
                "config_list": [{"api_type": _cfg_entry.get("api_type")}],
            },
        )
        beta_response_schema = prepare_response_schema(
            agent_config=agent_config,
            structured_model_cls=structured_model_cls,
        )

        middleware = []
        observers = []
        telemetry_enabled = False
        try:
            from mozaiksai.core.observability import build_ag2_telemetry_middleware

            telemetry_middleware = build_ag2_telemetry_middleware(
                agent_name=agent_name,
                workflow_name=workflow_name,
                context_variables=context_bridge,
                provider_name=(_cfg_entry.get("api_type") or "openai"),
                model_name=str(_cfg_entry.get("model") or "").strip() or None,
            )
            if telemetry_middleware is not None:
                middleware.append(telemetry_middleware)
                telemetry_enabled = True
        except Exception as telemetry_err:
            logger.debug("[AGENTS] AG2 telemetry middleware skipped for '%s': %s", agent_name, telemetry_err)

        # Placed inside RetryMiddleware below, so every AG2 attempt, a retry
        # included, passes the wallet preflight first. An SDK's own retries
        # (max_retries) run inside one checked attempt.
        usage_middleware = None
        try:
            from mozaiksai.core.observability import build_ag2_usage_middleware

            usage_middleware = build_ag2_usage_middleware(
                agent_name=agent_name,
                workflow_name=workflow_name,
                context_variables=context_bridge,
                model_name=str(_cfg_entry.get("model") or "").strip() or None,
            )
        except Exception as usage_err:
            logger.debug("[AGENTS] AG2 usage middleware skipped for '%s': %s", agent_name, usage_err)

        if not auto_tool_call_enabled and image_generation_enabled(agent_config):
            try:
                raw_media_config = agent_config.get("image_generation") if isinstance(agent_config, Mapping) else None
                media_generation_params = dict(raw_media_config) if isinstance(raw_media_config, Mapping) else {}
                media_emit_ui = media_generation_params.pop("emit_ui", True)
                media_promotion_targets = media_generation_params.get("promotion_targets")
                middleware.append(
                    build_ag2_media_harvest_middleware(
                        agent_name=agent_name,
                        workflow_name=workflow_name,
                        context_variables=context_bridge,
                        generation_params=media_generation_params,
                        promotion_targets=media_promotion_targets if isinstance(media_promotion_targets, list) else None,
                        emit_ui=media_emit_ui,
                    )
                )
            except Exception as media_err:
                logger.debug("[AGENTS] AG2 media harvest middleware skipped for '%s': %s", agent_name, media_err)

        try:
            from mozaiksai.core.observability import build_ag2_metrics_middleware

            metrics_middleware = build_ag2_metrics_middleware()
            if metrics_middleware is not None:
                middleware.append(metrics_middleware)
        except Exception as metrics_err:
            logger.debug("[AGENTS] AG2 metrics middleware skipped for '%s': %s", agent_name, metrics_err)

        try:
            from mozaiksai.core.observability import build_ag2_token_watchdog_observers

            observers.extend(
                build_ag2_token_watchdog_observers(
                    agent_name=agent_name,
                    workflow_name=workflow_name,
                    context_variables=context_bridge,
                )
            )
        except Exception as watchdog_err:
            logger.debug("[AGENTS] AG2 token watchdog observers skipped for '%s': %s", agent_name, watchdog_err)

        if prompt_middleware_functions or prompt_variables:
            from ..execution.middleware import build_prompt_middleware

            middleware.append(
                build_prompt_middleware(
                    middleware_functions=prompt_middleware_functions,
                    agent_name=agent_name,
                    base_system_message=unprojected_system_message,
                    context_bridge=context_bridge,
                    context_exposures=[],
                    context_variables=prompt_variables,
                )
            )

        # RetryMiddleware covers provider/network exceptions raised during the
        # AG2 LLM call of every agent, with or without a response_schema.
        # Schema correction is owned by AG2 AgentReply.content().
        middleware.append(RetryMiddleware(max_retries=2))
        if usage_middleware is not None:
            middleware.append(usage_middleware)

        if statusbar_variables:
            from ..execution.middleware import build_statusbar_middleware

            # Inside retry: every provider attempt sees the current bridge state.
            middleware.append(build_statusbar_middleware(
                context_bridge=context_bridge, variables=statusbar_variables,
            ))

        # Preflight and prompt projection run before UI activity, and every
        # actual model call (including a retry) gets a fresh signal.
        from ..execution.middleware import build_activity_middleware

        middleware.append(build_activity_middleware(context_bridge=context_bridge))

        # Innermost, next to the provider client, so every exception it sees is
        # the provider's own: a refusal of the account or model becomes
        # ModelProviderRefused, which task batches do not retry, and the
        # operator is told which provider and model refused.
        from mozaiksai.core.adapters.provider_refusal import build_provider_refusal_middleware

        middleware.append(build_provider_refusal_middleware(
            provider=_api_type,
            model=str(_cfg_entry.get("model") or "").strip() or None,
            agent_name=agent_name,
            workflow_name=workflow_name,
            context_variables=context_bridge,
        ))

        # Create beta Agent
        agent = Agent(
            agent_name,
            prompt=system_message,
            config=model_config,
            tools=tuple(wrapped_tools),
            response_schema=beta_response_schema,
            middleware=middleware,
            observers=observers,
        )

        # AG2-WP-007: the same contract-bound agent without tools. A structured reply
        # that fails validation is corrected by this twin, so a correction can never
        # be offered, let alone run, a tool: provider-executed built-ins (MCP, shell,
        # image generation) would bypass any execution middleware.
        if structured_model_cls is not None:
            agent._mozaiks_correction_agent = Agent(
                agent_name,
                prompt=system_message,
                config=model_config,
                response_schema=beta_response_schema,
                middleware=middleware,
                observers=observers,
            )

        # Store Mozaiks metadata
        if prompt_sections and isinstance(prompt_sections, Sequence):
            agent._mozaiks_prompt_sections = prompt_sections
        agent._mozaiks_base_system_message = system_message
        agent._mozaiks_prompt_middleware = prompt_middleware_functions
        agent._mozaiks_ag2_telemetry_enabled = telemetry_enabled
        agent._mozaiks_ag2_token_watchdog_enabled = bool(observers)
        agent._mozaiks_agent_kind = "local"
        agent._mozaiks_prepare_response_schema = partial(
            prepare_response_schema, agent_config={"structured_outputs_required": True},
        )
        agent._mozaiks_context_bridge = context_bridge
        agent._mozaiks_tool_outcome = tool_outcomes.get(agent_name)
        agent._mozaiks_pending_turn_replay = agent_config.get("pending_turn_replay", "allow")

        if structured_model_cls is not None:
            model_name = getattr(structured_model_cls, "__name__", None)
            if model_name:
                agent._mozaiks_structured_model_name = model_name
            agent._mozaiks_structured_model_cls = structured_model_cls

        agents[agent_name] = agent

    duration = perf_counter() - start_time
    logger.debug("[AGENTS] Created %d AG2 agents for '%s' in %.2fs", len(agents), workflow_name, duration)

    return agents


__all__ = [
    "create_agents",
    "ContextVariablesBridge",
    "llm_config_to_ag2_config",
]
