from __future__ import annotations

"""Platform-owned routing for canonical module events.

The runtime dispatcher transports events. This router interprets app/module
manifests loaded by the platform host:

- reactions.yaml maps events to module-owned reactions
- notifications.yaml maps events to notification intents

This keeps module event meaning above the runtime kernel.
"""

import hashlib
import importlib
import inspect
import json
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from logs.logging_config import get_workflow_logger
from mozaiksai.core.events.unified_event_dispatcher import (
    EventDeliveryEvidence,
    EventDispatchOutcome,
)
from mozaiksai.core.runtime.app.module_loader import (
    ActionDef,
    LoadedModule,
    ModuleNotificationAudience,
)
from mozaiksai.core.runtime.composition.module_event_contract import (
    build_module_event_envelope,
    module_event_id,
    module_event_rejection,
)
from mozaiksai.core.runtime.composition.module_event_provenance import (
    ModuleEventProvenance,
    ModuleEventRejection,
    ModuleReactionAudit,
    ModuleReactionProvenance,
    build_module_reaction_audit,
    module_event_identity,
    normalize_module_event_provenance,
    normalize_module_reaction_provenance,
)
from mozaiksai.core.runtime.composition.platform_hooks import get_platform_hooks
from mozaiksai.core.runtime.composition.reaction_idempotency_store import (
    LeaseClaim,
    ReactionIdempotencyStore,
)
from mozaiksai.core.runtime.composition.schema_validation import (
    SchemaValidationDiagnostic,
    validate_json_schema,
)
from mozaiksai.core.runtime.composition.workflow_trigger_guard import WORKFLOW_TRIGGER_TRACE_KEY
from mozaiksai.core.runtime.persistence.adapter import (
    ModulePersistenceContext,
    PersistencePrincipal,
    PersistenceScopeError,
)
from mozaiksai.core.runtime.persistence.intent_loader import DataContract
from mozaiksai.core.runtime.persistence.mongo import MongoPersistenceContext
from mozaiksai.core.runtime.persistence.platform_modules import PlatformModuleDeclarations
from mozaiksai.core.runtime.persistence.request_scope import current_persistence_principal

logger = get_workflow_logger("module_event_router")

EventEmitter = Callable[[str, dict[str, Any]], Awaitable[Any] | Any]
NotificationStore = Callable[[dict[str, Any]], Awaitable[Any] | Any]
CapabilityInvoker = Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[Any] | Any]


def _reaction_result_failed(result: Any) -> bool:
    return result is False or (isinstance(result, Mapping) and result.get("success") is False)


@dataclass(frozen=True)
class ModuleReactionEffectAck:
    """A module handler's explicit claim that its durable effect was confirmed.

    The handler must construct this only after verifying the module-owned record.
    The router cannot prove the app's business state from this generic contract.
    """

    effect_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.effect_id, str) or not self.effect_id.strip() or len(self.effect_id) > 256:
            raise ValueError("effect_id must be a nonempty string of at most 256 characters")


@dataclass(frozen=True)
class ModuleReactionDeliveryOutcome:
    """Payload-free receipt for one declared module reaction."""

    module_id: str
    reaction_id: str
    status: Literal["ok", "completed", "skipped", "failed", "missing"]
    reason: str | None = None
    audit_id: str | None = None
    effect_id: str | None = None
    durable: bool = False

    @property
    def success(self) -> bool:
        """Only an explicit module-owned effect can acknowledge a required reaction."""
        return self.delivered and self.durable and bool(self.effect_id)

    @property
    def delivered(self) -> bool:
        return self.status in {"ok", "completed"}


@dataclass(frozen=True)
class ModuleEventDeliveryOutcome(EventDeliveryEvidence):
    """Reaction results from the platform router for one emitted event."""

    event_type: str
    reactions: tuple[ModuleReactionDeliveryOutcome, ...]

    @property
    def success(self) -> bool:
        return all(reaction.delivered for reaction in self.reactions)


def required_module_reaction(
    dispatch: EventDispatchOutcome | ModuleEventRejection | None,
    *,
    module_id: str,
    reaction_id: str,
) -> ModuleReactionDeliveryOutcome:
    """Fail closed unless one router reports an explicit durable effect receipt."""

    missing = ModuleReactionDeliveryOutcome(
        module_id=module_id,
        reaction_id=reaction_id,
        status="missing",
        reason="required reaction did not report delivery",
    )
    if isinstance(dispatch, ModuleEventRejection):
        return replace(missing, status="failed", reason=f"event rejected: {dispatch.category}")
    if not isinstance(dispatch, EventDispatchOutcome):
        return missing
    matching = [
        reaction
        for listener in dispatch.listeners
        if isinstance(listener.result, ModuleEventDeliveryOutcome)
        and listener.result.event_type == dispatch.event_type
        for reaction in listener.result.reactions
        if reaction.module_id == module_id and reaction.reaction_id == reaction_id
    ]
    if not matching:
        return missing
    if len(matching) != 1:
        return replace(missing, status="failed", reason="multiple required reaction deliveries")
    return matching[0]


class _ReactionCtx:
    """Minimal context passed to handler methods during reaction dispatch."""

    def __init__(
        self,
        *,
        app_id: str,
        tenant_id: str,
        user_id: str,
        event_emitter: EventEmitter | None,
        workspace_id: str | None = None,
        module_id: str | None = None,
        persistence: ModulePersistenceContext | None = None,
        event_provenance: ModuleEventProvenance | None = None,
        reaction_provenance: ModuleReactionProvenance | None = None,
        permissions: Iterable[str] | None = None,
    ) -> None:
        self.app_id = app_id
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.module_id = module_id
        self.persistence = persistence
        self.event_provenance = event_provenance
        self.reaction_provenance = reaction_provenance
        self.permissions = list(permissions or [])
        self.correlation_id = event_provenance.correlation_id if event_provenance is not None else None
        self.causation_id = event_provenance.causation_id if event_provenance is not None else None
        self._event_emitter = event_emitter

    async def emit(self, event_type: str, payload: dict[str, Any]) -> EventDispatchOutcome | ModuleEventRejection | None:
        if self._event_emitter is not None:
            return await ModuleEventRouter._maybe_await(self._event_emitter(event_type, payload))
        return None


def is_router_reaction_context(
    ctx: Any,
    *,
    event_type: str,
    reaction_id: str,
    source_module_id: str,
    target_kind: str,
    target_ref: str,
) -> bool:
    """Identify an exact handler reaction issued by this router.

    This identifies the dispatch path and selected reaction, not the origin or
    authenticity of the event. Financial consumers must verify their own
    canonical records before changing state.
    """
    if type(ctx) is not _ReactionCtx:
        return False
    event = ctx.event_provenance
    reaction = ctx.reaction_provenance
    return (
        isinstance(event, ModuleEventProvenance)
        and isinstance(reaction, ModuleReactionProvenance)
        and event.event_type == event_type
        and reaction.reaction_id == reaction_id
        and reaction.source_module_id == source_module_id
        and reaction.target_kind == target_kind
        and reaction.target_ref == target_ref
    )


class ModuleEventPayloadValidationError(ValueError):
    """Raised when a routed event violates its declared payload schema."""

    def __init__(
        self,
        *,
        event_type: str,
        source_module: str | None,
        source_action: str | None,
        diagnostic: SchemaValidationDiagnostic,
    ) -> None:
        self.event_type = event_type
        self.source_module = source_module
        self.source_action = source_action
        self.diagnostic = diagnostic
        super().__init__(
            "MODULE_EVENT_PAYLOAD_INVALID: "
            f"event={event_type} module={source_module or ''} action={source_action or ''} "
            f"path={diagnostic.path} error={diagnostic.message}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": "MODULE_EVENT_PAYLOAD_INVALID",
            "event_type": self.event_type,
            "source_module": self.source_module,
            "source_action": self.source_action,
            "schema_error": self.diagnostic.to_dict(),
        }


