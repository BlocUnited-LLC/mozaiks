"""ModuleExecutor — dispatches module action requests to loaded module handlers.

Implements the Executor protocol defined in executor_registry.py.

Request flow:
    1. Caller builds a ModuleRequest(module="contacts", action="list", params={...}, ctx=...)
    2. ModuleExecutor.execute() resolves the module by name from the registry
    3. ModuleExecutor maps the public action id to module.yaml actions[].handler_method
    4. ModuleExecutor calls handler.{handler_method}(ctx, **params)
    5. Returns ModuleResult(success=True, data=result)

Module handlers are plain Python classes. Public action ids are declared in
module.yaml; handler method names are explicit so the public API can remain
stable while implementation method names stay Pythonic.

Example handler:
    class ContactsModule:
        async def list_contacts(self, ctx: ModuleContext, *, limit: int = 20) -> list:
            ...
        async def create_contact(self, ctx: ModuleContext, *, name: str, email: str) -> dict:
            ...

Module handlers must NOT import from mozaiksai.core.workflow or any AI layer.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

from logs.logging_config import get_workflow_logger
from mozaiksai.core.audit.audit_logger import AuditLogger, get_audit_logger
from mozaiksai.core.ports.entitlement import (
    EntitlementPort,
    EntitlementResult,
    NoOpEntitlementAdapter,
)
from mozaiksai.core.runtime.app.entitlements import ConfiguredEntitlementAdapter
from mozaiksai.core.runtime.app.module_loader import (
    ModuleReaction,
    SettingDef,
    validate_action_timeout,
)
from mozaiksai.core.runtime.composition.bson_safe import (
    ModuleResultNormalizationError,
    json_safe_bson,
)
from mozaiksai.core.runtime.composition.executor_registry import ExecutorType
from mozaiksai.core.runtime.composition.module_authority import (
    ModuleDispatchAudit,
    ModuleDispatchAuthority,
    ModuleDispatchProvenance,
    ModuleEntitlementCheck,
    ModuleExecutionPolicyInput,
    ModulePermissionCheck,
    workflow_user_authority,
)
from mozaiksai.core.runtime.composition.module_context import ModuleContext
from mozaiksai.core.runtime.composition.module_event_contract import (
    build_module_event_envelope,
    module_event_id,
    module_event_rejection,
)
from mozaiksai.core.runtime.composition.module_event_provenance import ModuleEventRejection
from mozaiksai.core.runtime.composition.platform_hooks import (
    PlatformHookRegistry,
    get_platform_hooks,
)
from mozaiksai.core.runtime.composition.schema_validation import validate_json_schema
from mozaiksai.core.runtime.composition.workflow_result import (
    WorkflowResultActionContext,
    WorkflowResultGrant,
    bind_result_event,
)
from mozaiksai.core.runtime.composition.workflow_trigger_guard import (
    WORKFLOW_TRIGGER_TRACE_KEY,
)
from mozaiksai.core.runtime.persistence import (
    MongoPersistenceContext,
    PersistencePrincipal,
    PlatformModuleDeclarations,
)
from mozaiksai.core.runtime.persistence.collection_writes import (
    EXPECTED_UPDATED_AT,
    RecordConflictError,
    RecordVersion,
    record_version_candidate,
)
from mozaiksai.core.runtime.persistence.intent_loader import iter_data_contract_collections
from mozaiksai.core.runtime.persistence.request_scope import (
    bind_persistence_principal,
    current_persistence_principal,
)

if TYPE_CHECKING:
    from mozaiksai.core.events.unified_event_dispatcher import EventDispatchOutcome

logger = get_workflow_logger("module_executor")

# Strong references to in-flight audit emissions: the event loop holds only
# weak references to tasks, so a fire-and-forget audit could be collected
# before it runs.
_PENDING_AUDIT_TASKS: set[asyncio.Task] = set()

# Timeout for async module action dispatch (default 30 s, 0 = disabled).
# Prevents a misbehaving module from blocking platform request handling indefinitely.
# Sync actions are not timed out here (they block the event loop anyway and should
# use threading if they perform I/O).
def _action_timeout() -> float | None:
    raw = os.getenv("MODULE_ACTION_TIMEOUT_SECONDS", "30").strip()
    try:
        v = float(raw)
        return v if v > 0 else None
    except (ValueError, AttributeError):
        return 30.0

# Maximum serialized byte size for module action params (default 512 KB).
# Prevents memory exhaustion from unexpectedly large payloads sent through
# module action dispatch. Override via MODULE_PARAMS_MAX_BYTES env var.
def _params_max_bytes() -> int:
    raw = os.getenv("MODULE_PARAMS_MAX_BYTES", "")
    try:
        v = int(raw.strip())
        return v if v > 0 else 512 * 1024
    except (ValueError, AttributeError):
        return 512 * 1024

# Maximum serialized byte size for a module action response (default 2 MB).
# Oversized responses are logged and replaced with an error result so callers
# don't buffer unbounded data in platform routes or WebSocket payloads.
def _response_max_bytes() -> int:
    raw = os.getenv("MODULE_RESPONSE_MAX_BYTES", "")
    try:
        v = int(raw.strip())
        return v if v > 0 else 2 * 1024 * 1024
    except (ValueError, AttributeError):
        return 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# Request / Result types
# ---------------------------------------------------------------------------

@dataclass
class ModuleRequest:
    """A request to execute a module action.

    Fields:
        module:         Name of the module to invoke, e.g. "contacts"
        action:         Action method name on the handler, e.g. "list", "create"
        params:         Keyword arguments forwarded to the action method
        app_id:         Required — scope for multi-tenancy
        user_id:        Optional authenticated user
        tenant_id:      Optional tenant override
        workspace_id:   Optional workspace/team scope under the tenant
        auth_token:     Optional JWT forwarded to external API calls
        correlation_id: Optional tracing ID
    """
    module: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)

    # Identity (injected by runtime before dispatch)
    app_id: str = ""
    user_id: str | None = None
    tenant_id: str | None = None
    workspace_id: str | None = None
    auth_token: str | None = None
    correlation_id: str | None = None

    # Explicit framework dispatch authority. Required: every caller must state
    # who is dispatching and whether the action's declared permissions and
    # entitlement gate are enforced. Trusted bypass is a property of the
    # authority's construction, never of a missing principal or empty list.
    authority: ModuleDispatchAuthority = field(kw_only=True)
    provenance: ModuleDispatchProvenance | None = None
    # Trusted ownership identity is never inferred from requested dispatch
    # metadata, action inputs, roles, or permission bypass authority. It also
    # keys enforce-mode entitlement lookups; the scope fields above do not.
    persistence_principal: PersistencePrincipal | None = None


@dataclass
class ModuleResult:
    """Result of a module action execution.

    ``rejected_events`` names the events the action emitted that were not
    dispatched because they failed their declared contract. They never change
    ``success``: an action whose handler completed has committed its writes.

    ``error`` is safe to log and to show. ``caller_reason`` is set only when
    the module refused the caller's input with a ``ModuleInputValidationError``
    message: it is the module's own reason, for the caller who sent that
    input, and is never logged or audited. Surfaces that answer the caller
    show it in place of ``error``.
    """
    success: bool
    data: Any = None
    error: str | None = None
    error_code: str | None = None
    rejected_events: tuple[ModuleEventRejection, ...] = ()
    caller_reason: str | None = None
    capability_id: str | None = None


# ---------------------------------------------------------------------------
# Schema validation helper
# ---------------------------------------------------------------------------

_AUDIT_ACTION_MAX_LENGTH = 64
_AUDIT_ACTION_SAFE_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def _bounded_for_audit(value: Any, *, max_length: int = _AUDIT_ACTION_MAX_LENGTH) -> str:
    """Bound and sanitize an undeclared identifier for logs and audit.

    Undeclared action ids are attacker-influenced strings, and undeclared
    event types are whatever handler code passed; they are reduced to a
    bounded, safe character set before entering log lines, audit records,
    results, or error messages.
    """
    text = str(value or "")
    sanitized = _AUDIT_ACTION_SAFE_RE.sub("?", text)
    if len(sanitized) > max_length:
        return sanitized[:max_length] + "..."
    return sanitized


def _validate_schema(value: Any, schema: dict[str, Any] | bool | None) -> str | None:
    """Validate *value* against a JSON Schema dict.

    Returns None on success or a short error string on failure.
    ``None`` means no schema was supplied. Every explicit schema is checked,
    including the universal empty object and boolean Draft 7 schemas.
    """
    if schema is None:
        return None
    diagnostic = validate_json_schema(value, schema)
    return diagnostic.message if diagnostic is not None else None


class ModuleInputValidationError(ValueError):
    """Expected service-level input rejection before persistence or side effects.

    Raised with one plain string, that string is the reason the caller is
    given (``INVALID_PARAMS``, HTTP 400), so write it for the person who sent
    the input, about that input. It must not carry another record's data,
    internal identifiers, or secrets. Any other shape gives the caller only
    the generic message.
    """


_INPUT_REASON_MAX_LENGTH = 300
# BaseException's own descriptor for the stored constructor arguments, which a
# subclass cannot redefine.
_STORED_EXCEPTION_ARGS: Any = vars(BaseException)["args"]


def _input_rejection_reason(exc: ModuleInputValidationError) -> str | None:
    """The module's own reason for refusing its input, or None.

    Only a single plain ``str`` argument counts, read from the exception's
    stored arguments: ``str(exc)``, a subclass's ``__str__`` or ``args``
    property, and non-string arguments are never consulted, so no formatting
    code runs and nothing but the module's literal message can surface (Codex
    review of #1222). Control and format characters become spaces, whitespace
    runs collapse, and the text is bounded.
    """
    args = _STORED_EXCEPTION_ARGS.__get__(exc, type(exc))
    if len(args) != 1 or type(args[0]) is not str:
        return None
    text = "".join(" " if unicodedata.category(char).startswith("C") else char for char in args[0])
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > _INPUT_REASON_MAX_LENGTH:
        return text[: _INPUT_REASON_MAX_LENGTH - 3] + "..."
    return text


class ModuleRecordNotFoundError(LookupError):
    """A requested record is absent from the caller's authorized scope."""


