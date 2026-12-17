from __future__ import annotations

"""Platform Hook Registry
======================
Allows proprietary platform layers (Mozaiks, or any deployer) to inject
behaviour into the core runtime at well-defined callsites WITHOUT modifying
the runtime host.

Open-source deployments:
    Leave RUNTIME_PLATFORM_EXTENSIONS unset.  All hook callers return safe
    no-op defaults and the runtime works as a clean AG2 runtime.

Platform deployments (e.g. Mozaiks):
    Set the env var to one or more comma-separated entrypoints:

        RUNTIME_PLATFORM_EXTENSIONS=mozaiksai.platform.extensions:get_bundle

    Each entrypoint is a ``module.path:attr`` string.  The attribute must be
    a callable returning a bundle dict (or object with the same keys), or
    directly be such a bundle.

Bundle keys (all optional):
    on_startup            async (app: FastAPI) -> None
        Mount extra routers, initialise managers, etc.  Called during FastAPI
        startup after persistence_manager and simple_transport are available on
        app.state.

    chat_prereqs          async (*, app_id, user_id, workflow_name, persistence)
                              -> Tuple[bool, Optional[str]]
        Gate check before creating a chat session.  First hook that returns
        (False, reason) wins.

    chat_input_authority  async (*, app_id, user_id, workflow_name, chat_id)
                              -> Tuple[bool, Optional[str]]
        Asked before a message or reply continues a stored chat, for the
        workflow it was created with. It runs on every one of them, so it must
        only check. First hook that returns (False, reason) wins; an error
        refuses. A host without it lets the chat's owner continue.

    chat_session_fields   async (*, app_id, user_id, workflow_name, chat_id)
                              -> Dict[str, Any]
        Extra fields to merge into the chat session document at creation time
        (e.g. journey_id, journey_key).

    workflow_evidence     async (*, phase, workflow_name, app_id, user_id,
                                 chat_id, build_registry_id, target_app_id,
                                 build_id, opportunity_review, review_id,
                                 report_id) -> Optional[Dict[str, Any]]
        One optional host prepares a choice for a private comparison. Resolve
        only a report selected by its owner. Both phases require host checks.

    module_permission_resolver
                          async (*, principal, module_name, action_name,
                                  app_id, tenant_id, user_id, params,
                                  request, default_permissions)
                              -> Optional[List[str]]
        Optional host authorization bridge for module action dispatch.  Return
        a permission list to use for the module request, or None to keep the
        current/default permission list.  Hosts can map authenticated principals
        to app-local memberships without teaching OSS runtime about a specific
        tenant product.

    module_scope_resolver
                          async (*, principal, module_name, action_name,
                                  requested_scope, params, request,
                                  default_permissions)
                              -> Optional[Dict[str, Any]]
        Optional host scope bridge for module action dispatch. Return any of
        app_id, user_id, tenant_id, workspace_id, permissions after validating
        the requested scope against app-local memberships.
        Return verified_workspace_id only after verifying membership from the
        authenticated principal. It is persistence ownership authority; ordinary
        workspace_id remains dispatch metadata. Explicit None revokes workspace
        ownership, while omitting it preserves the authenticated token binding.
        verified_tenant_id follows the same rules for the tenant: return it
        only after verifying membership from the authenticated principal. It
        keys module entitlement lookups and nothing else; ordinary tenant_id
        remains dispatch metadata. Explicit None removes the token-bound
        tenant, while omitting it preserves the authenticated token binding.
        A hook that raises is skipped unless the caller resolves scope
        fail-closed, so a hook that relies on removal must catch its own
        lookup failures and return None. With AUTH_ANON_ACCESS=public the hook
        also receives anonymous visitors (principal.is_authenticated is False),
        who all share one user id: never return a verified key for them.

    notification_scope_resolver
                          async (*, principal, app_id) -> Optional[Dict[str, Any]]
        Read-only assertion of one current app/user/tenant/workspace membership
        and its roles/permissions for the notification inbox. No request-selected
        workspace or default token grants are passed to this hook. The principal's
        OIDC tenant may be a provider directory, not the app membership tenant.
        Exactly one resolver may be registered; invalid results fail closed.

    workflow_ordering     (workflow_names: List[str]) -> List[str]
        Reorder the workflow list returned to the frontend (e.g. by journey
        step sequence).

    workflow_name_resolver (requested_workflow_name: str, workflow_names: List[str])
        -> Optional[str]
        Resolve stale or case-insensitive workflow names to a loaded workflow.

    before_module_execution
                          async (policy_input) -> ModuleExecutionPolicyDecision | bool | tuple
        Application/operator policy hook called after framework permission and
        entitlement checks pass, before the module handler runs. Failures fail
        closed for that dispatch.

    module_dispatch_audit
                          async (audit_record) -> None
        Best-effort structured dispatch audit callback. Exceptions are logged
        and do not affect the dispatch result.

    module_reaction_audit
                          async (audit_record) -> None
        Best-effort structured event-reaction audit callback. Exceptions are
        logged and do not affect event fan-out.

    ask_context           async (*, app_id: str, user_id: str,
                                  page_path: str | None,
                                  page_context: str | None) -> Dict[str, Any]
        Workspace context lines appended to the ask-mode system prompt, as
        ``{label: value}`` (e.g. ``{"Workspace apps": "3 total — 2 draft"}``).
        ``page_path`` is the route pattern of the page the user is asking
        from and ``page_context`` its declared description, when the client
        sends them. Best-effort UX context, never authority: exceptions are
        logged and skipped, and earlier registrations win on key collisions.

    on_account_delete_complete
                          async (*, app_id: str, user_id: str,
                                  deletion_results: Dict[str, Any]) -> None
        Called after all ``AccountDataHandler.delete_user_data`` handlers have
        run.  Use this to revoke auth provider sessions, remove OIDC accounts,
        emit a hosted audit event, cancel platform subscriptions, etc.
        Raised exceptions are logged as warnings and do not surface to the
        caller.

    on_account_export_ready
                          async (*, app_id: str, user_id: str,
                                  export_payload: Dict[str, Any]) -> Dict[str, Any]
        Called after all ``AccountDataHandler.export_user_data`` handlers have
        run.  Use this to inject platform-level records (auth identity, billing
        history, subscription snapshot) into the export payload before it is
        returned to the caller.  Must return the (possibly augmented) payload.
"""