class ModuleEventRouter:
    """Routes loaded module events to platform-level reactions."""

    def __init__(
        self,
        modules: Iterable[LoadedModule],
        *,
        event_emitter: EventEmitter | None = None,
        notification_store: NotificationStore | None = None,
        capability_invoker: CapabilityInvoker | None = None,
        idempotency_store: ReactionIdempotencyStore | None = None,
        data_contract: DataContract | None = None,
        platform_modules: PlatformModuleDeclarations | None = None,
        persistence_database: str | None = None,
        persistence_client: Any | None = None,
    ) -> None:
        self._event_emitter = event_emitter
        self._notification_store = notification_store
        self._capability_invoker = capability_invoker
        self._idempotency_store = idempotency_store
        self._data_contract = data_contract
        self._platform_modules = platform_modules
        self._persistence_database = persistence_database
        self._persistence_client = persistence_client
        self._reactions_by_event: dict[str, list[dict]] = defaultdict(list)
        self._notifications_by_event: dict[str, list[dict]] = defaultdict(list)
        self._notifications_by_key: dict[tuple[str, str], dict] = {}
        self._handlers_by_module: dict[str, Any] = {}
        self._event_schemas_by_producer: dict[tuple[str, str], dict[str, Any]] = {}
        self._event_schemas_by_type: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self._capability_ids: set[str] = set()
        self._capability_index_available = False
        self._handler_actions_by_module_method: dict[tuple[str, str], list[ActionDef]] = defaultdict(list)
        self._declared_event_producers: dict[tuple[str, str], str] = {}
        self._processed_reaction_keys: dict[
            tuple[str, ...], tuple[Literal["claimed", "completed"], str | None]
        ] = {}
        self._registered_dispatcher: Any | None = None
        self._registered_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[ModuleEventDeliveryOutcome]]] = {}
        self._index_modules(modules)
        self._validate_reaction_targets()
        self._validate_static_reaction_cycles()

    @property
    def event_types(self) -> list[str]:
        return sorted(set(self._reactions_by_event) | set(self._notifications_by_event))

    def register(self, dispatcher: Any) -> int:
        """Register this router with the runtime dispatcher."""
        if self._registered_dispatcher is dispatcher:
            return 0
        if self._registered_dispatcher is not None:
            raise RuntimeError("Module event router is already registered with another dispatcher")
        registered: dict[str, Callable[[dict[str, Any]], Awaitable[ModuleEventDeliveryOutcome]]] = {}
        try:
            for event_type in self.event_types:
                handler = self._handler_for(event_type)
                # Include the current handler in rollback if registration raises
                # after appending it to the dispatcher's listener list.
                registered[event_type] = handler
                dispatcher.register_handler(event_type, handler)
        except Exception:
            for event_type, handler in registered.items():
                dispatcher.unregister_handler(event_type, handler)
            raise
        if registered:
            self._registered_dispatcher = dispatcher
            self._registered_handlers = registered
            logger.info("MODULE_EVENT_ROUTER_READY: %s event type(s)", len(registered))
        return len(registered)

    def unregister(self) -> int:
        """Detach only the listeners owned by this router."""
        dispatcher = self._registered_dispatcher
        if dispatcher is None:
            return 0
        removed = sum(
            bool(dispatcher.unregister_handler(event_type, handler))
            for event_type, handler in self._registered_handlers.items()
        )
        self._registered_dispatcher = None
        self._registered_handlers = {}
        return removed

    async def handle_event(
        self, event_type: str, envelope: dict[str, Any]
    ) -> ModuleEventDeliveryOutcome:
        """Handle one canonical module event envelope."""
        emitted_notifications: set[tuple[str, str]] = set()
        declared_notification_rules = {
            (str(reaction.get("module_id") or ""), str(target.get("notification_id") or ""))
            for reaction in self._reactions_by_event.get(event_type, [])
            if isinstance(target := reaction.get("target"), dict)
            and target.get("kind") == "notification"
        }
        delivered: list[ModuleReactionDeliveryOutcome] = []

        async def record_delivery(
            audit: ModuleReactionAudit, *, completed: bool = False,
            effect_id: str | None = None, durable: bool = False,
        ) -> None:
            await self._emit_reaction_audit(audit)
            delivered.append(
                ModuleReactionDeliveryOutcome(
                    module_id=audit.reaction.source_module_id,
                    reaction_id=audit.reaction.reaction_id,
                    status="completed" if completed else audit.outcome,
                    reason=audit.reason,
                    audit_id=audit.reaction_dispatch_id,
                    effect_id=effect_id,
                    durable=durable,
                )
            )

        event_provenance = normalize_module_event_provenance(event_type, envelope)
        validation_error = self._validate_event_payload(event_type, envelope, event_provenance)
        if validation_error is not None:
            logger.warning(
                "MODULE_EVENT_PAYLOAD_INVALID: event=%s module=%s action=%s path=%s error=%s",
                event_type,
                validation_error.source_module,
                validation_error.source_action,
                validation_error.diagnostic.path,
                validation_error.diagnostic.message,
                extra={"module_event_payload_validation": validation_error.to_dict()},
            )
            for reaction in self._reactions_by_event.get(event_type, []):
                await record_delivery(
                    build_module_reaction_audit(
                        event=event_provenance,
                        reaction=self._reaction_provenance(reaction),
                        outcome="failed",
                        reason=str(validation_error),
                    )
                )
            raise validation_error

        for reaction in self._reactions_by_event.get(event_type, []):
            permission_result = self._evaluate_reaction_permissions(reaction, envelope)
            reaction_provenance = self._reaction_provenance(
                reaction,
                permissions_enforced=permission_result["required"],
                idempotency_enforced=bool(reaction.get("idempotency_key")),
            )
            if not permission_result["allowed"]:
                await record_delivery(
                    build_module_reaction_audit(
                        event=event_provenance,
                        reaction=reaction_provenance,
                        outcome="skipped",
                        reason=permission_result["reason"],
                    )
                )
                continue
            idempotency_key = self._idempotency_key(reaction, event_type, envelope, event_provenance)
            memory_key = (
                self._memory_idempotency_key(idempotency_key, event_provenance)
                if idempotency_key is not None else None
            )
            # durable_key_str and claim_token are set when the durable store is active and
            # the slot was successfully claimed; used to mark complete/fail after dispatch.
            durable_key_str: str | None = None
            claim_token: str | None = None
            if idempotency_key is not None:
                # Fast path: in-memory check (same process, established by PR #256).
                if memory_key in self._processed_reaction_keys:
                    completed, effect_id = await self._reaction_completion(
                        idempotency_key, event_provenance
                    )
                    if completed or self._idempotency_store is None:
                        await record_delivery(
                            build_module_reaction_audit(
                                event=event_provenance,
                                reaction=reaction_provenance,
                                outcome="skipped",
                                reason=(
                                    "idempotent reaction already completed"
                                    if completed else "idempotent reaction already processing"
                                ),
                            ),
                            completed=completed,
                            effect_id=effect_id,
                            durable=completed and self._idempotency_store is not None,
                        )
                        continue
                    # A claimed in-memory slot is not authoritative after its
                    # durable lease expires. Let claim() decide if it is due.
                    self._processed_reaction_keys.pop(memory_key, None)
                # Durable path: restart-safe check via persistent ledger.
                if self._idempotency_store is not None:
                    durable_key_str = "|".join(idempotency_key)
                    lease_claim: LeaseClaim = await self._idempotency_store.claim(
                        app_id=event_provenance.app_id or "",
                        tenant_id=event_provenance.tenant_id,
                        workspace_id=event_provenance.workspace_id,
                        idempotency_key_str=durable_key_str,
                        lease_seconds=int(reaction.get("lease_seconds") or 300),
                        max_attempts=reaction.get("max_attempts"),
                    )
                    if not lease_claim.claimed:
                        durable_key_str = None  # not our claim; do not mark complete/fail
                        completed, effect_id = await self._reaction_completion(
                            idempotency_key, event_provenance
                        )
                        await record_delivery(
                            build_module_reaction_audit(
                                event=event_provenance,
                                reaction=reaction_provenance,
                                outcome="skipped",
                                reason=(
                                    "idempotent reaction already completed"
                                    if completed else "idempotent reaction suppressed by durable ledger"
                                ),
                            ),
                            completed=completed,
                            effect_id=effect_id,
                            durable=completed,
                        )
                        continue
                    if lease_claim.claim_token is None:
                        await record_delivery(
                            build_module_reaction_audit(
                                event=event_provenance,
                                reaction=reaction_provenance,
                                outcome="failed",
                                reason="durable claim has no fencing token",
                            )
                        )
                        continue
                    claim_token = lease_claim.claim_token
                assert memory_key is not None
                self._processed_reaction_keys[memory_key] = ("claimed", None)
            target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
            target_kind = str(target.get("kind") or "").strip()
            if target_kind == "notification":
                notification_id = str(target.get("notification_id") or "").strip()
                rule = self._find_notification_rule(
                    module_id=str(reaction.get("module_id") or ""),
                    notification_id=notification_id,
                    event_type=event_type,
                )
                if rule is not None:
                    if not _notification_rule_matches(rule, envelope):
                        await record_delivery(
                            build_module_reaction_audit(
                                event=event_provenance,
                                reaction=reaction_provenance,
                                outcome="skipped",
                                reason="notification condition did not match",
                            )
                        )
                        continue
                    key = (str(rule.get("module_id") or ""), str(rule.get("id") or ""))
                    stored = await self._create_notification(rule, event_type, envelope)
                    emitted_notifications.add(key)
                    await record_delivery(
                        build_module_reaction_audit(
                            event=event_provenance,
                            reaction=reaction_provenance,
                            outcome="ok" if stored else "failed",
                            reason=None if stored else "notification storage failed",
                        )
                    )
                    if stored:
                        await self._complete_reaction(
                            idempotency_key, durable_key_str, claim_token, event_provenance
                        )
                    else:
                        if memory_key is not None:
                            self._processed_reaction_keys.pop(memory_key, None)
                        await self._durable_mark_failed(
                            durable_key_str, claim_token, reaction, event_provenance
                        )
                else:
                    await record_delivery(
                        build_module_reaction_audit(
                            event=event_provenance,
                            reaction=reaction_provenance,
                            outcome="skipped",
                            reason="notification rule not found",
                        )
                    )
            elif target_kind == "handler":
                outcome, reason, effect_id = await self._dispatch_handler(
                    reaction,
                    event_type,
                    envelope,
                    event_provenance=event_provenance,
                    reaction_provenance=reaction_provenance,
                    permissions=permission_result["granted"],
                )
                completed = False
                if outcome == "ok":
                    completed = await self._complete_reaction(
                        idempotency_key, durable_key_str, claim_token, event_provenance,
                        effect_id=effect_id,
                    )
                    if not completed:
                        outcome, reason, effect_id = "failed", "idempotency completion not confirmed", None
                else:
                    if memory_key is not None:
                        self._processed_reaction_keys.pop(memory_key, None)
                    await self._durable_mark_failed(durable_key_str, claim_token, reaction, event_provenance)
                await record_delivery(
                    build_module_reaction_audit(
                        event=event_provenance,
                        reaction=reaction_provenance,
                        outcome=outcome,
                        reason=reason,
                    ),
                    effect_id=effect_id,
                    durable=completed and self._idempotency_store is not None and idempotency_key is not None,
                )
            elif target_kind == "service_adapter":
                adapter_result = await self._dispatch_service_adapter(
                    reaction,
                    event_type,
                    envelope,
                    event_provenance=event_provenance,
                    reaction_provenance=reaction_provenance,
                )
                await self._emit_platform_reaction(
                    reaction,
                    event_type,
                    envelope,
                    reaction_result=adapter_result,
                )
                adapter_failed = _reaction_result_failed(adapter_result)
                await record_delivery(
                    build_module_reaction_audit(
                        event=event_provenance,
                        reaction=reaction_provenance,
                        outcome="failed" if adapter_failed else "ok",
                        reason=(
                            (
                                str(adapter_result.get("error_code") or "service adapter failed")
                                if isinstance(adapter_result, Mapping)
                                else "service adapter returned false"
                            )
                            if adapter_failed
                            else None
                        ),
                    )
                )
                if adapter_failed:
                    if memory_key is not None:
                        self._processed_reaction_keys.pop(memory_key, None)
                    await self._durable_mark_failed(durable_key_str, claim_token, reaction, event_provenance)
                else:
                    await self._complete_reaction(
                        idempotency_key, durable_key_str, claim_token, event_provenance
                    )
            elif target_kind:
                platform_result = await self._emit_platform_reaction(
                    reaction, event_type, envelope
                )
                platform_failed = (
                    target_kind == "capability" and _reaction_result_failed(platform_result)
                )
                await record_delivery(
                    build_module_reaction_audit(
                        event=event_provenance,
                        reaction=reaction_provenance,
                        outcome="failed" if platform_failed else "ok",
                        reason=(
                            str(platform_result.get("error_code") or "capability returned false")
                            if isinstance(platform_result, Mapping)
                            else "capability returned false"
                        ) if platform_failed else None,
                    )
                )
                if platform_failed:
                    if memory_key is not None:
                        self._processed_reaction_keys.pop(memory_key, None)
                    await self._durable_mark_failed(
                        durable_key_str, claim_token, reaction, event_provenance
                    )
                else:
                    await self._complete_reaction(
                        idempotency_key, durable_key_str, claim_token, event_provenance
                    )

        for rule in self._notifications_by_event.get(event_type, []):
            key = (str(rule.get("module_id") or ""), str(rule.get("id") or ""))
            if (
                key not in declared_notification_rules
                and key not in emitted_notifications
                and _notification_rule_matches(rule, envelope)
            ):
                await self._create_notification(rule, event_type, envelope)
        return ModuleEventDeliveryOutcome(event_type=event_type, reactions=tuple(delivered))

    def _index_modules(self, modules: Iterable[LoadedModule]) -> None:
        for module in modules:
            module_id = module.name
            self._handlers_by_module[module_id] = module.handler
            manifests = getattr(module, "manifests", None)
            definition = getattr(module, "definition", None)
            if definition is not None:
                capabilities = getattr(definition, "capabilities", None)
                actions = getattr(definition, "actions", None)
                if isinstance(capabilities, list):
                    self._capability_index_available = True
                for capability in capabilities or []:
                    capability_id = str(getattr(capability, "capability_id", "") or "").strip()
                    if capability_id:
                        self._capability_ids.add(capability_id)
                for action in actions or []:
                    handler_method = str(getattr(action, "handler_method", "") or "").strip()
                    if handler_method:
                        self._handler_actions_by_module_method[(module_id, handler_method)].append(action)
            events_manifest = getattr(manifests, "events", None)
            if events_manifest is not None:
                events = getattr(events_manifest, "events", None)
                if not isinstance(events, list):
                    events = []
                for event in events:
                    event_type = str(getattr(event, "type", "") or "").strip()
                    self._declared_event_producers[(module_id, event_type)] = str(getattr(event, "producer", "") or "").strip()
                    payload_schema = getattr(event, "payload_schema", None)
                    if event_type and payload_schema is not None:
                        schema = dict(payload_schema) if isinstance(payload_schema, dict) else payload_schema
                        self._event_schemas_by_producer[(module_id, event_type)] = schema
                        self._event_schemas_by_type[event_type].append((module_id, schema))
            reactions_manifest = getattr(manifests, "reactions", None)
            if reactions_manifest is not None:
                for reaction_model in reactions_manifest.reactions:
                    event_type = str(reaction_model.event_type or "").strip()
                    if not event_type:
                        continue
                    reaction = reaction_model.model_dump(mode="python", exclude_none=True)
                    reaction["module_id"] = module_id
                    self._reactions_by_event[event_type].append(reaction)

            notifications_manifest = getattr(manifests, "notifications", None)
            if notifications_manifest is not None:
                for raw_rule in notifications_manifest.notifications:
                    if hasattr(raw_rule, "as_rule") and callable(raw_rule.as_rule):
                        raw_rule = raw_rule.as_rule()
                    elif hasattr(raw_rule, "model_dump") and callable(raw_rule.model_dump):
                        raw_rule = raw_rule.model_dump(mode="python", exclude_none=True)
                    if not isinstance(raw_rule, dict):
                        continue
                    event_type = str(raw_rule.get("event_type") or "").strip()
                    rule_id = str(raw_rule.get("id") or "").strip()
                    if not event_type or not rule_id:
                        continue
                    rule = dict(raw_rule)
                    rule["module_id"] = module_id
                    self._notifications_by_event[event_type].append(rule)
                    self._notifications_by_key[(module_id, rule_id)] = rule

    def _validate_reaction_targets(self) -> None:
        for reactions in self._reactions_by_event.values():
            for reaction in reactions:
                module_id = str(reaction.get("module_id") or "").strip()
                target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
                target_kind = str(target.get("kind") or "").strip()
                if target_kind == "handler":
                    handler_method = str(target.get("handler_method") or "").strip()
                    handler = self._handlers_by_module.get(module_id)
                    if handler is not None and handler_method and not callable(getattr(handler, handler_method, None)):
                        raise ValueError(
                            "MODULE_REACTION_TARGET_INVALID: "
                            f"module={module_id} reaction={reaction.get('id')} "
                            f"handler_method={handler_method} not found"
                        )
                elif target_kind == "capability":
                    capability_id = str(target.get("capability_id") or "").strip()
                    if self._capability_index_available and capability_id not in self._capability_ids:
                        raise ValueError(
                            "MODULE_REACTION_TARGET_INVALID: "
                            f"module={module_id} reaction={reaction.get('id')} "
                            f"capability_id={capability_id} not declared"
                        )

    def _validate_static_reaction_cycles(self) -> None:
        edges: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for event_type, reactions in self._reactions_by_event.items():
            for reaction in reactions:
                target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
                if target.get("kind") != "handler":
                    continue
                module_id = str(reaction.get("module_id") or "").strip()
                handler_method = str(target.get("handler_method") or "").strip()
                emitted_events = dict.fromkeys(
                    event for action in self._handler_actions_by_module_method.get((module_id, handler_method), [])
                    for event in action.emits
                )
                for emitted_event in emitted_events:
                    edges[event_type].append((emitted_event, reaction))

        visiting: list[str] = []
        visited: set[str] = set()

        def visit(event_type: str) -> None:
            if event_type in visiting:
                cycle = [*visiting[visiting.index(event_type):], event_type]
                raise ValueError(
                    "MODULE_REACTION_CYCLE: "
                    + " -> ".join(cycle)
                )
            if event_type in visited:
                return
            visiting.append(event_type)
            for next_event, _reaction in edges.get(event_type, []):
                visit(next_event)
            visiting.pop()
            visited.add(event_type)

        for event_type in list(edges):
            visit(event_type)

    def _validate_event_payload(
        self,
        event_type: str,
        envelope: dict[str, Any],
        event_provenance: ModuleEventProvenance,
    ) -> ModuleEventPayloadValidationError | None:
        schema = self._payload_schema_for_event(event_type, event_provenance)
        if schema is None:
            return None
        payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else envelope
        diagnostic = validate_json_schema(payload, schema)
        if diagnostic is None:
            return None
        return ModuleEventPayloadValidationError(
            event_type=event_type,
            source_module=event_provenance.producer_module_id,
            source_action=event_provenance.producer_action_id,
            diagnostic=diagnostic,
        )

    def _payload_schema_for_event(
        self,
        event_type: str,
        event_provenance: ModuleEventProvenance,
    ) -> dict[str, Any] | None:
        producer_module = str(event_provenance.producer_module_id or "").strip()
        if producer_module:
            schema = self._event_schemas_by_producer.get((producer_module, event_type))
            if schema is not None:
                return schema
        schemas = self._event_schemas_by_type.get(event_type) or []
        if len(schemas) == 1:
            return schemas[0][1]
        return None

    def _reaction_provenance(
        self,
        reaction: dict[str, Any],
        *,
        permissions_enforced: bool = False,
        idempotency_enforced: bool = False,
    ) -> ModuleReactionProvenance:
        provenance = normalize_module_reaction_provenance(reaction)
        return replace(
            provenance,
            permissions_enforced=permissions_enforced,
            idempotency_enforced=idempotency_enforced,
        )

    def _evaluate_reaction_permissions(
        self,
        reaction: dict[str, Any],
        envelope: dict[str, Any],
    ) -> dict[str, Any]:
        required = [
            str(permission).strip()
            for permission in (reaction.get("permissions") or [])
            if str(permission).strip()
        ]
        if not required:
            return {"allowed": True, "required": False, "granted": [], "reason": None}
        authority = envelope.get("authority") if isinstance(envelope.get("authority"), dict) else {}
        granted = [
            str(permission).strip()
            for permission in (authority.get("permissions") if isinstance(authority, dict) else []) or []
            if str(permission).strip()
        ]
        missing = sorted(set(required) - set(granted))
        if missing:
            return {
                "allowed": False,
                "required": True,
                "granted": granted,
                "reason": f"reaction permission denied: missing {missing}",
            }
        return {"allowed": True, "required": True, "granted": granted, "reason": None}

    def _idempotency_key(
        self,
        reaction: dict[str, Any],
        event_type: str,
        envelope: dict[str, Any],
        event_provenance: ModuleEventProvenance,
    ) -> tuple[str, ...] | None:
        declared = str(reaction.get("idempotency_key") or "").strip()
        if not declared:
            return None
        reaction_id = str(reaction.get("id") or "").strip()
        module_id = str(reaction.get("module_id") or "").strip()
        event_identity = module_event_identity(
            event_type,
            envelope,
            event_provenance,
        )
        # This exact five-part identity is persisted in _mz_reaction_idempotency.
        # Changing its shape would re-run reactions completed before the upgrade.
        return (module_id, reaction_id, event_type, declared, event_identity)

    @staticmethod
    def _memory_idempotency_key(
        idempotency_key: tuple[str, ...],
        event_provenance: ModuleEventProvenance,
    ) -> tuple[str, ...]:
        """Use the same app, tenant, and workspace scope as the durable ledger."""
        return (
            event_provenance.app_id or "",
            event_provenance.tenant_id or "",
            event_provenance.workspace_id or "",
            *idempotency_key,
        )

    async def _reaction_completion(
        self,
        idempotency_key: tuple[str, ...],
        event_provenance: ModuleEventProvenance,
    ) -> tuple[bool, str | None]:
        if self._idempotency_store is None:
            state = self._processed_reaction_keys.get(
                self._memory_idempotency_key(idempotency_key, event_provenance)
            )
            return (state is not None and state[0] == "completed", state[1] if state else None)
        try:
            return await self._idempotency_store.completion(
                app_id=event_provenance.app_id or "",
                tenant_id=event_provenance.tenant_id,
                workspace_id=event_provenance.workspace_id,
                idempotency_key_str="|".join(idempotency_key),
            )
        except Exception:
            logger.warning(
                "REACTION_IDEMPOTENCY_COMPLETION_READ_FAILED: app=%s",
                event_provenance.app_id,
                exc_info=True,
            )
            return False, None

    async def _complete_reaction(
        self,
        idempotency_key: tuple[str, ...] | None,
        durable_key_str: str | None,
        claim_token: str | None,
        event_provenance: ModuleEventProvenance,
        *,
        effect_id: str | None = None,
    ) -> bool:
        confirmed = await self._durable_complete(
            durable_key_str, claim_token, event_provenance, effect_id=effect_id
        )
        if idempotency_key is not None:
            memory_key = self._memory_idempotency_key(idempotency_key, event_provenance)
            if confirmed:
                self._processed_reaction_keys[memory_key] = ("completed", effect_id)
            else:
                self._processed_reaction_keys.pop(memory_key, None)
        return confirmed

    async def _durable_complete(
        self,
        durable_key_str: str | None,
        claim_token: str | None,
        event_provenance: ModuleEventProvenance,
        *,
        effect_id: str | None = None,
    ) -> bool:
        """Mark the durable ledger slot as completed if active."""
        if durable_key_str is None or self._idempotency_store is None:
            return True
        if claim_token is None:
            return False
        try:
            return await self._idempotency_store.complete(
                app_id=event_provenance.app_id or "",
                tenant_id=event_provenance.tenant_id,
                workspace_id=event_provenance.workspace_id,
                idempotency_key_str=durable_key_str,
                claim_token=claim_token,
                effect_id=effect_id,
            )
        except Exception:
            logger.warning(
                "REACTION_IDEMPOTENCY_COMPLETE_FAILED: key=%s app=%s",
                durable_key_str,
                event_provenance.app_id,
                exc_info=True,
            )
            return False

    async def _durable_mark_failed(
        self,
        durable_key_str: str | None,
        claim_token: str | None,
        reaction: dict[str, Any],
        event_provenance: ModuleEventProvenance,
    ) -> None:
        """Transition the durable ledger slot to retryable or dead_letter on failure.

        Emits ``runtime.reaction.dead_lettered`` when the retry budget is exhausted.
        Module reactions cannot subscribe to ``runtime.*`` events, so this emission
        is safe from recursive dead-lettering.
        """
        if durable_key_str is None or claim_token is None or self._idempotency_store is None:
            return
        try:
            new_status = await self._idempotency_store.mark_failed(
                app_id=event_provenance.app_id or "",
                tenant_id=event_provenance.tenant_id,
                workspace_id=event_provenance.workspace_id,
                idempotency_key_str=durable_key_str,
                claim_token=claim_token,
                retry_delay_seconds=int(reaction.get("retry_delay_seconds") or 0),
            )
        except Exception:
            logger.warning(
                "REACTION_IDEMPOTENCY_FAIL_RELEASE_FAILED: key=%s app=%s",
                durable_key_str,
                event_provenance.app_id,
                exc_info=True,
            )
            return
        if new_status == "dead_letter":
            logger.warning(
                "REACTION_DEAD_LETTERED: key=%s module=%s reaction=%s app=%s attempts=%s",
                durable_key_str,
                reaction.get("module_id"),
                reaction.get("id"),
                event_provenance.app_id,
                reaction.get("max_attempts"),
            )
            if self._event_emitter is not None:
                dead_letter_event = {
                    "id": f"evt_{uuid4().hex}",
                    "type": "runtime.reaction.dead_lettered",
                    "version": 1,
                    "occurred_at": _utc_now(),
                    "source": {
                        "layer": "runtime",
                        "module_id": reaction.get("module_id"),
                        "reaction_id": reaction.get("id"),
                    },
                    "app_id": event_provenance.app_id,
                    "tenant_id": event_provenance.tenant_id,
                    "workspace_id": event_provenance.workspace_id,
                    "payload": {
                        "idempotency_key_str": durable_key_str,
                        "reaction_id": reaction.get("id"),
                        "module_id": reaction.get("module_id"),
                        "max_attempts": reaction.get("max_attempts"),
                    },
                    "visibility": "internal",
                }
                try:
                    await self._maybe_await(
                        self._event_emitter("runtime.reaction.dead_lettered", dead_letter_event)
                    )
                except Exception:
                    logger.warning(
                        "REACTION_DEAD_LETTER_EVENT_FAILED: key=%s",
                        durable_key_str,
                        exc_info=True,
                    )

    def _handler_for(self, event_type: str) -> Callable[[dict[str, Any]], Awaitable[ModuleEventDeliveryOutcome]]:
        async def handle(envelope: dict[str, Any]) -> ModuleEventDeliveryOutcome:
            return await self.handle_event(event_type, envelope)

        return handle

    def _find_notification_rule(
        self,
        *,
        module_id: str,
        notification_id: str,
        event_type: str,
    ) -> dict | None:
        if module_id and notification_id:
            rule = self._notifications_by_key.get((module_id, notification_id))
            if rule is not None:
                return rule
        for rule in self._notifications_by_event.get(event_type, []):
            if notification_id and rule.get("id") != notification_id:
                continue
            if module_id and rule.get("module_id") != module_id:
                continue
            return rule
        return None

    async def _emit_platform_reaction(
        self,
        reaction: dict,
        event_type: str,
        envelope: dict[str, Any],
        reaction_result: Any = None,
    ) -> Any:
        target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
        target_kind = str(target.get("kind") or "unknown").strip() or "unknown"
        dispatch_result = reaction_result
        if target_kind == "capability":
            capability_id = str(
                target.get("capability_id")
                or target.get("id")
                or target.get("target")
                or ""
            ).strip()
            if capability_id and self._capability_invoker is not None:
                try:
                    dispatch_result = await self._maybe_await(
                        self._capability_invoker(capability_id, envelope, reaction)
                    )
                except Exception as exc:
                    logger.error(
                        "CAPABILITY_REACTION_ERROR: capability=%s error=%s",
                        capability_id,
                        type(exc).__name__,
                        exc_info=True,
                    )
                    dispatch_result = {"success": False, "error_code": type(exc).__name__}
            else:
                dispatch_result = False

        if self._event_emitter is None:
            return dispatch_result

        reaction_event_type = f"platform.reaction.{target_kind}_dispatched"
        reaction_payload = {
            "id": f"evt_{uuid4().hex}",
            "type": reaction_event_type,
            "version": 1,
            "occurred_at": _utc_now(),
            "source": {
                "layer": "platform",
                "module_id": reaction.get("module_id"),
                "reaction_id": reaction.get("id"),
            },
            "tenant": envelope.get("tenant") if isinstance(envelope.get("tenant"), dict) else {},
            "correlation": envelope.get("correlation") if isinstance(envelope.get("correlation"), dict) else {},
            "payload": {
                "event_type": event_type,
                "source_event": envelope,
                "target": target,
            },
            "visibility": "internal",
        }
        if dispatch_result is not None:
            reaction_payload["payload"]["result"] = dispatch_result
        await self._emit_secondary_event(reaction_event_type, reaction_payload)
        return dispatch_result

    async def _emit_secondary_event(
        self, event_type: str, payload: dict[str, Any]
    ) -> None:
        """Publish observational events without changing the target's delivery result."""
        if self._event_emitter is None:
            return
        try:
            await self._maybe_await(self._event_emitter(event_type, payload))
        except Exception as exc:
            logger.warning(
                "SECONDARY_MODULE_EVENT_EMIT_FAILED: event=%s error=%s",
                event_type,
                type(exc).__name__,
                exc_info=True,
            )

    async def _dispatch_service_adapter(
        self,
        reaction: dict,
        event_type: str,
        envelope: dict[str, Any],
        *,
        event_provenance: ModuleEventProvenance,
        reaction_provenance: ModuleReactionProvenance,
    ) -> Any:
        target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
        adapter_ref = str(target.get("adapter") or "").strip()
        adapter_method = str(target.get("adapter_method") or "").strip()
        if not adapter_ref or not adapter_method:
            logger.warning(
                "SERVICE_ADAPTER_TARGET_SKIPPED: reaction %r missing adapter or adapter_method",
                reaction.get("id"),
            )
            return None

        module_path, separator, attr_name = adapter_ref.partition(":")
        if not separator or not module_path or not attr_name:
            logger.warning(
                "SERVICE_ADAPTER_TARGET_SKIPPED: reaction %r has invalid adapter ref %r",
                reaction.get("id"),
                adapter_ref,
            )
            return None

        try:
            adapter_module = importlib.import_module(module_path)
            adapter_type = getattr(adapter_module, attr_name)
            adapter = adapter_type()
            method = getattr(adapter, adapter_method)
            payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
            return await self._maybe_await(
                _call_service_adapter(
                    method,
                    payload,
                    event_type,
                    envelope,
                    reaction,
                    event_provenance=event_provenance,
                    reaction_provenance=reaction_provenance,
                )
            )
        except Exception as exc:
            logger.error(
                "SERVICE_ADAPTER_DISPATCH_ERROR: %r.%r raised %s",
                adapter_ref,
                adapter_method,
                exc,
                exc_info=True,
            )
            return {"success": False, "error_code": "SERVICE_ADAPTER_DISPATCH_ERROR"}

    def _build_handler_emitter(
        self, *, module_id: str, handler_method: str,
        event_provenance: ModuleEventProvenance, event_identity: str,
        permissions: Iterable[str], rejected_events: list[ModuleEventRejection],
        trigger_trace: Any,
    ) -> EventEmitter:
        actions = self._handler_actions_by_module_method.get((module_id, handler_method), [])
        action = actions[0] if len(actions) == 1 else None
        admitted = action is not None and action.api_surface == "internal" and not action.permissions
        action_id = action.id if action is not None else handler_method
        declared_emits = tuple(action.emits) if admitted and action is not None else ()
        granted = tuple(permissions)
        trace = deepcopy(trigger_trace)
        actor = (
            {"type": event_provenance.actor_type, "id": event_provenance.actor_id}
            if event_provenance.actor_id else None
        )

        async def emit(event_type: str, payload: dict[str, Any]) -> Any:
            event_type = str(event_type or "").strip()
            event_id = module_event_id()
            owns_event = self._declared_event_producers.get((module_id, event_type)) == module_id
            schema = self._event_schemas_by_producer.get((module_id, event_type))
            # Empty emits makes missing/ambiguous action or foreign/missing event
            # ownership a named refusal, using the same contract as action emits.
            rejection = module_event_rejection(
                module_id=module_id, action_id=action_id, event_id=event_id,
                event_type=event_type, payload=payload,
                declared_emits=declared_emits if owns_event and schema is not None else (),
                payload_schema=schema,
            )
            if rejection is not None:
                rejected_events.append(rejection)
                logger.error(
                    "MODULE_REACTION_EVENT_REJECTED: module=%s action=%s event=%s event_id=%s "
                    "category=%s validator=%s schema_path=%s (not dispatched; prior writes are retained)",
                    module_id, action_id, rejection.event_type, rejection.event_id,
                    rejection.category, rejection.validator, rejection.schema_path,
                    extra={"module_event_rejection": rejection.to_dict()},
                )
                return rejection
            envelope = build_module_event_envelope(
                module_id=module_id, action_id=action_id, app_id=event_provenance.app_id or "",
                tenant_id=event_provenance.tenant_id, workspace_id=event_provenance.workspace_id,
                actor=actor, correlation_id=event_provenance.correlation_id,
                causation_id=event_identity, authority={"permissions": list(granted)},
                event_id=event_id, event_type=event_type, payload=payload,
                trigger_trace=trace,
            )
            if self._event_emitter is not None:
                return await self._maybe_await(self._event_emitter(event_type, envelope))
            return None

        return emit

    async def _dispatch_handler(
        self,
        reaction: dict,
        event_type: str,
        envelope: dict[str, Any],
        *,
        event_provenance: ModuleEventProvenance,
        reaction_provenance: ModuleReactionProvenance,
        permissions: Iterable[str] | None = None,
    ) -> tuple[str, str | None, str | None]:
        module_id = str(reaction.get("module_id") or "").strip()
        target = reaction.get("target") if isinstance(reaction.get("target"), dict) else {}
        handler_method = str(target.get("handler_method") or "").strip()

        if not module_id or not handler_method:
            logger.warning(
                "HANDLER_TARGET_SKIPPED: reaction %r missing module_id or handler_method",
                reaction.get("id"),
            )
            return "skipped", "missing module_id or handler_method", None

        handler = self._handlers_by_module.get(module_id)
        if handler is None:
            logger.warning("HANDLER_TARGET_SKIPPED: no handler registered for module %r", module_id)
            return "skipped", "handler not registered", None

        method = getattr(handler, handler_method, None)
        if not callable(method):
            logger.warning(
                "HANDLER_TARGET_SKIPPED: %r.%r not found or not callable",
                module_id,
                handler_method,
            )
            return "skipped", "handler method not callable", None

        rejected_events: list[ModuleEventRejection] = []
        tenant = envelope.get("tenant") if isinstance(envelope.get("tenant"), dict) else {}
        actor = envelope.get("actor") if isinstance(envelope.get("actor"), dict) else {}
        ctx = _ReactionCtx(
            app_id=str(tenant.get("app_id") or event_provenance.app_id or ""),
            tenant_id=str(tenant.get("tenant_id") or event_provenance.tenant_id or ""),
            user_id=str(actor.get("id") or event_provenance.actor_id or ""),
            workspace_id=event_provenance.workspace_id,
            module_id=module_id,
            event_emitter=self._build_handler_emitter(
                module_id=module_id, handler_method=handler_method,
                event_provenance=event_provenance,
                event_identity=module_event_identity(event_type, envelope, event_provenance),
                permissions=permissions or (), rejected_events=rejected_events,
                trigger_trace=envelope.get(WORKFLOW_TRIGGER_TRACE_KEY),
            ),
            event_provenance=event_provenance,
            reaction_provenance=reaction_provenance,
            permissions=permissions,
        )
        # ModuleExecutor emits structured envelopes, while some host-owned
        # webhook adapters still emit flat event payloads. Any declared
        # payload schema is checked above; forward the same data to handlers.
        # Do not forward structured envelope metadata when its payload is
        # absent or malformed.
        if isinstance(envelope.get("payload"), dict):
            payload = envelope["payload"]
        elif event_provenance.envelope_shape == "legacy_flat":
            payload = envelope
        else:
            payload = {}
        try:
            ctx.persistence = self._build_persistence_context(ctx)
            result = await self._maybe_await(method(ctx, **payload))
        except Exception as exc:
            logger.error(
                "HANDLER_DISPATCH_ERROR: %r.%r raised %s",
                module_id,
                handler_method,
                exc,
                exc_info=True,
            )
            return "failed", type(exc).__name__, None
        if rejected_events:
            # A handler may ignore emit's return value after committing writes.
            # Preserve those writes but do not record a successful delivery/ack.
            return "failed", f"event rejected: {rejected_events[0].category}", None
        if _reaction_result_failed(result):
            return "failed", (
                str(result.get("error_code") or "handler returned success=false")
                if isinstance(result, Mapping)
                else "handler returned false"
            ), None
        return "ok", None, result.effect_id if isinstance(result, ModuleReactionEffectAck) else None

    def _build_persistence_context(self, ctx: _ReactionCtx) -> ModulePersistenceContext | None:
        if not ctx.app_id or (self._data_contract is None and self._platform_modules is None):
            return None
        app_id, user_id, workspace_id, tenant_id = ctx.app_id, ctx.user_id, ctx.workspace_id, ctx.tenant_id

        def principal() -> PersistencePrincipal | None:
            # Event identity is evidence only. Reuse the active authenticated
            # dispatch, and let the adapter refuse owned data when it ends.
            active = current_persistence_principal(app_id)
            if active is not None:
                for field, claimed in (("user_id", user_id), ("workspace_id", workspace_id), ("tenant_id", tenant_id)):
                    if claimed and claimed != getattr(active, field):
                        raise PersistenceScopeError(f"Reaction {field} does not match the active persistence principal")
            return active

        return MongoPersistenceContext(
            app_id=app_id, tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id,
            database_name=self._persistence_database, client=self._persistence_client,
            data_contract=self._data_contract, principal=principal,
            platform_modules=self._platform_modules, module_id=ctx.module_id,
        )

    async def _emit_reaction_audit(self, audit: ModuleReactionAudit) -> None:
        """Emit payload-free reaction audit metadata without affecting fan-out."""

        record = audit.to_dict()
        logger.info(
            "MODULE_REACTION_AUDIT event=%s reaction=%s target=%s outcome=%s",
            audit.event.event_type,
            audit.reaction.reaction_id,
            audit.reaction.target_kind,
            audit.outcome,
            extra={"module_reaction_audit": record},
        )
        await get_platform_hooks().call_module_reaction_audit(audit)

    async def deliver_direct_notification(
        self, *, module_id: str, notification_id: str, event_type: str, envelope: dict[str, Any],
    ) -> bool:
        """Deliver only the declared one-recipient rule for a trusted host command."""
        rule = self._notifications_by_key.get((module_id, notification_id))
        if not rule or rule.get("event_type") != event_type or rule.get("source_event") != "reference":
            return False
        audience = rule.get("audience") or {}
        recipient = envelope.get("payload", {}).get("user_id")
        if (not isinstance(recipient, str) or not recipient.strip() or audience.get("user_id_field") != "user_id"
                or audience.get("scope", "event") != "event" or audience.get("roles") or audience.get("permissions")
                or audience.get("resolver") or audience.get("user_ids") or not _notification_rule_matches(rule, envelope)):
            return False
        return await self._create_notification(rule, event_type, envelope)

    async def _create_notification(
        self,
        rule: dict,
        event_type: str,
        envelope: dict[str, Any],
    ) -> bool:
        # Structured envelope: {tenant: {...}, payload: {...}, ...}
        # Flat envelope (module events): {session_id: ..., app_id: ..., amount: ..., ...}
        raw_payload = envelope.get("payload")
        raw_tenant = envelope.get("tenant")
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        tenant = raw_tenant if isinstance(raw_tenant, dict) else {}

        # For flat event dicts emitted without tenant/payload nesting, fall back to
        # using the envelope scalars as the template rendering context and scope source.
        if not payload:
            payload = {
                k: v for k, v in envelope.items()
                if not isinstance(v, (dict, list))
                and k not in ("id", "version", "occurred_at", "visibility")
            }
        if not tenant and envelope.get("app_id"):
            tenant = {
                "app_id": str(envelope.get("app_id") or ""),
                "tenant_id": str(envelope.get("tenant_id") or ""),
            }
        event_provenance = normalize_module_event_provenance(event_type, envelope)

        template = rule.get("template") if isinstance(rule.get("template"), dict) else {}
        if not template and (rule.get("title") or rule.get("body")):
            template = {
                "title": rule.get("title"),
                "body": rule.get("body"),
            }

        # Build structured context from context_fields declared by the rule.
        # Only keys explicitly listed in context_fields are copied; secret-shaped
        # keys are stripped as a defence-in-depth guard even if listed.
        context_fields = rule.get("context_fields")
        if isinstance(context_fields, list) and context_fields:
            context: dict[str, Any] | None = {
                k: payload[k]
                for k in context_fields
                if isinstance(k, str) and k in payload and not _is_secret_context_key(k)
            } or None
        else:
            context = None

        audience = dict(rule.get("audience") if isinstance(rule.get("audience"), dict) else {})
        target_scope = audience.pop("scope", "event")
        if target_scope != "event":
            # Directly constructed rules must obey the same finite contract as
            # loaded YAML. Never turn a failed target into an app-wide audience.
            try:
                ModuleNotificationAudience.model_validate({**audience, "scope": target_scope})
            except ValueError:
                logger.warning("NOTIFICATION_SCOPE_INVALID: rule_id=%s", rule.get("id"))
                return False
            source = envelope.get("source")
            app_claims = [
                item["app_id"]
                for item in (tenant, envelope, source if isinstance(source, dict) else {})
                if "app_id" in item
            ]
            if (
                not event_provenance.app_id
                or any(value is not None and not isinstance(value, str) for value in app_claims)
                or len({value.strip() for value in app_claims if isinstance(value, str) and value.strip()}) > 1
            ):
                logger.warning("NOTIFICATION_APP_INVALID: rule_id=%s", rule.get("id"))
                return False
        if "user_id_field" in audience:
            raw_user_id_field = audience["user_id_field"]
            user_id_field = raw_user_id_field.strip() if isinstance(raw_user_id_field, str) else ""
            if not user_id_field:
                logger.warning("NOTIFICATION_RECIPIENT_FIELD_INVALID: rule_id=%s", rule.get("id"))
                return
            raw_user_ids = payload.get(user_id_field)
            if isinstance(raw_user_ids, str):
                target_user_ids = [raw_user_ids.strip()] if raw_user_ids.strip() else []
            elif isinstance(raw_user_ids, list) and raw_user_ids and all(
                isinstance(user_id, str) and user_id.strip() for user_id in raw_user_ids
            ):
                target_user_ids = [user_id.strip() for user_id in raw_user_ids]
            else:
                target_user_ids = []
            if not target_user_ids:
                logger.warning(
                    "NOTIFICATION_RECIPIENT_INVALID: rule_id=%s field=%s",
                    rule.get("id"), user_id_field,
                )
                return
            existing_user_ids = audience.get("user_ids")
            if not isinstance(existing_user_ids, list):
                existing_user_ids = []
            audience["user_ids"] = list(dict.fromkeys([*existing_user_ids, *target_user_ids]))

        record = {
            "notification_id": f"ntf_{uuid4().hex}",
            "rule_id": rule.get("id"),
            "module_id": rule.get("module_id"),
            "event_type": event_type,
            "source_event_id": envelope.get("id"),
            "app_id": event_provenance.app_id,
            "actor": (
                envelope.get("actor")
                if rule.get("source_event") != "reference" and isinstance(envelope.get("actor"), dict) else None
            ),
            "audience": audience,
            "channels": rule.get("channels") if isinstance(rule.get("channels"), list) else ["in_app"],
            "title": _render_template(str(template.get("title") or rule.get("id") or "Notification"), payload),
            "body": _render_template(str(template.get("body") or ""), payload),
            "status": "unread",
            "created_at": _utc_now(),
            "source_event": (
                _notification_source_reference(event_type, envelope, payload)
                if rule.get("source_event") == "reference" else envelope
            ),
        }
        # Validate the original provenance before projecting target ownership.
        # A malformed or contradictory owner must never become an unowned alert.
        for owner_key in ("tenant_id", "workspace_id"):
            raw_owners = [
                source[owner_key]
                for source in (raw_tenant if isinstance(raw_tenant, dict) else {}, envelope)
                if owner_key in source
            ]
            supplied_owners = {
                owner.strip() for owner in raw_owners
                if isinstance(owner, str) and owner.strip()
            }
            if any(owner is not None and not isinstance(owner, str) for owner in raw_owners) or (
                len(supplied_owners) > 1
            ):
                logger.warning(
                    "NOTIFICATION_OWNER_INVALID: rule_id=%s field=%s",
                    rule.get("id"), owner_key,
                )
                return
            normalized_owner = getattr(event_provenance, owner_key)
            if normalized_owner and target_scope == "event":
                record[owner_key] = normalized_owner
        if context is not None:
            record["context"] = context

        if not await self._store_notification(record):
            return False
        if self._event_emitter is not None:
            notification_tenant = {
                **tenant,
                "app_id": record["app_id"],
            }
            for owner_key in ("tenant_id", "workspace_id"):
                notification_tenant.pop(owner_key, None)
                if owner_key in record:
                    notification_tenant[owner_key] = record[owner_key]
            notification_event = {
                "id": f"evt_{uuid4().hex}",
                "type": "notification.created",
                "version": 1,
                "occurred_at": _utc_now(),
                "source": {
                    "layer": "platform",
                    "module_id": rule.get("module_id"),
                    "notification_id": record["notification_id"],
                },
                "tenant": notification_tenant,
                "correlation": envelope.get("correlation") if isinstance(envelope.get("correlation"), dict) else {},
                "payload": record,
                "visibility": "internal",
            }
            await self._emit_secondary_event("notification.created", notification_event)
            count_changed_event = {
                "id": f"evt_{uuid4().hex}",
                "type": "notification.count_changed",
                "version": 1,
                "occurred_at": _utc_now(),
                "source": {
                    "layer": "platform",
                    "module_id": rule.get("module_id"),
                },
                "tenant": notification_tenant,
                "correlation": envelope.get("correlation") if isinstance(envelope.get("correlation"), dict) else {},
                "payload": {
                    "app_id": record["app_id"],
                    "module_id": rule.get("module_id"),
                },
                "visibility": "internal",
            }
            await self._emit_secondary_event("notification.count_changed", count_changed_event)
        return True

    async def _store_notification(self, record: dict[str, Any]) -> bool:
        identity_fields = ("app_id", "module_id", "rule_id", "event_type", "source_event_id", "tenant_id", "workspace_id")
        if isinstance(record.get("source_event_id"), str) and record["source_event_id"]:
            identity = json.dumps([record.get(field) for field in identity_fields], separators=(",", ":"))
            record["notification_id"] = "ntf_" + hashlib.sha256(identity.encode()).hexdigest()
        try:
            if self._notification_store is not None:
                result = await self._maybe_await(self._notification_store(record))
                return not _reaction_result_failed(result)

            from pymongo.errors import DuplicateKeyError

            from mozaiksai.core.core_config import get_mongo_client

            collection = get_mongo_client()["mozaiks"]["platform_notifications"]
            try:
                result = await collection.insert_one({**record, "_id": record["notification_id"]})
                return result.acknowledged is not False
            except DuplicateKeyError:
                existing = await collection.find_one({"_id": record["notification_id"]})
                if not existing or any(existing.get(field) != record.get(field) for field in identity_fields):
                    return False
                record.clear()
                record.update({key: value for key, value in existing.items() if key != "_id"})
                return True
        except Exception as exc:
            logger.warning("NOTIFICATION_STORE_FAILED: %s", type(exc).__name__)
            return False

    @staticmethod
    async def _maybe_await(result: Any) -> Any:
        if inspect.isawaitable(result):
            return await result
        return result