class ModuleDependencyUnavailableError(RuntimeError):
    """A required service is unconfigured or its configuration cannot be read."""


# ---------------------------------------------------------------------------
# ModuleExecutor
# ---------------------------------------------------------------------------

class ModuleExecutor:
    """Dispatches ModuleRequests to registered module handler instances.

    Implements the Executor protocol so it can be registered in ExecutorRegistry.

    Usage (in mozaiksai.hosts.platform / AppLoader wiring):
        executor = ModuleExecutor()
        executor.register("contacts", ContactsModule())
        executor.register("tasks", TasksModule())

        registry = ExecutorRegistry()
        registry.register(executor)
    """

    executor_type: ExecutorType = ExecutorType.MODULE

    def __init__(
        self,
        *,
        event_emitter: Callable[[str, dict[str, Any]], Awaitable[Any] | Any] | None = None,
        entitlement_checker: EntitlementPort | None = None,
        data_contract: dict[str, Any] | None = None,
        platform_modules: PlatformModuleDeclarations | None = None,
        platform_hooks: PlatformHookRegistry | None = None,
        audit_logger: AuditLogger | None = None,
        persistence_database: str | None = None,
        persistence_client: Any | None = None,
    ) -> None:
        """Create an executor.

        ``platform_hooks``, ``audit_logger`` and the persistence database and
        client default to the process-wide host collaborators. A host that
        composes a second app inside its own process (the AppGenerator runtime
        smoke) passes its own so that app's dispatch never reaches the host's
        policy hooks, audit log or database.

        ``platform_modules`` holds the collection declarations of the platform
        modules a host mounted into this workspace. Each dispatch's persistence
        is then bound to the dispatching module's own allow-list.
        """
        self._modules: dict[str, Any] = {}
        self._action_methods: dict[str, dict[str, str]] = {}
        self._settings: dict[str, list[SettingDef]] = {}
        self._action_permissions: dict[str, dict[str, list[str]]] = {}
        self._action_schemas: dict[str, dict[str, dict[str, Any]]] = {}
        self._action_entitlements: dict[str, dict[str, str | None]] = {}
        self._action_timeouts: dict[str, dict[str, int | None]] = {}
        self._action_emits: dict[str, dict[str, list[str]]] = {}
        self._event_payload_schemas: dict[str, dict[str, dict[str, Any]]] = {}
        self._result_reactions: dict[str, dict[str, tuple[ModuleReaction, str]]] = {}
        self._result_record_keys: dict[str, dict[str, str]] = {}
        self._event_emitter = event_emitter
        self._data_contract = data_contract
        self._platform_modules = platform_modules
        # When None, use the no-op adapter — grants everything without a DB check.
        self._entitlement_checker: EntitlementPort = entitlement_checker or NoOpEntitlementAdapter()
        self._platform_hooks = platform_hooks
        self._audit_logger = audit_logger
        self._persistence_database = persistence_database
        self._persistence_client = persistence_client
        # Rejected emitted events per "module.action", reported by health().
        self._rejected_event_counts: Counter[str] = Counter()

    def _hooks(self) -> PlatformHookRegistry:
        return self._platform_hooks if self._platform_hooks is not None else get_platform_hooks()

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register_loaded_module(self, loaded_module: Any) -> None:
        """Register one AppLoader module with every contract map its manifest declares."""
        self.register(
            loaded_module.name,
            loaded_module.handler,
            action_method_map=loaded_module.action_method_map,
            settings=(
                loaded_module.manifests.settings.settings
                if loaded_module.manifests.settings is not None
                else None
            ),
            action_permissions=loaded_module.action_permissions_map,
            action_schemas=loaded_module.action_schemas_map,
            action_entitlements=loaded_module.action_entitlement_map,
            action_timeouts=loaded_module.action_timeout_map,
            action_emits=loaded_module.action_emits_map,
            event_payload_schemas=loaded_module.event_payload_schemas_map,
        )
        reactions = getattr(loaded_module.manifests, "reactions", None)
        for reaction in reactions.reactions if reactions is not None else ():
            declaration = reaction.target.result_write
            if declaration is None:
                continue
            workflow = next(
                cap.target for cap in loaded_module.definition.capabilities
                if cap.kind == "workflow" and cap.capability_id == reaction.target.capability_id
            )
            self._result_reactions[loaded_module.name][reaction.id] = (reaction, workflow)
            self._result_record_keys[loaded_module.name][declaration.source_action] = declaration.record_key

    def register(
        self,
        name: str,
        handler: Any,
        *,
        action_method_map: dict[str, str] | None = None,
        settings: list[SettingDef] | None = None,
        action_permissions: dict[str, list[str]] | None = None,
        action_schemas: dict[str, dict[str, Any]] | None = None,
        action_entitlements: dict[str, str | None] | None = None,
        action_timeouts: dict[str, int | None] | None = None,
        action_emits: dict[str, list[str]] | None = None,
        event_payload_schemas: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Register a module handler instance under a name.

        Args:
            name:                Module name as declared in module.yaml and ModuleRequest.module
            handler:             Instantiated module handler object
            action_method_map:   Maps public action id -> handler method name.
                                 This map is the sole action dispatch authority:
                                 action ids absent from it fail closed with
                                 ACTION_NOT_FOUND, regardless of which Python
                                 methods exist on the handler. Registering with
                                 an empty/absent map yields a module with no
                                 dispatchable actions.
            settings:            Setting definitions from settings.yaml (list of setting dicts).
                                 Injected into ModuleContext.settings on every action call.
            action_permissions:  Maps action id -> list of required permission ids.
                                 Enforced against ModuleRequest.authority.permissions
                                 for every enforce-mode dispatch.
            action_schemas:      Maps action id -> {input: JSON Schema, output: JSON Schema}.
                                 Input validated before dispatch; output validated after (warn only).
            action_entitlements: Maps action id -> capability_id (or None).
                                 When a capability_id is set, the executor calls
                                 EntitlementPort.check() before dispatch and returns
                                 ENTITLEMENT_REQUIRED on denial.
            action_emits:        Maps action id -> event types declared in module.yaml.
                                 An action listed here that emits any other event has
                                 it rejected, not dispatched; an action absent from the
                                 map is not checked for undeclared events.
            action_timeouts:     Maps action id -> async timeout seconds (integer 1..3600).
                                 None/omitted inherits MODULE_ACTION_TIMEOUT_SECONDS.
                                 This is server registration metadata, never request input.
            event_payload_schemas: Maps event type -> payload_schema from contracts/events.yaml.
                                 A payload that fails it is rejected, not dispatched.
        """
        timeouts = {action: validate_action_timeout(value) for action, value in (action_timeouts or {}).items()}
        if timeouts.keys() - (action_method_map or {}).keys():
            raise ValueError("Action timeouts must reference declared actions")
        self._modules[name] = handler
        self._result_reactions[name] = {}
        self._result_record_keys[name] = {}
        self._action_methods[name] = dict(action_method_map or {})
        self._settings[name] = list(settings or [])
        self._action_permissions[name] = dict(action_permissions or {})
        self._action_schemas[name] = dict(action_schemas or {})
        self._action_entitlements[name] = dict(action_entitlements or {})
        self._action_timeouts[name] = timeouts
        self._action_emits[name] = {k: list(v) for k, v in (action_emits or {}).items()}
        self._event_payload_schemas[name] = dict(event_payload_schemas or {})
        logger.info("MODULE_REGISTERED: %s (%s)", name, type(handler).__name__)

    def registered_modules(self) -> list[str]:
        return list(self._modules.keys())

    def setting_defs(self, module: str) -> list[SettingDef]:
        """Return the declared setting definitions for a module (empty list if none)."""
        return self._settings.get(module) or []

    def resolve_settings(self, module: str) -> dict[str, Any]:
        """Resolve settings to a concrete value dict for use in ModuleContext.

        Each setting resolves to its declared ``default`` from settings.yaml;
        nothing overrides those defaults at runtime.

        Returns an empty dict when the module declares no settings.
        """
        defs = self._settings.get(module) or []
        return {d.id: d.default for d in defs}

    # ------------------------------------------------------------------
    # Executor protocol
    # ------------------------------------------------------------------

    async def execute(self, request: ModuleRequest, context: ModuleContext | None = None) -> ModuleResult:
        """Dispatch a ModuleRequest to the appropriate handler action.

        Builds a ModuleContext from the request if one is not supplied. In
        that context, an event the handler emits that fails its declared
        contract is not dispatched and does not fail the action: the handler's
        writes may already be committed, so its outcome stands, and ctx.emit
        and the result name the rejected event. A supplied context keeps its
        own emitter, so its events are neither checked nor named.
        """
        rejected_events: list[ModuleEventRejection] = []
        result = await self._dispatch(request, context, rejected_events)
        if rejected_events:
            result = replace(result, rejected_events=tuple(rejected_events))
        return result

    async def check_access(
        self, request: ModuleRequest, *, expected_capability: str | None = None,
    ) -> ModuleResult:
        """Check access only. An exact paid preview must never enter dispatch or touch descriptors."""
        if expected_capability is None:
            return await self._dispatch(request, None, [], access_only=True)

        handler = self._modules.get(request.module)
        method = self._action_methods.get(request.module, {}).get(request.action)
        if (
            not expected_capability or request.authority.permission_mode != "enforce"
            or handler is None or not method
            or not self._build_permission_check(request, request.authority).allowed
            or not callable(inspect.getattr_static(handler, method, None))
        ):
            return ModuleResult(success=False, error_code="PERMISSION_DENIED")
        schemas = self._action_schemas.get(request.module, {}).get(request.action, {})
        if _validate_schema(request.params, schemas.get("input")) is not None:
            return ModuleResult(success=False, error_code="INVALID_PARAMS")
        gate = await self._action_gate(request)
        if gate is None or gate[0] != expected_capability or gate[1].reason == "not_configured":
            return ModuleResult(success=False, error_code="ENTITLEMENT_UNAVAILABLE")
        if not gate[1].granted:
            return ModuleResult(success=False, error_code="ENTITLEMENT_REQUIRED")
        return ModuleResult(success=True, capability_id=gate[0])

    async def _action_gate(self, request: ModuleRequest) -> tuple[str, EntitlementResult] | None:
        # A previously shared action can become paid without a manifest change.
        capability_id = self._action_entitlements.get(request.module, {}).get(request.action)
        if capability_id is None and isinstance(self._entitlement_checker, ConfiguredEntitlementAdapter):
            capability_id = self._entitlement_checker.feature_for_action(request.module, request.action)
        if not capability_id:
            return None
        identity = request.persistence_principal
        return capability_id, await self._entitlement_checker.check(
            capability_id,
            app_id=request.app_id,
            user_id=identity.user_id if identity else None,
            tenant_id=identity.tenant_id if identity else None,
            workspace_id=identity.workspace_id if identity else None,
        )

    async def _dispatch(
        self,
        request: ModuleRequest,
        context: ModuleContext | None,
        rejected_events: list[ModuleEventRejection],
        *,
        access_only: bool = False,
    ) -> ModuleResult:
        # The token guard loads runtime app contracts. Importing it while this
        # module is initialized creates a cycle when a consumer imports the
        # wallet directly before any runtime module.
        from mozaiksai.core.tokens.guard import TokenUsageDenied

        dispatch_authority = request.authority
        dispatch_provenance = request.provenance or ModuleDispatchProvenance(
            correlation_id=request.correlation_id,
        )
        permission_check = self._build_permission_check(request, dispatch_authority)
        entitlement_check = ModuleEntitlementCheck(checked=False, status="skipped")
        dispatch_audit = self._build_dispatch_audit(
            request,
            dispatch_authority,
            dispatch_provenance,
            permission_check,
            entitlement_check,
            outcome="allowed",
        )
        handler = self._modules.get(request.module)
        if handler is None:
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="denied", reason="module not found"),
                error="MODULE_NOT_FOUND",
            )
            return ModuleResult(
                success=False,
                error=f"Module not found: {request.module!r}",
                error_code="MODULE_NOT_FOUND",
            )

        # Declared-action authority boundary: only action ids explicitly
        # declared in the module's contract (module.yaml actions[]) resolve to
        # a handler method. An undeclared action id fails closed WITHOUT
        # touching the handler object at all — no getattr/hasattr, because
        # Python attribute lookup can execute properties, descriptors, and
        # custom __getattr__ before the request is denied. The denial is
        # identical whether or not a same-named Python attribute exists, and
        # the denied audit is built only from safe, already-known facts.
        handler_method = self._action_methods.get(request.module, {}).get(request.action)
        if handler_method is None:
            safe_action = _bounded_for_audit(request.action)
            logger.warning(
                "MODULE_ACTION_UNDECLARED: module=%s action=%s is not declared in "
                "the module's action contract; refusing dispatch (user=%s)",
                request.module,
                safe_action,
                request.user_id,
            )
            await self._finalize_dispatch_audit(
                replace(
                    dispatch_audit,
                    action=safe_action,
                    outcome="denied",
                    reason="undeclared action",
                ),
                error="ACTION_NOT_FOUND",
            )
            return ModuleResult(
                success=False,
                error=f"Action {safe_action!r} not found on module {request.module!r}",
                error_code="ACTION_NOT_FOUND",
            )
        action_fn = getattr(handler, handler_method, None)
        if action_fn is None or not callable(action_fn):
            logger.error(
                "MODULE_ACTION_HANDLER_MISSING: module=%s action=%s declared "
                "handler_method=%s is absent or not callable on %s",
                request.module,
                request.action,
                handler_method,
                type(handler).__name__,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="declared handler missing"),
                error="ACTION_NOT_FOUND",
            )
            return ModuleResult(
                success=False,
                error=f"Action {request.action!r} not found on module {request.module!r}",
                error_code="ACTION_NOT_FOUND",
            )

        if not permission_check.allowed:
            logger.warning(
                "MODULE_PERMISSION_DENIED: module=%s action=%s missing=%s user=%s",
                request.module,
                request.action,
                list(permission_check.missing_permissions),
                request.user_id,
            )
            denied_audit = replace(
                dispatch_audit,
                outcome="denied",
                reason="permission denied",
                permission_check=permission_check,
            )
            await self._finalize_dispatch_audit(denied_audit, error="PERMISSION_DENIED")
            return ModuleResult(
                success=False,
                error=(
                    f"Permission denied for {request.module}.{request.action}: "
                    f"missing {list(permission_check.missing_permissions)}"
                ),
                error_code="PERMISSION_DENIED",
            )

        # An explicit gate takes priority. Generated features that started out
        # shared can move between plans without rewriting their manifest.
        # Enforce-mode dispatch always runs it; trusted_bypass authorities
        # (closed server-owned kinds only) skip both checks. The plan lookup
        # is keyed only by the verified identity: requested user, tenant and
        # workspace scope never select a plan, and a dispatch without a
        # verified identity holds only what the app grants everyone.
        if dispatch_authority.permission_mode == "enforce":
            gate = await self._action_gate(request)
            if gate is not None:
                capability_id, ent_result = gate
                entitlement_check = ModuleEntitlementCheck(
                    checked=True,
                    status="granted" if ent_result.granted else "denied",
                    capability_id=capability_id,
                    reason=ent_result.reason,
                )
                if not ent_result.granted:
                    logger.warning(
                        "MODULE_ENTITLEMENT_DENIED: module=%s action=%s capability=%s reason=%s user=%s",
                        request.module, request.action, capability_id, ent_result.reason, request.user_id)
                    denied_audit = replace(
                        dispatch_audit,
                        outcome="denied",
                        reason="entitlement required",
                        entitlement_check=entitlement_check,
                    )
                    if ent_result.reason in {"catalog_unavailable", "error"}:
                        await self._finalize_dispatch_audit(denied_audit, error="ENTITLEMENT_UNAVAILABLE")
                        return ModuleResult(success=False, error="Could not verify access.", error_code="ENTITLEMENT_UNAVAILABLE")
                    await self._finalize_dispatch_audit(denied_audit, error="ENTITLEMENT_REQUIRED")
                    return ModuleResult(
                        success=False,
                        error=f"Entitlement required for {request.module}.{request.action}: {capability_id}",
                        error_code="ENTITLEMENT_REQUIRED",
                        capability_id=capability_id,
                    )
            else:
                entitlement_check = ModuleEntitlementCheck(checked=False, status="not_applicable")
        else:
            entitlement_check = ModuleEntitlementCheck(checked=False, status="skipped")

        if access_only:
            return ModuleResult(success=True, capability_id=entitlement_check.capability_id)

        dispatch_audit = replace(
            dispatch_audit,
            permission_check=permission_check,
            entitlement_check=entitlement_check,
        )
        policy_input = ModuleExecutionPolicyInput(
            request=request,
            authority=dispatch_authority,
            provenance=dispatch_provenance,
            permission_check=permission_check,
            entitlement_check=entitlement_check,
        )
        policy_decision = await self._hooks().call_before_module_execution(policy_input)
        if not policy_decision.allowed:
            reason = policy_decision.reason or "module execution denied by application policy"
            denied_audit = replace(
                dispatch_audit,
                outcome="denied",
                reason=reason,
                # Merge, never replace: the provenance tags (dispatch surface,
                # params digest) must survive policy denial; policy tags win
                # on key collision.
                audit_tags={
                    **dict(dispatch_audit.audit_tags),
                    **dict(policy_decision.audit_tags),
                },
            )
            await self._finalize_dispatch_audit(denied_audit, error="MODULE_POLICY_DENIED")
            return ModuleResult(
                success=False,
                error=reason,
                error_code="PERMISSION_DENIED",
            )

        # Input schema validation — applied before dispatch when a schema is declared.
        schemas = self._action_schemas.get(request.module, {}).get(request.action, {})
        input_schema = schemas.get("input") if schemas else None
        output_schema = schemas.get("output") if schemas else None
        if input_schema is not None:
            input_error = _validate_schema(request.params, input_schema)
            if input_error:
                logger.warning(
                    "MODULE_INPUT_INVALID: module=%s action=%s error=%s",
                    request.module, request.action, input_error)
                await self._finalize_dispatch_audit(
                    replace(dispatch_audit, outcome="failed", reason="INVALID_PARAMS"),
                    error="INVALID_PARAMS",
                )
                return ModuleResult(
                    success=False,
                    error=f"Input validation failed for {request.module}.{request.action}: {input_error}",
                    error_code="INVALID_PARAMS",
                )

        # Input size gate — reject payloads that would exhaust memory on dispatch.
        if request.params:
            try:
                params_size = len(json.dumps(request.params, default=str))
            except Exception:
                params_size = 0
            max_params = _params_max_bytes()
            if params_size > max_params:
                logger.warning(
                    "MODULE_PARAMS_TOO_LARGE: module=%s action=%s size=%d limit=%d",
                    request.module, request.action, params_size, max_params,
                )
                await self._finalize_dispatch_audit(
                    replace(dispatch_audit, outcome="failed", reason="PAYLOAD_TOO_LARGE"),
                    error="PAYLOAD_TOO_LARGE",
                )
                return ModuleResult(
                    success=False,
                    error=f"Request payload too large for action '{request.action}'",
                    error_code="PAYLOAD_TOO_LARGE",
                )

        if context is None:
            context = ModuleContext(
                app_id=request.app_id,
                user_id=request.user_id,
                tenant_id=request.tenant_id,
                workspace_id=request.workspace_id,
                module_id=request.module,
                action_id=request.action,
                auth_token=request.auth_token,
                permissions=(
                    list(dispatch_authority.permissions)
                    if dispatch_authority.permission_mode == "enforce"
                    else None
                ),
                correlation_id=request.correlation_id,
                settings=self.resolve_settings(request.module) or None,
                persistence=self._build_persistence_context(request),
                _emit=self._build_context_emitter(request, rejected_events),
                dispatch_authority=dispatch_authority,
                dispatch_provenance=dispatch_provenance,
                dispatch_audit=dispatch_audit,
            )
        else:
            # A caller-supplied context still carries this dispatch's authority
            # facts so ctx.dispatch_authority is present on every execution path.
            context.dispatch_authority = dispatch_authority
            context.dispatch_provenance = dispatch_provenance
            context.dispatch_audit = dispatch_audit
            if type(context) is WorkflowResultActionContext:
                # This internal receiver may only stage the one bound result. It
                # must never inherit the app's ordinary persistence or emitter.
                if request.persistence_principal is not None or context.persistence is not None:
                    raise PermissionError("Unexpected result action authority")
            elif self._data_contract is not None or self._platform_modules is not None:
                # A loaded contract owns persistence on every execution path;
                # custom contexts cannot replace its request-bound policy.
                context.persistence = self._build_persistence_context(request)

        declared_timeout = self._action_timeouts.get(request.module, {}).get(request.action)
        timeout = declared_timeout if declared_timeout is not None else _action_timeout()
        try:
            try:
                record_key = self._result_record_keys.get(request.module, {}).get(request.action)
                capture = (
                    {"result_record_key": record_key, "module_id": request.module, "action_id": request.action}
                    if record_key is not None else {}
                )
                params = request.params
                required = (input_schema.get("required") or ()) if isinstance(input_schema, dict) else ()
                if (
                    EXPECTED_UPDATED_AT in required and self._data_contract is not None
                    and not isinstance(context, WorkflowResultActionContext)
                ):
                    # An unrelated collection must not reserve a business parameter.
                    # Keep ambiguous targets and invalid timestamps on the fail-closed path.
                    collections = [
                        collection for owner, kind, collection in iter_data_contract_collections(self._data_contract)
                        if owner == request.module and kind == "module" and collection.get("entity")
                        and record_version_candidate(collection, required)
                    ]
                else:
                    collections = []
                if collections:
                    if not isinstance(context.persistence, MongoPersistenceContext):
                        raise ModuleInputValidationError("A versioned action requires record storage.")
                    try:
                        version = RecordVersion.from_request(request.module, collections, required, params)
                        context.persistence.require_record_version(version)
                    except (ValueError, OverflowError) as exc:
                        raise ModuleInputValidationError("Reload the record to obtain a valid version.") from exc
                    params = {key: value for key, value in params.items() if key != EXPECTED_UPDATED_AT}
                with bind_persistence_principal(str(request.app_id or "").strip(), request.persistence_principal, **capture):
                    if inspect.iscoroutinefunction(action_fn):
                        coro = action_fn(context, **params)
                        result = (
                            await asyncio.wait_for(coro, timeout=timeout)
                            if timeout is not None
                            else await coro
                        )
                    else:
                        result = action_fn(context, **params)
            finally:
                # Every terminal audit of this dispatch names the events the
                # handler emitted that were rejected, whatever its outcome.
                dispatch_audit = replace(dispatch_audit, rejected_events=tuple(rejected_events))
        except TimeoutError:
            logger.error(
                "MODULE_ACTION_TIMEOUT: module=%s action=%s timeout=%.1fs user=%s",
                request.module, request.action, timeout, request.user_id,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="ACTION_TIMEOUT"),
                error="ACTION_TIMEOUT",
            )
            return ModuleResult(
                success=False,
                error=f"Action '{request.action}' timed out",
                error_code="ACTION_TIMEOUT",
            )
        except ModuleDependencyUnavailableError:
            logger.info(
                "MODULE_DEPENDENCY_UNAVAILABLE: module=%s action=%s",
                request.module, request.action,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="DEPENDENCY_UNAVAILABLE"),
                error="DEPENDENCY_UNAVAILABLE",
            )
            return ModuleResult(
                success=False,
                error="Required service is unavailable.",
                error_code="DEPENDENCY_UNAVAILABLE",
            )
        except RecordConflictError:
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="RECORD_CONFLICT"), error="RECORD_CONFLICT",
            )
            return ModuleResult(
                success=False, error="The record changed. Reload and review it before trying again.",
                error_code="RECORD_CONFLICT",
            )
        except ModuleRecordNotFoundError:
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="RECORD_NOT_FOUND"),
                error="RECORD_NOT_FOUND",
            )
            return ModuleResult(
                success=False,
                error="Record not found",
                error_code="RECORD_NOT_FOUND",
            )
        except ModuleInputValidationError as exc:
            # The module's reason goes only to the caller, who sent the input
            # (caller_reason). The log, the audit and `error` stay generic.
            logger.info(
                "MODULE_INPUT_INVALID: module=%s action=%s user=%s",
                request.module, request.action, request.user_id,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="INVALID_PARAMS"),
                error="INVALID_PARAMS",
            )
            return ModuleResult(
                success=False,
                error=f"Invalid parameters for action '{request.action}'",
                error_code="INVALID_PARAMS",
                caller_reason=_input_rejection_reason(exc),
            )
        except TypeError as exc:
            logger.warning(
                "MODULE_ACTION_BAD_PARAMS: module=%s action=%s error=%s", request.module, request.action, exc)
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="INVALID_PARAMS"),
                error="INVALID_PARAMS",
            )
            return ModuleResult(
                success=False,
                error=f"Invalid parameters for action '{request.action}'",
                error_code="INVALID_PARAMS",
            )
        except PermissionError as exc:
            logger.warning(
                "MODULE_ACTION_PERMISSION_DENIED: module=%s action=%s user=%s error=%s",
                request.module, request.action, request.user_id, exc,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="denied", reason="handler permission denied"),
                error="PERMISSION_DENIED",
            )
            return ModuleResult(
                success=False,
                error="Permission denied.",
                error_code="PERMISSION_DENIED",
            )
        except TokenUsageDenied as exc:
            error_code = exc.decision.error_code or "TOKEN_USAGE_DENIED"
            logger.warning(
                "MODULE_TOKEN_USAGE_DENIED: module=%s action=%s error_code=%s",
                request.module, request.action, error_code,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="denied", reason="token usage denied"),
                error=error_code,
            )
            return ModuleResult(
                success=False,
                data={"extra_data": exc.decision.to_error_metadata()},
                error=str(exc),
                error_code=error_code,
            )
        except Exception as exc:
            logger.error(
                "MODULE_ACTION_ERROR: module=%s action=%s error=%s", request.module, request.action, exc,
                exc_info=True,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason=type(exc).__name__),
                error=type(exc).__name__,
            )
            return ModuleResult(
                success=False,
                error=f"Action {request.action!r} failed",
                error_code="EXECUTION_ERROR",
            )

        # Module results routinely carry raw Mongo documents; normalize into
        # the closed JSON transport contract here — the one choke point every
        # action result crosses — so nothing a serializer cannot encode ever
        # leaves the executor as a success. The action itself completed; an
        # invalid transport result is its own typed outcome, not an
        # execution failure.
        try:
            result = json_safe_bson(result)
        except ModuleResultNormalizationError as exc:
            logger.error(
                "MODULE_RESULT_NOT_JSON_SAFE: module=%s action=%s error=%s",
                request.module, request.action, exc,
            )
            await self._finalize_dispatch_audit(
                replace(dispatch_audit, outcome="failed", reason="MODULE_RESULT_NOT_JSON_SAFE"),
                error="MODULE_RESULT_NOT_JSON_SAFE",
            )
            return ModuleResult(
                success=False,
                error=f"Action {request.action!r} returned a result that is not JSON-safe",
                error_code="MODULE_RESULT_NOT_JSON_SAFE",
            )

        # Output value violations retain the existing warning policy. A schema
        # that cannot be checked or evaluated cannot establish success.
        if output_schema is not None:
            output_diagnostic = validate_json_schema(result, output_schema)
            if output_diagnostic is not None:
                logger.warning(
                    "MODULE_OUTPUT_INVALID: module=%s action=%s error=%s",
                    request.module, request.action, output_diagnostic.message)
                if output_diagnostic.category == "schema_invalid" or isinstance(context, WorkflowResultActionContext):
                    await self._finalize_dispatch_audit(
                        replace(dispatch_audit, outcome="failed", reason="INVALID_OUTPUT_SCHEMA"),
                        error="INVALID_OUTPUT_SCHEMA",
                    )
                    return ModuleResult(
                        success=False,
                        error=f"Output schema validation failed for {request.module}.{request.action}: {output_diagnostic.message}",
                        error_code="INVALID_OUTPUT_SCHEMA",
                    )

        # Response size gate — the exact wire render. These dump options are
        # byte-for-byte what starlette.responses.JSONResponse.render() emits
        # (ensure_ascii=False, allow_nan=False, no indent, compact
        # separators, UTF-8), verified by test against a real TestClient
        # body. A strict serialization failure here means the normalizer
        # contract was violated and is the same typed outcome.
        if result is not None:
            try:
                encoded = json.dumps(
                    result,
                    ensure_ascii=False,
                    allow_nan=False,
                    indent=None,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError) as exc:
                logger.error(
                    "MODULE_RESULT_NOT_JSON_SAFE: module=%s action=%s strict serialization failed: %s",
                    request.module, request.action, exc,
                )
                await self._finalize_dispatch_audit(
                    replace(dispatch_audit, outcome="failed", reason="MODULE_RESULT_NOT_JSON_SAFE"),
                    error="MODULE_RESULT_NOT_JSON_SAFE",
                )
                return ModuleResult(
                    success=False,
                    error=f"Action {request.action!r} returned a result that is not JSON-safe",
                    error_code="MODULE_RESULT_NOT_JSON_SAFE",
                )
            result_size = len(encoded.encode("utf-8"))
            max_response = _response_max_bytes()
            if result_size > max_response:
                logger.error(
                    "MODULE_RESPONSE_TOO_LARGE: module=%s action=%s size=%d limit=%d",
                    request.module, request.action, result_size, max_response,
                )
                await self._finalize_dispatch_audit(
                    replace(dispatch_audit, outcome="failed", reason="RESPONSE_TOO_LARGE"),
                    error="RESPONSE_TOO_LARGE",
                )
                return ModuleResult(
                    success=False,
                    error=f"Response too large for action '{request.action}'",
                    error_code="RESPONSE_TOO_LARGE",
                )

        logger.debug(
            "MODULE_ACTION_OK: module=%s action=%s app_id=%s",
            request.module, request.action, request.app_id)
        # Audit trail — admin-lane dispatches await the write; other lanes
        # emit fire-and-forget with a strong task reference.
        await self._finalize_dispatch_audit(replace(dispatch_audit, outcome="ok"))
        return ModuleResult(success=True, data=result)

    async def health(self) -> dict[str, Any]:
        return {
            "executor": "module",
            "modules": self.registered_modules(),
            "count": len(self._modules),
            "rejected_events": {
                "total": sum(self._rejected_event_counts.values()),
                "by_action": dict(sorted(self._rejected_event_counts.items())),
            },
        }

    def can_handle(self, target: str) -> bool:
        return target in self._modules

    async def _finalize_dispatch_audit(
        self,
        audit: ModuleDispatchAudit,
        *,
        error: str | None = None,
    ) -> None:
        """Emit the dispatch audit for a terminal outcome, exactly once per path.

        Admin-lane dispatches await the write before the response returns —
        ADR-0001 expects operator actions to carry their audit record; other
        lanes stay fire-and-forget with a strong task reference so a pending
        audit cannot be garbage-collected before it runs.
        """
        if audit.audit_tags.get("surface") == "http_admin_module_dispatch":
            await self._emit_dispatch_audit(audit, error=error)
            return
        task = asyncio.create_task(self._emit_dispatch_audit(audit, error=error))
        _PENDING_AUDIT_TASKS.add(task)
        task.add_done_callback(_PENDING_AUDIT_TASKS.discard)

    def _build_permission_check(
        self,
        request: ModuleRequest,
        authority: ModuleDispatchAuthority,
    ) -> ModulePermissionCheck:
        if authority.permission_mode == "trusted_bypass":
            return ModulePermissionCheck(checked=False)
        required = tuple(self._action_permissions.get(request.module, {}).get(request.action, []))
        granted = tuple(authority.permissions)
        granted_set = set(granted)
        missing = tuple(permission for permission in required if permission not in granted_set)
        return ModulePermissionCheck(
            checked=True,
            granted=granted,
            required_permissions=required,
            missing_permissions=missing,
        )

    def _build_dispatch_audit(
        self,
        request: ModuleRequest,
        authority: ModuleDispatchAuthority,
        provenance: ModuleDispatchProvenance,
        permission_check: ModulePermissionCheck,
        entitlement_check: ModuleEntitlementCheck,
        *,
        outcome: str,
        reason: str | None = None,
    ) -> ModuleDispatchAudit:
        # Provenance facts that belong in the audit record: the dispatch
        # surface, and a content digest of the params when the surface
        # supplied one (admin dispatch) — never raw params.
        audit_tags: dict[str, str] = {}
        if provenance.surface:
            audit_tags["surface"] = str(provenance.surface)
        digest = (provenance.metadata or {}).get("params_digest")
        if digest:
            audit_tags["params_digest"] = str(digest)
        return ModuleDispatchAudit(
            app_id=request.app_id or None,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            actor_id=request.user_id,
            module=request.module,
            action=request.action,
            authority_kind=authority.kind,
            permission_mode=authority.permission_mode,
            permission_check=permission_check,
            entitlement_check=entitlement_check,
            correlation_id=provenance.correlation_id or request.correlation_id,
            causation_id=provenance.causation_id,
            outcome=outcome,  # type: ignore[arg-type]
            reason=reason,
            audit_tags=audit_tags,
        )

    async def _emit_dispatch_audit(
        self,
        audit: ModuleDispatchAudit,
        *,
        error: str | None = None,
    ) -> None:
        audit_logger = self._audit_logger if self._audit_logger is not None else get_audit_logger()
        await audit_logger.log_module_action(
            actor_id=audit.actor_id or "system",
            app_id=audit.app_id,
            module_id=audit.module,
            action_id=audit.action,
            params=None,
            outcome="ok" if audit.outcome == "ok" else audit.outcome,
            error=error or audit.reason,
            tenant_id=audit.tenant_id,
            workspace_id=audit.workspace_id,
            extra={"dispatch": audit.to_dict()},
        )
        await self._hooks().call_module_dispatch_audit(audit)

    def _event_rejection(
        self,
        request: ModuleRequest,
        event_id: str,
        event_type: str,
        payload: Any,
    ) -> ModuleEventRejection | None:
        """Why an emitted event breaks the action's declared event contract, if it does."""
        return module_event_rejection(
            module_id=request.module, action_id=request.action,
            event_id=event_id, event_type=event_type, payload=payload,
            declared_emits=self._action_emits.get(request.module, {}).get(request.action),
            payload_schema=self._event_payload_schemas.get(request.module, {}).get(event_type),
        )

    def _record_event_rejection(self, request: ModuleRequest, rejection: ModuleEventRejection) -> None:
        self._rejected_event_counts[f"{request.module}.{request.action}"] += 1
        logger.error(
            "MODULE_EVENT_REJECTED: module=%s action=%s event=%s event_id=%s category=%s validator=%s "
            "schema_path=%s reason=%s (not dispatched; the action's outcome is unchanged)",
            request.module,
            request.action,
            rejection.event_type,
            rejection.event_id,
            rejection.category,
            rejection.validator,
            rejection.schema_path,
            rejection.reason,
            extra={"module_event_rejection": rejection.to_dict()},
        )

    def _build_context_emitter(
        self,
        request: ModuleRequest,
        rejected_events: list[ModuleEventRejection],
    ) -> Callable[..., Awaitable[EventDispatchOutcome | ModuleEventRejection | None]] | None:
        if self._event_emitter is None:
            return None

        async def emit_module_event(
            event_type: str, payload: dict[str, Any], *, event_id: str | None = None
        ) -> EventDispatchOutcome | ModuleEventRejection | None:
            """Return the bus receipt, or the rejection that kept the event off it."""
            event_type_text = str(event_type or "").strip()
            event_id = module_event_id(event_id)
            rejection = self._event_rejection(request, event_id, event_type_text, payload)
            if rejection is not None:
                # An event that breaks its contract is dropped and named, never
                # raised into the handler: its writes may already be committed,
                # and raising would report them as failed. The handler gets the
                # rejection back, so code that must know can check.
                self._record_event_rejection(request, rejection)
                rejected_events.append(rejection)
                return rejection

            trigger_trace = (
                request.provenance.metadata.get(WORKFLOW_TRIGGER_TRACE_KEY)
                if request.provenance is not None
                else None
            )
            envelope = build_module_event_envelope(
                module_id=request.module, action_id=request.action,
                app_id=request.app_id, tenant_id=request.tenant_id,
                workspace_id=request.workspace_id,
                actor={"type": "user", "id": request.user_id} if request.user_id else None,
                correlation_id=request.correlation_id,
                authority={"kind": request.authority.kind,
                           "permission_mode": request.authority.permission_mode,
                           "permissions": list(request.authority.permissions)},
                event_id=event_id, event_type=event_type_text, payload=payload,
                trigger_trace=trigger_trace if isinstance(trigger_trace, dict) else None,
            )

            emission = (
                bind_result_event(request.app_id, request.module, request.action, event_type_text, event_id)
                if request.action in self._result_record_keys.get(request.module, {}) else nullcontext()
            )
            with emission:
                result = self._event_emitter(event_type_text, envelope)  # type: ignore[misc]
                if inspect.isawaitable(result):
                    result = await result
            return cast("EventDispatchOutcome | ModuleEventRejection | None", result)

        return emit_module_event

    async def apply_workflow_result(
        self, *, grant: WorkflowResultGrant, run_identity: tuple[str, str, str, str],
        values: dict[str, Any], verify_invocation: Callable[[], None],
    ) -> dict[str, str]:
        """Execute the declared receiver without granting it an owner's general persistence."""
        from mozaiksai.core.runtime.persistence.workflow_result import commit_workflow_result

        workflow, app_id, chat_id, user_id = run_identity
        subject = grant.subject
        binding = grant.declaration
        roster = self._result_reactions.get(grant.module_id, {})
        entry = roster.get(grant.reaction_id)
        if entry is None:
            raise PermissionError("Workflow result reaction is no longer registered")
        reaction, current_workflow = entry
        if (grant.workflow != workflow or grant.chat_id != chat_id or subject.app_id != app_id or subject.user_id != user_id
                or grant.module_id != subject.module_id or subject.source_action != binding.source_action
                or current_workflow != workflow or reaction.event_type != grant.event_type
                or reaction.target.capability_id != grant.capability_id or reaction.target.result_write != binding):
            raise PermissionError("Workflow result no longer matches the approved reaction")
        if not isinstance(values, dict) or set(values) != set(binding.fields):
            raise ValueError("Workflow result must supply exactly the approved fields")
        original = deepcopy(values)
        request = ModuleRequest(
            module=grant.module_id, action=binding.action, app_id=app_id, user_id=user_id,
            tenant_id=subject.tenant_id, workspace_id=subject.workspace_id, params=deepcopy(original),
            authority=workflow_user_authority(actor_id=user_id, permissions=(), workflow_name=workflow),
            provenance=ModuleDispatchProvenance(
                surface="workflow_result", workflow_name=workflow, workflow_run_id=chat_id,
                event_type=grant.event_type, event_id=grant.event_id, event_producer=grant.module_id,
            ),
        )
        context = WorkflowResultActionContext(grant, original)
        result = await self.execute(request, context=context)
        if not result.success or not context.approved:
            raise PermissionError("The result action did not approve the structured result")
        principal = PersistencePrincipal(user_id=user_id, tenant_id=subject.tenant_id, workspace_id=subject.workspace_id)
        storage = self._build_persistence_context(request, principal=principal)
        if storage is None:
            raise PermissionError("Workflow result storage is unavailable")
        if self._result_reactions.get(grant.module_id) is not roster:
            raise PermissionError("Workflow result reaction changed during dispatch")
        verify_invocation()
        status = await commit_workflow_result(
            persistence=storage, subject=subject, module_id=grant.module_id, action_id=binding.action,
            collection=binding.collection, invocation_id=grant.invocation_id,
            allowed_fields=tuple(binding.fields), values=original,
        )
        return {"status": status}

    def _build_persistence_context(
        self,
        request: ModuleRequest,
        *, principal: PersistencePrincipal | None = None,
    ) -> MongoPersistenceContext | None:
        app_id = str(request.app_id or "").strip()
        if not app_id:
            return None
        # Mounted platform modules bind each dispatch to its module's allow-list.
        module_binding: dict[str, Any] = (
            {"platform_modules": self._platform_modules, "module_id": request.module}
            if self._platform_modules is not None else {}
        )
        return MongoPersistenceContext(
            app_id=app_id,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            user_id=request.user_id,
            database_name=self._persistence_database,
            client=self._persistence_client,
            data_contract=self._data_contract,
            principal=principal if principal is not None else lambda: current_persistence_principal(app_id),
            **module_binding,
        )