import importlib
import inspect
import os
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from logs.logging_config import get_workflow_logger
from mozaiksai.core.runtime.composition.module_authority import ModuleExecutionPolicyDecision

logger = get_workflow_logger("platform_hooks")


class ModuleScopeResolutionError(RuntimeError):
    """A scope/permission resolver hook failed while fail-closed resolution
    was requested. Callers on privileged lanes deny the dispatch instead of
    proceeding with the pre-hook (unnarrowed) permission set."""

PLATFORM_EXTENSION_SCHEMA_VERSION = "mozaiks.platform_extensions.v1"


@dataclass(frozen=True)
class PlatformExtensionBundle:
    """Typed public bundle for app/operator platform extension hooks.

    The existing dict bundle shape is still supported. This typed form gives
    hosted applications a stable contract without introducing a broader plugin
    system.
    """

    schema_version: str = PLATFORM_EXTENSION_SCHEMA_VERSION
    on_startup: Callable | None = None
    chat_prereqs: Callable | None = None
    chat_session_fields: Callable | None = None
    module_permission_resolver: Callable | None = None
    module_scope_resolver: Callable | None = None
    notification_scope_resolver: Callable | None = None
    workflow_ordering: Callable | None = None
    workflow_name_resolver: Callable | None = None
    before_module_execution: Callable | None = None
    module_dispatch_audit: Callable | None = None
    module_reaction_audit: Callable | None = None
    ask_context: Callable | None = None
    # Keep new fields last: this constructor accepts positional arguments.
    chat_input_authority: Callable | None = None
    workflow_evidence: Callable | None = None