# Substrings that mark a payload key as potentially sensitive.
# context_fields that match any pattern are silently excluded from context.
_CONTEXT_SECRET_PATTERNS: tuple[str, ...] = (
    "_key",
    "_secret",
    "_token",
    "password",
    "credential",
    "payment_provider_",
    "idempotency_",
)


def _is_secret_context_key(key: str) -> bool:
    """Return True if *key* looks like a secret and must not be copied into context."""
    k = key.lower()
    return any(pat in k for pat in _CONTEXT_SECRET_PATTERNS)


def _notification_source_reference(
    event_type: str, envelope: dict[str, Any], payload: dict[str, Any],
) -> dict[str, Any]:
    """Identify a notification's originating event without copying its payload.

    Used when a rule declares ``source_event: reference``: the record and its
    notification.created event must not retain event content such as message
    text, because the producing module owns that content, its deletion, and who
    may read it. related_type stays because notification reads classify
    support conversations by it; it is read only from the event payload (a flat
    event's top-level fields already form that payload).
    """
    reference: dict[str, Any] = {"id": envelope.get("id"), "type": event_type}
    related_type = payload.get("related_type")
    if isinstance(related_type, str) and related_type.strip():
        reference["related_type"] = related_type
    return reference


def _notification_rule_matches(rule: dict[str, Any], envelope: dict[str, Any]) -> bool:
    """Evaluate the small deterministic condition shape supported by notifications.yaml."""
    condition = rule.get("condition")
    if not isinstance(condition, dict) or not condition:
        return True
    field = str(condition.get("field") or "").strip()
    if not field:
        return True
    payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else envelope
    value = payload.get(field) if isinstance(payload, dict) else None
    if "equals" in condition:
        return value == condition.get("equals")
    if "not_equals" in condition:
        return value != condition.get("not_equals")
    if "in" in condition and isinstance(condition.get("in"), list):
        return value in condition["in"]
    return True


def _call_service_adapter(
    method: Callable[..., Any],
    payload: dict[str, Any],
    event_type: str,
    envelope: dict[str, Any],
    reaction: dict[str, Any],
    *,
    event_provenance: ModuleEventProvenance | None = None,
    reaction_provenance: ModuleReactionProvenance | None = None,
) -> Any:
    """Call a contract-declared service adapter with the narrowest useful args."""
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return method(payload)

    params = signature.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return method(
            payload=payload,
            event_type=event_type,
            envelope=envelope,
            reaction=reaction,
        )

    kwargs: dict[str, Any] = {}
    if "payload" in params:
        kwargs["payload"] = payload
    if "event_type" in params:
        kwargs["event_type"] = event_type
    if "envelope" in params:
        kwargs["envelope"] = envelope
    if "reaction" in params:
        kwargs["reaction"] = reaction
    if "event_provenance" in params:
        kwargs["event_provenance"] = event_provenance
    if "reaction_provenance" in params:
        kwargs["reaction_provenance"] = reaction_provenance
    if kwargs:
        return method(**kwargs)
    return method(payload)


def _render_template(template: str, payload: dict[str, Any]) -> str:
    """
    Render a notification template with payload substitution.

    Supports three syntaxes:
    - ``{{field}}``           — plain substitution
    - ``{{field | upper}}``   — field value uppercased
    - ``{% if field %}...{% endif %}`` — conditional block (rendered when field is truthy)

    Unknown fields are left as-is.
    """
    rendered = template

    # {% if field %}...{% endif %} conditionals (non-nested)
    def _replace_conditional(m: re.Match) -> str:
        field = m.group(1).strip()
        content = m.group(2)
        value = payload.get(field)
        return _render_template(content, payload) if value else ""

    rendered = re.sub(
        r"\{%\s*if\s+(\w+)\s*%\}(.*?)\{%\s*endif\s*%\}",
        _replace_conditional,
        rendered,
        flags=re.DOTALL,
    )

    # {{field | upper}} — apply upper filter
    def _replace_with_upper(m: re.Match) -> str:
        key = m.group(1).strip()
        return str(payload.get(key, "")).upper()

    rendered = re.sub(r"\{\{\s*(\w+)\s*\|\s*upper\s*\}\}", _replace_with_upper, rendered)

    # {{field}} — plain substitution (leave intact if key not found)
    def _replace_plain(m: re.Match) -> str:
        key = m.group(1).strip()
        val = payload.get(key)
        return str(val) if val is not None else m.group(0)

    rendered = re.sub(r"\{\{\s*(\w+)\s*\}\}", _replace_plain, rendered)

    return rendered


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()