def _clean_optional(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _notification_grants(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or len(value) > 64:
        return None
    if any(not isinstance(item, str) or not item or item != item.strip() or len(item) > 128
           for item in value):
        return None
    return list(dict.fromkeys(value))


def _normalize_bundle(bundle: Any) -> PlatformExtensionBundle:
    if isinstance(bundle, PlatformExtensionBundle):
        if bundle.schema_version != PLATFORM_EXTENSION_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported platform extension schema_version: {bundle.schema_version!r}"
            )
        return bundle

    if isinstance(bundle, dict):
        schema_version = str(bundle.get("schema_version") or PLATFORM_EXTENSION_SCHEMA_VERSION)
        if schema_version != PLATFORM_EXTENSION_SCHEMA_VERSION:
            raise ValueError(f"Unsupported platform extension schema_version: {schema_version!r}")
        return PlatformExtensionBundle(
            schema_version=schema_version,
            on_startup=bundle.get("on_startup"),
            chat_prereqs=bundle.get("chat_prereqs"),
            chat_session_fields=bundle.get("chat_session_fields"),
            chat_input_authority=bundle.get("chat_input_authority"),
            workflow_evidence=bundle.get("workflow_evidence"),
            module_permission_resolver=bundle.get("module_permission_resolver"),
            module_scope_resolver=bundle.get("module_scope_resolver"),
            notification_scope_resolver=bundle.get("notification_scope_resolver"),
            workflow_ordering=bundle.get("workflow_ordering"),
            workflow_name_resolver=bundle.get("workflow_name_resolver"),
            before_module_execution=bundle.get("before_module_execution"),
            module_dispatch_audit=bundle.get("module_dispatch_audit"),
            module_reaction_audit=bundle.get("module_reaction_audit"),
            ask_context=bundle.get("ask_context"),
        )

    if bundle is None or isinstance(bundle, (str, bytes, int, float, bool)):
        raise TypeError("Platform extension bundle must be a dict, object, or PlatformExtensionBundle")

    schema_version = str(
        getattr(bundle, "schema_version", PLATFORM_EXTENSION_SCHEMA_VERSION)
        or PLATFORM_EXTENSION_SCHEMA_VERSION
    )
    if schema_version != PLATFORM_EXTENSION_SCHEMA_VERSION:
        raise ValueError(f"Unsupported platform extension schema_version: {schema_version!r}")
    return PlatformExtensionBundle(
        schema_version=schema_version,
        on_startup=getattr(bundle, "on_startup", None),
        chat_prereqs=getattr(bundle, "chat_prereqs", None),
        chat_session_fields=getattr(bundle, "chat_session_fields", None),
        chat_input_authority=getattr(bundle, "chat_input_authority", None),
        workflow_evidence=getattr(bundle, "workflow_evidence", None),
        module_permission_resolver=getattr(bundle, "module_permission_resolver", None),
        module_scope_resolver=getattr(bundle, "module_scope_resolver", None),
        notification_scope_resolver=getattr(bundle, "notification_scope_resolver", None),
        workflow_ordering=getattr(bundle, "workflow_ordering", None),
        workflow_name_resolver=getattr(bundle, "workflow_name_resolver", None),
        before_module_execution=getattr(bundle, "before_module_execution", None),
        module_dispatch_audit=getattr(bundle, "module_dispatch_audit", None),
        module_reaction_audit=getattr(bundle, "module_reaction_audit", None),
        ask_context=getattr(bundle, "ask_context", None),
    )


def _resolve_entrypoint(entrypoint: str) -> Any:
    """Load ``module.path:attr`` and return the attribute."""
    if ":" not in entrypoint:
        raise ValueError(f"Invalid entrypoint (expected 'module:attr'): {entrypoint!r}")
    module_path, attr = entrypoint.split(":", 1)
    module = importlib.import_module(module_path.strip())
    obj = getattr(module, attr.strip(), None)
    if obj is None:
        raise ImportError(f"Attribute not found: {entrypoint!r}")
    return obj


class PlatformHookRegistry:
    """Singleton registry for optional platform-layer hooks.

    Loaded lazily on first ``get_instance()`` call from the
    ``RUNTIME_PLATFORM_EXTENSIONS`` environment variable.
    """

    _instance: PlatformHookRegistry | None = None

    def __init__(self) -> None:
        self._startup_hooks: list[Callable] = []
        self._chat_prereqs_hooks: list[Callable] = []
        self._chat_session_fields_hooks: list[Callable] = []
        self._chat_input_authority_hooks: list[Callable] = []
        self._workflow_evidence_hooks: list[Callable] = []
        self._module_permission_resolver_hooks: list[Callable] = []
        self._module_scope_resolver_hooks: list[Callable] = []
        self._notification_scope_resolver_hooks: list[Callable] = []
        self._workflow_ordering_hooks: list[Callable] = []
        self._workflow_name_resolver_hooks: list[Callable] = []
        self._before_module_execution_hooks: list[Callable] = []
        self._module_dispatch_audit_hooks: list[Callable] = []
        self._module_reaction_audit_hooks: list[Callable] = []
        self._ask_context_hooks: list[Callable] = []
        self._loaded = False

    # ------------------------------------------------------------------
    # Singleton
    # ------------------------------------------------------------------

    @classmethod
    def get_instance(cls) -> PlatformHookRegistry:
        if cls._instance is None:
            cls._instance = cls()
            cls._instance._load()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Reset singleton (for testing)."""
        cls._instance = None

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True

        raw = os.getenv("RUNTIME_PLATFORM_EXTENSIONS", "").strip()
        if not raw:
            logger.debug(
                "PLATFORM_HOOKS: RUNTIME_PLATFORM_EXTENSIONS not set — "
                "running as open-source runtime (all hooks are no-ops)"
            )
            return

        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            try:
                obj = _resolve_entrypoint(entry)
                bundle = obj() if callable(obj) else obj
                self._register_bundle(bundle, source=entry)
                logger.info("PLATFORM_HOOKS_LOADED: %s", entry)
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_LOAD_FAILED: %s — %s", entry, exc)

    def register_bundle(self, bundle: Any, *, source: str, prepend: bool = False) -> None:
        """Compose a host-owned bundle with configured operator extensions."""
        self._register_bundle(bundle, source=source, prepend=prepend)

    def _register_bundle(self, bundle: Any, source: str = "", *, prepend: bool = False) -> None:
        bundle = _normalize_bundle(bundle)

        def _get(key: str) -> Any:
            return getattr(bundle, key, None)

        slot_map = {
            "on_startup": self._startup_hooks,
            "chat_prereqs": self._chat_prereqs_hooks,
            "chat_session_fields": self._chat_session_fields_hooks,
            "chat_input_authority": self._chat_input_authority_hooks,
            "workflow_evidence": self._workflow_evidence_hooks,
            "module_permission_resolver": self._module_permission_resolver_hooks,
            "module_scope_resolver": self._module_scope_resolver_hooks,
            "notification_scope_resolver": self._notification_scope_resolver_hooks,
            "workflow_ordering": self._workflow_ordering_hooks,
            "workflow_name_resolver": self._workflow_name_resolver_hooks,
            "before_module_execution": self._before_module_execution_hooks,
            "module_dispatch_audit": self._module_dispatch_audit_hooks,
            "module_reaction_audit": self._module_reaction_audit_hooks,
            "ask_context": self._ask_context_hooks,
        }
        for key, target in slot_map.items():
            val = _get(key)
            if callable(val):
                if prepend:
                    target.insert(0, val)
                else:
                    target.append(val)
                logger.debug("PLATFORM_HOOKS_REGISTERED: %s from %s", key, source)

    # ------------------------------------------------------------------
    # Hook callers
    # ------------------------------------------------------------------

    async def run_startup(self, app: Any) -> None:
        """Run all platform startup handlers."""
        for hook in self._startup_hooks:
            try:
                res = hook(app)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_STARTUP_ERROR: %s", exc)

        if self._startup_hooks:
            logger.info("PLATFORM_HOOKS: ran %s startup hook(s)", len(self._startup_hooks))

    async def call_chat_prereqs(
        self,
        app_id: str,
        user_id: str,
        workflow_name: str,
        persistence: Any,
    ) -> tuple[bool, str | None]:
        """Gate check before creating/resuming a chat session."""
        for hook in self._chat_prereqs_hooks:
            try:
                res = hook(
                    app_id=app_id,
                    user_id=user_id,
                    workflow_name=workflow_name,
                    persistence=persistence,
                )
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool):
                    ok, reason = res
                    if not ok:
                        return False, str(reason) if reason else "Prerequisite not met"
                else:
                    raise TypeError("chat_prereqs must return (bool, reason)")
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_PREREQS_ERROR: %s", exc)
                return False, "Chat prerequisite check failed"
        return True, None

    async def call_chat_input_authority(
        self, *, app_id: str, user_id: str, workflow_name: str, chat_id: str,
    ) -> tuple[bool, str | None]:
        """Ask whether this person may still continue a stored chat, failing closed."""
        for hook in self._chat_input_authority_hooks:
            try:
                res = hook(app_id=app_id, user_id=user_id, workflow_name=workflow_name, chat_id=chat_id)
                if inspect.isawaitable(res):
                    res = await res
                if not (isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool)):
                    raise TypeError("chat_input_authority must return (bool, reason)")
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_INPUT_AUTHORITY_ERROR: %s", exc)
                return False, None
            if not res[0]:
                return False, str(res[1]) if res[1] else None
        return True, None

    async def call_workflow_evidence(
        self, *, phase: Literal["prepare", "resolve"], workflow_name: str, app_id: str, user_id: str,
        chat_id: str, build_registry_id: str, target_app_id: str, build_id: str,
        opportunity_review: dict[str, Any], review_id: str | None = None, report_id: str | None = None,
    ) -> dict[str, Any] | None:
        """A single host owns both phases. Never broadcast a private brief or merge reports."""
        if len(self._workflow_evidence_hooks) != 1:
            return None
        if (phase not in {"prepare", "resolve"}
                or phase == "prepare" and (review_id is not None or report_id is not None)
                or phase == "resolve" and (not review_id or not report_id)):
            return None
        try:
            result = self._workflow_evidence_hooks[0](
                phase=phase, workflow_name=workflow_name, app_id=app_id, user_id=user_id, chat_id=chat_id,
                build_registry_id=build_registry_id, target_app_id=target_app_id, build_id=build_id,
                opportunity_review=deepcopy(opportunity_review), review_id=review_id, report_id=report_id,
            )
            if inspect.isawaitable(result):
                result = await result
            return deepcopy(result) if isinstance(result, dict) else None
        except Exception:
            # Provider exceptions may contain private text.
            logger.warning("PLATFORM_HOOKS_WORKFLOW_EVIDENCE_UNAVAILABLE phase=%s", phase)
            return None

    async def call_chat_session_fields(
        self,
        app_id: str,
        user_id: str,
        workflow_name: str,
        chat_id: str,
        *,
        phase: Literal["route", "prepare", "resume"] = "prepare",
        trigger_source: str = "chat",
        build_registry_id: str | None = None,
        source_chat_id: str | None = None,
        session_fields: dict[str, Any] | None = None,
        expected_baseline: Any = None,
    ) -> dict[str, Any]:
        """Resolve or revalidate trusted session fields, failing closed.

        References are requests, not authority. Hooks see a detached snapshot;
        a later extension may inspect but cannot replace an earlier binding.
        Resume validates persisted facts and cannot install a different value.
        Route resolves an owned target without creating a build or chat.
        """
        from mozaiksai.core.session.build_binding import BuildTargetReference, ExpectedBuildBaseline

        reference = BuildTargetReference(
            build_registry_id=build_registry_id, source_chat_id=source_chat_id,
        )
        baseline = ExpectedBuildBaseline.model_validate(expected_baseline) if expected_baseline is not None else None
        if baseline is not None and (phase != "prepare" or trigger_source != "refinement"):
            raise ValueError("A build baseline applies only to a new refinement")
        extra: dict[str, Any] = deepcopy(session_fields or {})
        for hook in self._chat_session_fields_hooks:
            try:
                res = hook(
                    app_id=app_id,
                    user_id=user_id,
                    workflow_name=workflow_name,
                    chat_id=chat_id,
                    phase=phase,
                    trigger_source=trigger_source,
                    build_registry_id=reference.build_registry_id,
                    source_chat_id=reference.source_chat_id,
                    session_fields=deepcopy(extra),
                    **({"expected_baseline": baseline} if baseline is not None else {}),
                )
                if inspect.isawaitable(res):
                    res = await res
                if not isinstance(res, dict):
                    raise TypeError("chat_session_fields must return a mapping")
                for key, value in res.items():
                    if key in extra and extra[key] != value:
                        raise ValueError(f"Conflicting session field '{key}'")
                    if phase == "resume" and key not in extra:
                        raise ValueError(f"Resume cannot install session field '{key}'")
                extra.update(deepcopy(res))
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_SESSION_FIELDS_ERROR: %s", exc)
                raise
        return extra

    async def call_module_permissions(
        self,
        *,
        principal: Any,
        module_name: str,
        action_name: str,
        app_id: str,
        tenant_id: str | None,
        user_id: str | None,
        params: dict[str, Any],
        request: Any = None,
        default_permissions: list[str] | None = None,
        fail_closed: bool = False,
    ) -> list[str] | None:
        """Resolve module permissions through optional host hooks.

        ``None`` retains the trusted/internal bypass semantics used by
        ModuleExecutor.  A hook may return an empty list to require enforcement
        with no permissions granted. With ``fail_closed`` a hook exception
        raises ModuleScopeResolutionError instead of being swallowed — a
        product hook that NARROWS permissions must not be bypassable by
        crashing it with crafted params.
        """

        current = list(default_permissions) if default_permissions is not None else None
        for hook in self._module_permission_resolver_hooks:
            try:
                res = hook(
                    principal=principal,
                    module_name=module_name,
                    action_name=action_name,
                    app_id=app_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    params=dict(params or {}),
                    request=request,
                    default_permissions=list(current) if current is not None else None,
                )
                if inspect.isawaitable(res):
                    res = await res
                if res is None:
                    continue
                if isinstance(res, (list, tuple, set)):
                    current = [str(item) for item in res if str(item).strip()]
            except Exception as exc:
                if fail_closed:
                    raise ModuleScopeResolutionError(
                        f"module permission resolver hook failed for "
                        f"{module_name}.{action_name}"
                    ) from exc
                logger.warning("PLATFORM_HOOKS_MODULE_PERMISSIONS_ERROR: %s", exc)
        return current

    async def call_module_scope(
        self,
        *,
        principal: Any,
        module_name: str,
        action_name: str,
        requested_scope: dict[str, Any],
        params: dict[str, Any],
        request: Any = None,
        default_permissions: list[str] | None = None,
        fail_closed: bool = False,
    ) -> dict[str, Any]:
        """Resolve canonical module dispatch scope through optional host hooks.

        With ``fail_closed`` a hook exception raises
        ModuleScopeResolutionError instead of being swallowed.
        """

        app_id = str(requested_scope.get("app_id") or "")
        user_id = _clean_optional(requested_scope.get("user_id"))
        tenant_id = _clean_optional(requested_scope.get("tenant_id"))
        workspace_id = _clean_optional(requested_scope.get("workspace_id"))
        permissions: list[str] = list(default_permissions) if default_permissions is not None else []
        verified_scope: dict[str, Any] = {}

        for hook in self._module_scope_resolver_hooks:
            try:
                res = hook(
                    principal=principal,
                    module_name=module_name,
                    action_name=action_name,
                    requested_scope={
                        "app_id": app_id,
                        "user_id": user_id,
                        "tenant_id": tenant_id,
                        "workspace_id": workspace_id,
                        "permissions": list(permissions),
                    },
                    params=dict(params or {}),
                    request=request,
                    default_permissions=list(permissions),
                )
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, dict):
                    if "verified_workspace_id" in res:
                        verified_scope["_verified_workspace_id"] = _clean_optional(res["verified_workspace_id"])
                    if "verified_tenant_id" in res:
                        verified_scope["_verified_tenant_id"] = _clean_optional(res["verified_tenant_id"])
                    if "app_id" in res:
                        app_id = str(res.get("app_id") or "")
                    if "user_id" in res:
                        user_id = _clean_optional(res.get("user_id"))
                    if "tenant_id" in res:
                        tenant_id = _clean_optional(res.get("tenant_id"))
                    if "workspace_id" in res:
                        workspace_id = _clean_optional(res.get("workspace_id"))
                    raw_permissions = res.get("permissions")
                    if isinstance(raw_permissions, (list, tuple, set)):
                        permissions = [str(item) for item in raw_permissions if str(item).strip()]
            except Exception as exc:
                if fail_closed:
                    raise ModuleScopeResolutionError(
                        f"module scope resolver hook failed for "
                        f"{module_name}.{action_name}"
                    ) from exc
                logger.warning("PLATFORM_HOOKS_MODULE_SCOPE_ERROR: %s", exc)

        permissions = await self.call_module_permissions(
            principal=principal,
            module_name=module_name,
            action_name=action_name,
            app_id=app_id,
            tenant_id=tenant_id,
            user_id=user_id,
            params=params,
            request=request,
            default_permissions=list(permissions),
            fail_closed=fail_closed,
        ) or []
        return {
            "app_id": app_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "permissions": permissions,
            **verified_scope,
        }

    async def call_notification_scope(
        self, *, principal: Any, app_id: str,
    ) -> dict[str, Any] | None:
        """Ask one host resolver for a current membership; never promote token grants."""
        if len(self._notification_scope_resolver_hooks) != 1 or not getattr(
            principal, "is_authenticated", False
        ):
            return None
        try:
            result = self._notification_scope_resolver_hooks[0](
                principal=principal, app_id=app_id,
            )
            if inspect.isawaitable(result):
                result = await result
        except Exception:
            logger.warning("PLATFORM_HOOKS_NOTIFICATION_SCOPE_FAILED")
            return None
        required = {"app_id", "user_id", "tenant_id", "workspace_id", "roles", "permissions"}
        if not isinstance(result, dict) or set(result) != required:
            return None
        for name in ("app_id", "user_id", "tenant_id", "workspace_id"):
            value = result[name]
            if not isinstance(value, str) or not value or value != value.strip():
                return None
        if result["app_id"] != app_id or result["user_id"] != getattr(principal, "user_id", None):
            return None
        bound_workspace = getattr(principal, "workspace_id", None)
        if bound_workspace and result["workspace_id"] != bound_workspace:
            return None
        roles = _notification_grants(result["roles"])
        permissions = _notification_grants(result["permissions"])
        if roles is None or permissions is None:
            return None
        return {**result, "roles": roles, "permissions": permissions}

    async def call_before_module_execution(self, policy_input: Any) -> ModuleExecutionPolicyDecision:
        """Run fail-closed module execution policy hooks."""

        for hook in self._before_module_execution_hooks:
            try:
                res = hook(policy_input)
                if inspect.isawaitable(res):
                    res = await res
                decision = _normalize_policy_decision(res)
                if not decision.allowed:
                    return decision
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_BEFORE_MODULE_EXECUTION_ERROR: %s", exc)
                return ModuleExecutionPolicyDecision(
                    allowed=False,
                    reason="module execution policy hook failed",
                    audit_tags={"policy_hook_error": type(exc).__name__},
                )
        return ModuleExecutionPolicyDecision(allowed=True)

    async def call_module_dispatch_audit(self, audit_record: Any) -> None:
        """Send structured module dispatch audit metadata to optional hooks."""

        for hook in self._module_dispatch_audit_hooks:
            try:
                res = hook(audit_record)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_MODULE_DISPATCH_AUDIT_ERROR: %s", exc)

    async def call_module_reaction_audit(self, audit_record: Any) -> None:
        """Send structured event-reaction audit metadata to optional hooks."""

        for hook in self._module_reaction_audit_hooks:
            try:
                res = hook(audit_record)
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_MODULE_REACTION_AUDIT_ERROR: %s", exc)

    def call_workflow_ordering(self, workflow_names: list[str]) -> list[str]:
        """Reorder the workflow list for frontend display."""
        result = list(workflow_names)
        for hook in self._workflow_ordering_hooks:
            try:
                ordered = hook(result)
                if isinstance(ordered, list):
                    result = ordered
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_ORDERING_ERROR: %s", exc)
        return result

    def call_workflow_name_resolver(
        self,
        requested_workflow_name: str,
        workflow_names: list[str],
    ) -> str | None:
        """Resolve a requested workflow name against loaded workflow names."""
        names = list(workflow_names or [])
        for hook in self._workflow_name_resolver_hooks:
            try:
                resolved = hook(requested_workflow_name, names)
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.strip()
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_WORKFLOW_NAME_RESOLVER_ERROR: %s", exc)

        requested = str(requested_workflow_name or "").strip()
        if not requested:
            return None
        for name in names:
            if str(name).lower() == requested.lower():
                return str(name)
        return None

    async def call_ask_context(
        self,
        app_id: str,
        user_id: str,
        *,
        page_path: str | None = None,
        page_context: str | None = None,
        persistence_principal: Any = None,
        principal: Any = None,
    ) -> dict[str, Any]:
        """Collect host-provided workspace context for ask-mode exchanges.

        ``page_path`` is the route pattern of the page the user is asking
        from (when the client sends one), so hooks can resolve page-declared
        context. Best-effort UX context, never authority: a failing hook is
        logged and skipped, and earlier registrations win on key collisions.
        """
        merged: dict[str, Any] = {}
        for hook in self._ask_context_hooks:
            try:
                kwargs = dict(
                    app_id=app_id,
                    user_id=user_id,
                    page_path=page_path,
                    page_context=page_context,
                )
                # Existing host hooks need not accept authentication objects.
                # Only hooks declaring these runtime parameters receive them.
                parameters = inspect.signature(hook).parameters
                if "persistence_principal" in parameters:
                    kwargs["persistence_principal"] = persistence_principal
                if "principal" in parameters:
                    kwargs["principal"] = principal
                res = hook(**kwargs)
                if inspect.isawaitable(res):
                    res = await res
            except Exception as exc:
                logger.warning("PLATFORM_HOOKS_ASK_CONTEXT_ERROR: %s", exc)
                continue
            if isinstance(res, dict):
                for key, value in res.items():
                    merged.setdefault(str(key), value)
        return merged

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def has_chat_input_authority(self) -> bool:
        return bool(self._chat_input_authority_hooks)

    @property
    def has_module_scope_resolver(self) -> bool:
        return bool(self._module_scope_resolver_hooks)

    @property
    def has_notification_scope_resolver(self) -> bool:
        return bool(self._notification_scope_resolver_hooks)

    @property
    def has_before_module_execution(self) -> bool:
        return bool(self._before_module_execution_hooks)

    @property
    def has_module_dispatch_audit(self) -> bool:
        return bool(self._module_dispatch_audit_hooks)

    def summary(self) -> dict[str, Any]:
        return {
            "startup_hooks": len(self._startup_hooks),
            "chat_prereqs_hooks": len(self._chat_prereqs_hooks),
            "chat_session_fields_hooks": len(self._chat_session_fields_hooks),
            "chat_input_authority_hooks": len(self._chat_input_authority_hooks),
            "workflow_evidence_hooks": len(self._workflow_evidence_hooks),
            "module_permission_resolver_hooks": len(self._module_permission_resolver_hooks),
            "module_scope_resolver_hooks": len(self._module_scope_resolver_hooks),
            "notification_scope_resolver_hooks": len(self._notification_scope_resolver_hooks),
            "workflow_ordering_hooks": len(self._workflow_ordering_hooks),
            "workflow_name_resolver_hooks": len(self._workflow_name_resolver_hooks),
            "before_module_execution_hooks": len(self._before_module_execution_hooks),
            "module_dispatch_audit_hooks": len(self._module_dispatch_audit_hooks),
            "module_reaction_audit_hooks": len(self._module_reaction_audit_hooks),
            "ask_context_hooks": len(self._ask_context_hooks),
        }


def get_platform_hooks() -> PlatformHookRegistry:
    """Return the singleton PlatformHookRegistry, loading env extensions on first call."""
    return PlatformHookRegistry.get_instance()


def _normalize_policy_decision(value: Any) -> ModuleExecutionPolicyDecision:
    if isinstance(value, ModuleExecutionPolicyDecision):
        return value
    if isinstance(value, bool):
        return ModuleExecutionPolicyDecision(allowed=value)
    if isinstance(value, tuple) and value:
        allowed = bool(value[0])
        reason = str(value[1]) if len(value) > 1 and value[1] else None
        return ModuleExecutionPolicyDecision(allowed=allowed, reason=reason)
    if isinstance(value, dict):
        tags = value.get("audit_tags")
        return ModuleExecutionPolicyDecision(
            allowed=bool(value.get("allowed")),
            reason=str(value.get("reason")) if value.get("reason") else None,
            audit_tags=(
                {str(k): str(v) for k, v in tags.items()}
                if isinstance(tags, dict)
                else {}
            ),
        )
    return ModuleExecutionPolicyDecision(allowed=False, reason="invalid module execution policy decision")
