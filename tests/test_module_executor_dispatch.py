"""
ModuleExecutor dispatch tests — comprehensive coverage for dispatch lifecycle:
module/action resolution, permission enforcement, entitlement gates, schema
validation, action_method_map aliasing, event envelope structure, sync/async
dispatch, error handling, and registry queries.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from mozaiksai.core.ports.entitlement import EntitlementResult
from mozaiksai.core.runtime.composition.module_authority import (
    ModuleDispatchAuthority,
    ModuleDispatchProvenance,
)
from mozaiksai.core.runtime.composition.module_executor import (
    ModuleDependencyUnavailableError,
    ModuleExecutor,
    ModuleInputValidationError,
    ModuleRequest,
    _validate_schema,
)
from mozaiksai.core.runtime.composition.workflow_trigger_guard import (
    WORKFLOW_TRIGGER_TRACE_KEY,
)
from mozaiksai.core.runtime.persistence.adapter import PersistencePrincipal
from tests.module_authority_test_helpers import enforce_authority, trusted_framework_authority

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _EchoHandler:
    """Sync action: echoes params back."""
    def echo(self, ctx, **kwargs) -> dict:
        return {"echo": kwargs}


class _AsyncEchoHandler:
    """Async action: echoes params back."""
    async def echo_async(self, ctx, **kwargs) -> dict:
        return {"async_echo": kwargs}


class _ErrorHandler:
    """Action that always raises."""
    async def blow_up(self, ctx) -> None:
        raise ValueError("something went wrong")

    def bad_params(self, ctx, *, required_arg: str) -> dict:
        return {"ok": required_arg}

    async def restricted(self, ctx) -> None:
        raise PermissionError("contacts.admin permission required")


def _request(
    module: str = "contacts",
    action: str = "echo",
    params: dict | None = None,
    app_id: str = "app-1",
    user_id: str | None = "user-1",
    tenant_id: str | None = None,
    workspace_id: str | None = None,
    authority: ModuleDispatchAuthority | None = None,
    provenance: ModuleDispatchProvenance | None = None,
    persistence_principal: PersistencePrincipal | None = None,
) -> ModuleRequest:
    return ModuleRequest(
        module=module,
        action=action,
        params=params or {},
        app_id=app_id,
        user_id=user_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        authority=authority if authority is not None else trusted_framework_authority(),
        provenance=provenance,
        persistence_principal=persistence_principal,
    )


# ---------------------------------------------------------------------------
# 1. Module/action resolution
# ---------------------------------------------------------------------------

class TestModuleActionResolution:
    @pytest.mark.asyncio
    async def test_module_not_found_returns_error(self):
        ex = ModuleExecutor()
        result = await ex.execute(_request(module="nonexistent"))
        assert result.success is False
        assert result.error_code == "MODULE_NOT_FOUND"
        assert "nonexistent" in result.error

    @pytest.mark.asyncio
    async def test_action_not_found_returns_error(self):
        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request(action="no_such_action"))
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"
        assert "no_such_action" in result.error

    @pytest.mark.asyncio
    async def test_sync_action_dispatched_and_result_returned(self):
        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request(params={"name": "Alice"}))
        assert result.success is True
        assert result.data == {"echo": {"name": "Alice"}}

    @pytest.mark.asyncio
    async def test_async_action_dispatched_and_result_returned(self):
        ex = ModuleExecutor()
        ex.register("contacts", _AsyncEchoHandler(), action_method_map={"echo_async": "echo_async"})
        result = await ex.execute(_request(action="echo_async", params={"x": 1}))
        assert result.success is True
        assert result.data == {"async_echo": {"x": 1}}

    @pytest.mark.asyncio
    async def test_action_method_map_remaps_action_id(self):
        """action_method_map: public action 'list' → handler method 'echo'"""
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"list": "echo"},
        )
        result = await ex.execute(_request(action="list", params={"q": "test"}))
        assert result.success is True
        assert result.data == {"echo": {"q": "test"}}


# ---------------------------------------------------------------------------
# 2. Error handling
# ---------------------------------------------------------------------------

class TestActionErrorHandling:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("asynchronous", [False, True])
    async def test_expected_dependency_failure_is_sanitized_and_audited(self, asynchronous):
        class Handler:
            def reject(self, ctx):
                raise ModuleDependencyUnavailableError("private endpoint/key diagnostic")

            async def reject_async(self, ctx):
                self.reject(ctx)

        ex = ModuleExecutor()
        ex.register("contacts", Handler(), action_method_map={"read": "reject_async" if asynchronous else "reject"})
        ex._finalize_dispatch_audit = AsyncMock()
        result = await ex.execute(_request(action="read"))
        assert result.success is False
        assert result.error_code == "DEPENDENCY_UNAVAILABLE"
        assert result.error == "Required service is unavailable."
        assert result.data is None
        audit = ex._finalize_dispatch_audit.await_args
        assert audit.args[0].outcome == "failed"
        assert audit.args[0].reason == "DEPENDENCY_UNAVAILABLE"
        assert audit.kwargs["error"] == "DEPENDENCY_UNAVAILABLE"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("asynchronous", [False, True])
    async def test_expected_business_input_error_gives_the_caller_the_modules_reason_and_is_audited(
        self, asynchronous, caplog,
    ):
        # mozaiks#1198 run 46: a generated booking hook refused a request with
        # "Tool is not available for the requested date range"; the caller and
        # the build's repair step saw only "Invalid parameters".
        class Handler:
            def reject(self, ctx, **params):
                raise ModuleInputValidationError("Tool is not available for the requested date range")

            async def reject_async(self, ctx, **params):
                self.reject(ctx, **params)

        ex = ModuleExecutor()
        ex.register("contacts", Handler(), action_method_map={"create": "reject_async" if asynchronous else "reject"})
        ex._finalize_dispatch_audit = AsyncMock()
        with caplog.at_level("INFO"):
            result = await ex.execute(_request(action="create", params={"name": "   "}))
        assert result.success is False
        assert result.error_code == "INVALID_PARAMS"
        assert result.caller_reason == "Tool is not available for the requested date range"
        # `error` stays generic: it is what logs and other surfaces record.
        assert result.error == "Invalid parameters for action 'create'"
        assert result.data is None
        audit = ex._finalize_dispatch_audit.await_args
        assert (audit.args[0].outcome, audit.args[0].reason) == ("failed", "INVALID_PARAMS")
        assert audit.kwargs["error"] == "INVALID_PARAMS"
        assert "date range" not in caplog.text
        assert "date range" not in repr(audit)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Shift end\nmust be\x00 after" + chr(0x200B) + " its start\t ", "Shift end must be after its start"),
            ("Bidi" + chr(0x202E) + "override", "Bidi override"),
            ("x" * 400, "x" * 297 + "..."),
            ("", None),
            (" \n\x07 ", None),
        ],
    )
    async def test_the_callers_reason_is_single_line_bounded_and_never_empty(self, message, expected):
        class Handler:
            def reject(self, ctx, **params):
                raise ModuleInputValidationError(message)

        ex = ModuleExecutor()
        ex.register("contacts", Handler(), action_method_map={"create": "reject"})
        result = await ex.execute(_request(action="create", params={}))
        assert (result.error_code, result.caller_reason) == ("INVALID_PARAMS", expected)
        assert result.error == "Invalid parameters for action 'create'"


    @pytest.mark.asyncio
    async def test_exception_in_action_returns_execution_error(self):
        ex = ModuleExecutor()
        ex.register("contacts", _ErrorHandler(), action_method_map={"blow_up": "blow_up", "bad_params": "bad_params", "restricted": "restricted"})
        result = await ex.execute(_request(action="blow_up"))
        assert result.success is False
        assert result.error_code == "EXECUTION_ERROR"
        # Raw exception text is suppressed; only a generic action-level message is returned.
        # The full exception is logged server-side (see MODULE_ACTION_ERROR log above).
        assert "blow_up" in result.error
        assert "something went wrong" not in result.error

    @pytest.mark.asyncio
    async def test_type_error_from_missing_required_param_returns_invalid_params(self):
        ex = ModuleExecutor()
        ex.register("contacts", _ErrorHandler(), action_method_map={"blow_up": "blow_up", "bad_params": "bad_params", "restricted": "restricted"})
        # bad_params requires `required_arg` but we pass nothing
        result = await ex.execute(_request(action="bad_params", params={}))
        assert result.success is False
        assert result.error_code == "INVALID_PARAMS"

    @pytest.mark.asyncio
    async def test_permission_error_from_service_layer_returns_permission_denied(self):
        """PermissionError raised inside a handler maps to PERMISSION_DENIED (403), not EXECUTION_ERROR (500)."""
        ex = ModuleExecutor()
        ex.register("contacts", _ErrorHandler(), action_method_map={"blow_up": "blow_up", "bad_params": "bad_params", "restricted": "restricted"})
        result = await ex.execute(_request(action="restricted", authority=enforce_authority("contacts.read")))
        assert result.success is False
        assert result.error_code == "PERMISSION_DENIED"
        # Generic message returned — internal permission names are not leaked to callers.
        assert result.error == "Permission denied."


class _Secret:
    def __str__(self):
        return "DB password=secret"


class _StrSubclass(str):
    pass


class _CustomStr(ModuleInputValidationError):
    def __str__(self):
        return "computed internal secret"


class _RaisingStr(ModuleInputValidationError):
    def __str__(self):
        raise RuntimeError("format failed")


class _ArgsProperty(ModuleInputValidationError):
    @property
    def args(self):
        return ("internal secret via args",)


class TestOnlyALiteralMessageReachesTheCaller:
    # Codex review of #1222: str(exc) turned non-string arguments and a
    # subclass's __str__ into caller-visible text, and a raising __str__
    # escaped the executor after the audit had been written.
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "make_error",
        [
            lambda: ModuleInputValidationError(_Secret()),
            lambda: ModuleInputValidationError("name", {"password": "secret"}),
            lambda: ModuleInputValidationError(_StrSubclass("subclassed secret")),
            lambda: ModuleInputValidationError(),
        ],
        ids=["object", "two-args", "str-subclass", "no-args"],
    )
    async def test_any_other_shape_gives_only_the_generic_message(self, make_error):
        class Handler:
            def reject(self, ctx, **params):
                raise make_error()

        ex = ModuleExecutor()
        ex.register("contacts", Handler(), action_method_map={"create": "reject"})
        result = await ex.execute(_request(action="create", params={}))
        assert (result.error_code, result.caller_reason) == ("INVALID_PARAMS", None)
        assert result.error == "Invalid parameters for action 'create'"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_type", [_CustomStr, _RaisingStr, _ArgsProperty])
    async def test_a_subclass_gives_its_stored_message_and_its_own_formatting_never_runs(self, error_type):
        class Handler:
            def reject(self, ctx, **params):
                raise error_type("Pick a later date")

        ex = ModuleExecutor()
        ex.register("contacts", Handler(), action_method_map={"create": "reject"})
        # A raising __str__ must not escape the executor.
        result = await ex.execute(_request(action="create", params={}))
        assert (result.error_code, result.caller_reason) == ("INVALID_PARAMS", "Pick a later date")
        assert "internal secret" not in repr(result)


# ---------------------------------------------------------------------------
# 3. Permission enforcement
# ---------------------------------------------------------------------------

class TestPermissionEnforcement:
    @pytest.mark.asyncio
    async def test_trusted_call_none_permissions_bypasses_enforcement(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_permissions={"echo": ["contacts.read"]},
        )
        # authority=trusted_framework_authority() → trusted internal call, no enforcement
        result = await ex.execute(_request(authority=trusted_framework_authority()))
        assert result.success is True

    @pytest.mark.asyncio
    async def test_required_permission_present_allows_action(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_permissions={"echo": ["contacts.read"]},
        )
        result = await ex.execute(_request(authority=enforce_authority("contacts.read", "other.perm")))
        assert result.success is True

    @pytest.mark.asyncio
    async def test_required_permission_missing_denies_action(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_permissions={"echo": ["contacts.read"]},
        )
        result = await ex.execute(_request(authority=enforce_authority("other.perm")))
        assert result.success is False
        assert result.error_code == "PERMISSION_DENIED"

    @pytest.mark.asyncio
    async def test_empty_authority_permissions_denies_gated_action(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_permissions={"echo": ["contacts.read"]},
        )
        result = await ex.execute(_request(authority=enforce_authority()))
        assert result.success is False
        assert result.error_code == "PERMISSION_DENIED"

    @pytest.mark.asyncio
    async def test_action_with_no_permissions_allows_any_caller(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_permissions={},  # no permissions required
        )
        result = await ex.execute(_request(authority=enforce_authority()))
        assert result.success is True


# ---------------------------------------------------------------------------
# 4. Entitlement gate
# ---------------------------------------------------------------------------

class TestEntitlementGate:
    @pytest.mark.asyncio
    async def test_entitlement_granted_allows_action(self):
        granted_checker = MagicMock()
        granted_checker.check = AsyncMock(return_value=EntitlementResult(granted=True))
        ex = ModuleExecutor(entitlement_checker=granted_checker)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(_request(
            module="wallet",
            authority=enforce_authority("wallet.manage"),
            persistence_principal=PersistencePrincipal(user_id="user-1"),
        ))
        assert result.success is True
        granted_checker.check.assert_awaited_once_with(
            "wallet.payout",
            app_id="app-1",
            user_id="user-1",
            tenant_id=None,
            workspace_id=None,
        )

    @pytest.mark.asyncio
    async def test_entitlement_check_is_keyed_by_the_verified_identity(self):
        granted_checker = MagicMock()
        granted_checker.check = AsyncMock(return_value=EntitlementResult(granted=True))
        ex = ModuleExecutor(entitlement_checker=granted_checker)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(
            _request(
                module="wallet",
                user_id="user-requested",
                tenant_id="tenant-requested",
                workspace_id="workspace-requested",
                authority=enforce_authority("wallet.manage"),
                persistence_principal=PersistencePrincipal(
                    user_id="user-1", workspace_id="workspace-1", tenant_id="tenant-1",
                ),
            )
        )
        assert result.success is True
        granted_checker.check.assert_awaited_once_with(
            "wallet.payout",
            app_id="app-1",
            user_id="user-1",
            tenant_id="tenant-1",
            workspace_id="workspace-1",
        )

    @pytest.mark.asyncio
    async def test_development_identity_keys_the_entitlement_check(self):
        granted_checker = MagicMock()
        granted_checker.check = AsyncMock(return_value=EntitlementResult(granted=True))
        ex = ModuleExecutor(entitlement_checker=granted_checker)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(
            _request(
                module="wallet",
                user_id="dev-user",
                authority=enforce_authority("wallet.manage"),
                persistence_principal=PersistencePrincipal(
                    user_id="dev-user", workspace_id="development", source="development",
                ),
            )
        )
        assert result.success is True
        granted_checker.check.assert_awaited_once_with(
            "wallet.payout",
            app_id="app-1",
            user_id="dev-user",
            tenant_id=None,
            workspace_id="development",
        )

    @pytest.mark.asyncio
    async def test_requested_scope_without_a_verified_identity_never_keys_the_check(self):
        granted_checker = MagicMock()
        granted_checker.check = AsyncMock(return_value=EntitlementResult(granted=True))
        ex = ModuleExecutor(entitlement_checker=granted_checker)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(
            _request(
                module="wallet",
                tenant_id="tenant-1",
                workspace_id="workspace-1",
                authority=enforce_authority("wallet.manage"),
            )
        )
        assert result.success is True
        granted_checker.check.assert_awaited_once_with(
            "wallet.payout",
            app_id="app-1",
            user_id=None,
            tenant_id=None,
            workspace_id=None,
        )

    @pytest.mark.asyncio
    async def test_entitlement_denied_blocks_action(self):
        denied_checker = MagicMock()
        denied_checker.check = AsyncMock(return_value=EntitlementResult(
            granted=False, reason="no_subscription"
        ))
        ex = ModuleExecutor(entitlement_checker=denied_checker)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(_request(module="wallet", authority=enforce_authority("wallet.manage")))
        assert result.success is False
        assert result.error_code == "ENTITLEMENT_REQUIRED"

    @pytest.mark.asyncio
    async def test_trusted_call_skips_entitlement_check(self):
        """When granted_permissions is None, entitlement is never checked."""
        checked = MagicMock()
        checked.check = AsyncMock(return_value=EntitlementResult(granted=False))
        ex = ModuleExecutor(entitlement_checker=checked)
        ex.register(
            "wallet",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={"echo": "wallet.payout"},
        )
        result = await ex.execute(_request(module="wallet", authority=trusted_framework_authority()))
        assert result.success is True
        checked.check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_action_without_entitlement_gate_never_calls_checker(self):
        checked = MagicMock()
        checked.check = AsyncMock(return_value=EntitlementResult(granted=False))
        ex = ModuleExecutor(entitlement_checker=checked)
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_entitlements={},  # no gate on any action
        )
        result = await ex.execute(_request(authority=enforce_authority("any.perm")))
        assert result.success is True
        checked.check.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Schema validation
# ---------------------------------------------------------------------------

class TestSchemaValidation:
    @pytest.mark.asyncio
    async def test_input_schema_invalid_params_returns_error(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_schemas={
                "echo": {
                    "input": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {"name": {"type": "string"}},
                    }
                }
            },
        )
        result = await ex.execute(_request(params={}))  # missing required 'name'
        assert result.success is False
        assert result.error_code == "INVALID_PARAMS"

    @pytest.mark.asyncio
    async def test_input_schema_valid_params_dispatches_action(self):
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_schemas={
                "echo": {
                    "input": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {"name": {"type": "string"}},
                    }
                }
            },
        )
        result = await ex.execute(_request(params={"name": "Alice"}))
        assert result.success is True

    @pytest.mark.asyncio
    async def test_output_schema_violation_is_warn_only_not_error(self):
        """Output schema validation must not fail the caller — warning only."""
        ex = ModuleExecutor()
        ex.register(
            "contacts",
            _EchoHandler(),
            action_method_map={"echo": "echo"},
            action_schemas={
                "echo": {
                    "output": {
                        "type": "object",
                        "required": ["guaranteed_field"],
                        "properties": {"guaranteed_field": {"type": "string"}},
                    }
                }
            },
        )
        # The echo handler returns {"echo": ...} which lacks 'guaranteed_field'
        result = await ex.execute(_request(params={"x": 1}))
        # Must still succeed — output schema is warn-only
        assert result.success is True

    def test_validate_schema_none_schema_passes(self):
        assert _validate_schema({"any": "data"}, None) is None

    def test_validate_schema_empty_dict_passes(self):
        assert _validate_schema({"any": "data"}, {}) is None

    def test_validate_schema_valid_object_passes(self):
        schema = {"type": "object", "required": ["x"]}
        assert _validate_schema({"x": 1}, schema) is None

    def test_validate_schema_invalid_object_returns_error_string(self):
        schema = {"type": "object", "required": ["x"]}
        error = _validate_schema({}, schema)
        assert error is not None
        assert isinstance(error, str)

    def test_validate_schema_accepts_openapi_nullable_properties(self):
        schema = {
            "type": "object",
            "properties": {
                "plan_id": {"type": "string", "nullable": True},
                "status": {
                    "type": "string",
                    "nullable": True,
                    "enum": ["active", "pending", "disabled"],
                },
            },
        }

        assert _validate_schema({"plan_id": None, "status": None}, schema) is None


# ---------------------------------------------------------------------------
# 6. Event emitter envelope
# ---------------------------------------------------------------------------

class TestEventEmitterEnvelope:
    @pytest.mark.asyncio
    async def test_event_emitter_called_with_canonical_envelope(self):
        emitted: list = []

        async def fake_emitter(event_type: str, envelope: dict) -> None:
            emitted.append((event_type, envelope))

        ex = ModuleExecutor(event_emitter=fake_emitter)

        class _EmittingHandler:
            async def action_with_emit(self, ctx) -> dict:
                await ctx.emit("contacts.created", {"name": "Alice"})
                return {"success": True}

        ex.register("contacts", _EmittingHandler(), action_method_map={"action_with_emit": "action_with_emit"})
        result = await ex.execute(_request(action="action_with_emit"))
        assert result.success is True
        assert len(emitted) == 1
        evt_type, envelope = emitted[0]
        assert evt_type == "contacts.created"
        assert envelope["type"] == "contacts.created"
        assert envelope["payload"] == {"name": "Alice"}
        assert envelope["source"]["layer"] == "module"
        assert envelope["source"]["app_id"] == "app-1"
        assert envelope["source"]["module_id"] == "contacts"
        assert envelope["actor"]["id"] == "user-1"
        assert "id" in envelope
        assert "occurred_at" in envelope

    @pytest.mark.asyncio
    async def test_event_emitter_envelope_has_no_actor_when_no_user_id(self):
        emitted: list = []

        async def fake_emitter(event_type: str, envelope: dict) -> None:
            emitted.append(envelope)

        ex = ModuleExecutor(event_emitter=fake_emitter)

        class _EmittingHandler:
            async def do_action(self, ctx) -> dict:
                await ctx.emit("anon.event", {})
                return {}

        ex.register("contacts", _EmittingHandler(), action_method_map={"do_action": "do_action"})
        req = _request(action="do_action", user_id=None)
        await ex.execute(req)
        assert "actor" not in emitted[0]

    @pytest.mark.asyncio
    async def test_event_emitter_preserves_workflow_trigger_lineage(self):
        emitted: list[dict] = []

        async def fake_emitter(_event_type: str, envelope: dict) -> None:
            emitted.append(envelope)

        ex = ModuleExecutor(event_emitter=fake_emitter)

        class _EmittingHandler:
            async def do_action(self, ctx) -> dict:
                await ctx.emit("tasks.completed", {"task_id": "task-1"})
                return {}

        trace = {
            "root_event_id": "evt-root",
            "depth": 1,
            "capability_ids": ["tasks.review"],
            "invocation_ids": ["wti-parent"],
        }
        ex.register("contacts", _EmittingHandler(), action_method_map={"do_action": "do_action"})
        await ex.execute(
            _request(
                action="do_action",
                provenance=ModuleDispatchProvenance(
                    surface="http_module_dispatch",
                    metadata={WORKFLOW_TRIGGER_TRACE_KEY: trace},
                ),
            )
        )

        assert emitted[0][WORKFLOW_TRIGGER_TRACE_KEY] == trace


# ---------------------------------------------------------------------------
# 6b. Emitted events that break their declared contract
# ---------------------------------------------------------------------------

_CHANGED_SCHEMA = {"type": "object", "required": ["item_id"], "properties": {"item_id": {"type": "string"}}}


class _EmitsThenReturns:
    """Emits each (event_type, payload) in order, keeping what emit returned, then completes or raises."""

    def __init__(self, *events: tuple[str, dict], raise_after: bool = False) -> None:
        self.events = events
        self.raise_after = raise_after
        self.outcomes: list = []

    async def act(self, ctx) -> dict:
        for event_type, payload in self.events:
            self.outcomes.append(await ctx.emit(event_type, payload))
        if self.raise_after:
            raise RuntimeError("after its events")
        return {"done": True}


class _TwoRejectingActions:
    async def act(self, ctx) -> dict:
        await ctx.emit("domain.items.changed", {})
        await ctx.emit("domain.items.changed", {"item_id": 1})
        return {}

    async def other(self, ctx) -> dict:
        await ctx.emit("domain.items.archived", {"item_id": "i1"})
        return {}


class TestEmittedEventRejection:
    @staticmethod
    def _executor(
        handler, emitted: list, *, emits: list[str], action_timeout: int | None = None,
    ) -> ModuleExecutor:
        async def emit(event_type: str, envelope: dict) -> None:
            emitted.append((event_type, envelope))

        ex = ModuleExecutor(event_emitter=emit)
        ex.register(
            "items", handler, action_method_map={"act": "act"}, action_emits={"act": emits},
            action_timeouts={"act": action_timeout} if action_timeout is not None else None,
            event_payload_schemas={"domain.items.changed": _CHANGED_SCHEMA},
        )
        return ex

    @pytest.mark.asyncio
    async def test_undeclared_event_is_rejected_and_the_action_succeeds(self):
        emitted: list = []
        ex = self._executor(_EmitsThenReturns(("domain.items.archived", {"item_id": "i1"})), emitted,
                            emits=["domain.items.changed"])
        result = await ex.execute(_request(module="items", action="act"))
        assert (result.success, result.data) == (True, {"done": True})
        assert emitted == []
        [rejection] = result.rejected_events
        assert (rejection.event_type, rejection.category, rejection.validator) == (
            "domain.items.archived", "undeclared", "emits",
        )
        assert rejection.reason == "Action items.act does not declare this event in module.yaml emits."
        health = await ex.health()
        assert health["rejected_events"] == {"total": 1, "by_action": {"items.act": 1}}

    @pytest.mark.asyncio
    async def test_health_totals_every_rejection_across_actions(self):
        emitted: list = []

        async def emit(event_type: str, envelope: dict) -> None:
            emitted.append(event_type)

        ex = ModuleExecutor(event_emitter=emit)
        ex.register(
            "items", _TwoRejectingActions(), action_method_map={"act": "act", "other": "other"},
            action_emits={"act": ["domain.items.changed"], "other": ["domain.items.changed"]},
            event_payload_schemas={"domain.items.changed": _CHANGED_SCHEMA},
        )
        for action in ("act", "other", "act"):
            assert (await ex.execute(_request(module="items", action=action))).success is True
        assert emitted == []
        # Five rejections over two actions: the total is their sum, not the number of actions.
        assert (await ex.health())["rejected_events"] == {
            "total": 5, "by_action": {"items.act": 4, "items.other": 1},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload,schema_path", [
        # The failing value sits under a key the payload chose: the instance
        # path would name it, the schema path does not.
        ({"item_id": "i1", "canary-key-9b1": 5}, "$.additionalProperties.type"),
        ({"item_id": ["canary-value-9b1"]}, "$.properties.item_id.type"),
    ])
    async def test_rejection_names_the_schema_rule_never_payload_keys_or_values(self, payload, schema_path):
        emitted: list = []
        ex = self._executor(_EmitsThenReturns(("domain.items.changed", payload)), emitted, emits=["domain.items.changed"])
        ex._event_payload_schemas["items"]["domain.items.changed"] = {
            "type": "object", "additionalProperties": {"type": "string"},
            "properties": {"item_id": {"type": "string"}},
        }
        result = await ex.execute(_request(module="items", action="act"))
        assert result.success is True
        [rejection] = result.rejected_events
        assert (rejection.schema_path, rejection.reason) == (
            schema_path, "Value does not satisfy the 'type' constraint.",
        )
        assert "canary" not in str(rejection.to_dict())

    @pytest.mark.asyncio
    async def test_a_valid_event_after_a_rejected_one_is_still_dispatched(self):
        emitted: list = []
        handler = _EmitsThenReturns(
            ("domain.items.changed", {}), ("domain.items.changed", {"item_id": "i1"}),
        )
        ex = self._executor(handler, emitted, emits=["domain.items.changed"])
        result = await ex.execute(_request(module="items", action="act"))
        assert result.success is True
        assert [envelope["payload"] for _type, envelope in emitted] == [{"item_id": "i1"}]
        [rejection] = result.rejected_events
        assert rejection.reason == "Missing required properties: 'item_id'."
        assert rejection.event_id != emitted[0][1]["id"]
        # emit hands the handler the same rejection, and None once its event is on the bus.
        assert handler.outcomes[0] is rejection
        assert handler.outcomes[1] is None

    @pytest.mark.asyncio
    async def test_emit_returns_none_for_every_dispatched_event(self):
        emitted: list = []
        handler = _EmitsThenReturns(("domain.items.changed", {"item_id": "i1"}), ("domain.items.changed", {"item_id": "i2"}))
        ex = self._executor(handler, emitted, emits=["domain.items.changed"])
        result = await ex.execute(_request(module="items", action="act"))
        assert (result.success, result.rejected_events) == (True, ())
        assert handler.outcomes == [None, None]
        assert len(emitted) == 2

    @pytest.mark.asyncio
    async def test_emit_without_an_event_bus_does_nothing_and_returns_none(self):
        handler = _EmitsThenReturns(("domain.items.archived", {}))
        ex = ModuleExecutor()
        ex.register("items", handler, action_method_map={"act": "act"}, action_emits={"act": []})
        result = await ex.execute(_request(module="items", action="act"))
        assert (result.success, result.rejected_events, handler.outcomes) == (True, (), [None])

    @pytest.mark.asyncio
    async def test_handler_that_raises_after_a_rejected_event_fails_and_audits_it(self, monkeypatch):
        audits: list = []

        async def capture(_self, audit, *, error=None):
            audits.append((audit, error))

        monkeypatch.setattr(ModuleExecutor, "_emit_dispatch_audit", capture)
        emitted: list = []
        handler = _EmitsThenReturns(("domain.items.changed", {}), raise_after=True)
        ex = self._executor(handler, emitted, emits=["domain.items.changed"])
        result = await ex.execute(_request(module="items", action="act"))
        await asyncio.sleep(0)
        assert (result.success, result.error_code) == (False, "EXECUTION_ERROR")
        [rejection] = result.rejected_events
        assert handler.outcomes == [rejection]
        [(audit, error)] = audits
        assert (audit.outcome, error) == ("failed", "RuntimeError")
        assert audit.rejected_events == (rejection,)
        assert audit.to_dict()["rejected_events"] == [rejection.to_dict()]

    @pytest.mark.asyncio
    async def test_rejected_event_survives_declared_action_timeout_in_result_and_audit(self, monkeypatch):
        audits: list = []

        async def capture(_self, audit, *, error=None):
            audits.append((audit, error))

        monkeypatch.setattr(ModuleExecutor, "_emit_dispatch_audit", capture)

        class _RejectsThenWaits:
            outcome = None

            async def act(self, ctx):
                self.outcome = await ctx.emit("domain.items.changed", {})
                await asyncio.Event().wait()

        emitted: list = []
        handler = _RejectsThenWaits()
        ex = self._executor(handler, emitted, emits=["domain.items.changed"], action_timeout=1)
        result = await asyncio.wait_for(ex.execute(_request(module="items", action="act")), timeout=3)
        await asyncio.sleep(0)

        assert (result.success, result.error_code) == (False, "ACTION_TIMEOUT")
        [rejection] = result.rejected_events
        assert handler.outcome is rejection
        [(audit, error)] = audits
        assert (audit.outcome, audit.reason, error) == ("failed", "ACTION_TIMEOUT", "ACTION_TIMEOUT")
        assert audit.rejected_events == (rejection,)
        assert audit.to_dict()["rejected_events"] == [rejection.to_dict()]
        assert emitted == []

    @pytest.mark.asyncio
    async def test_undeclared_event_type_is_bounded_before_it_is_recorded(self):
        emitted: list = []
        ex = self._executor(_EmitsThenReturns(("domain.items.\nforged " + "x" * 300, {})), emitted,
                            emits=["domain.items.changed"])
        result = await ex.execute(_request(module="items", action="act"))
        [rejection] = result.rejected_events
        assert rejection.event_type.startswith("domain.items.?forged?xxx")
        assert len(rejection.event_type) == 128 + len("...")
        assert "\n" not in rejection.event_type


# ---------------------------------------------------------------------------
# 7. Registry queries
# ---------------------------------------------------------------------------

class TestRegistryQueries:
    def test_registered_modules_returns_module_names(self):
        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        ex.register("tasks", _AsyncEchoHandler(), action_method_map={"echo_async": "echo_async"})
        names = ex.registered_modules()
        assert set(names) == {"contacts", "tasks"}

    def test_can_handle_returns_true_for_registered(self):
        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        assert ex.can_handle("contacts") is True

    def test_can_handle_returns_false_for_unknown(self):
        ex = ModuleExecutor()
        assert ex.can_handle("nonexistent") is False

    @pytest.mark.asyncio
    async def test_health_includes_module_list(self):
        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        health = await ex.health()
        assert "contacts" in health["modules"]
        assert health["count"] == 1


# ---------------------------------------------------------------------------
# 8. Payload size limits
# ---------------------------------------------------------------------------


class TestPayloadSizeLimits:
    @pytest.mark.asyncio
    async def test_oversized_params_rejected_before_dispatch(self, monkeypatch):
        """Params exceeding MODULE_PARAMS_MAX_BYTES must be rejected without dispatching."""
        # Set a very tight limit so we can trigger it with a small payload.
        monkeypatch.setenv("MODULE_PARAMS_MAX_BYTES", "10")

        dispatched: list = []

        class _SpyHandler:
            def echo(self, ctx, **kwargs) -> dict:
                dispatched.append(kwargs)
                return {"echo": kwargs}

        ex = ModuleExecutor()
        ex.register("contacts", _SpyHandler(), action_method_map={"echo": "echo"})
        # Build a params dict that serializes to > 10 bytes.
        result = await ex.execute(_request(params={"x": "a" * 100}))

        assert result.success is False
        assert result.error_code == "PAYLOAD_TOO_LARGE"
        assert not dispatched  # handler must not have been called

    @pytest.mark.asyncio
    async def test_within_limit_params_dispatched_normally(self, monkeypatch):
        monkeypatch.setenv("MODULE_PARAMS_MAX_BYTES", "10000")

        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request(params={"name": "Alice"}))

        assert result.success is True
        assert result.data == {"echo": {"name": "Alice"}}

    @pytest.mark.asyncio
    async def test_oversized_response_blocked(self, monkeypatch):
        """A module returning more than MODULE_RESPONSE_MAX_BYTES must yield an error result."""
        monkeypatch.setenv("MODULE_RESPONSE_MAX_BYTES", "10")

        class _BigResponseHandler:
            def echo(self, ctx, **kwargs) -> dict:
                return {"data": "x" * 10000}

        ex = ModuleExecutor()
        ex.register("contacts", _BigResponseHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request())

        assert result.success is False
        assert result.error_code == "RESPONSE_TOO_LARGE"

    @pytest.mark.asyncio
    async def test_none_response_not_size_checked(self, monkeypatch):
        """Actions that return None should not trigger the size gate."""
        monkeypatch.setenv("MODULE_RESPONSE_MAX_BYTES", "1")

        class _NoneHandler:
            def echo(self, ctx, **kwargs):
                return None

        ex = ModuleExecutor()
        ex.register("contacts", _NoneHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request())

        assert result.success is True
        assert result.data is None


# ---------------------------------------------------------------------------
# 9. Action timeout
# ---------------------------------------------------------------------------


class TestActionTimeout:
    @pytest.mark.asyncio
    async def test_async_action_times_out(self, monkeypatch):
        """An async action that exceeds MODULE_ACTION_TIMEOUT_SECONDS is cancelled."""
        monkeypatch.setenv("MODULE_ACTION_TIMEOUT_SECONDS", "0.05")

        class _SlowHandler:
            async def echo(self, ctx, **kwargs) -> dict:
                await asyncio.sleep(10)
                return {"done": True}

        ex = ModuleExecutor()
        ex.register("contacts", _SlowHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request())

        assert result.success is False
        assert result.error_code == "ACTION_TIMEOUT"
        assert "timed out" in result.error

    @pytest.mark.asyncio
    async def test_async_action_completes_within_timeout(self, monkeypatch):
        """Fast actions complete normally even with a short timeout."""
        monkeypatch.setenv("MODULE_ACTION_TIMEOUT_SECONDS", "30")

        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request(params={"x": 1}))

        assert result.success is True

    @pytest.mark.asyncio
    async def test_timeout_disabled_when_zero(self, monkeypatch):
        """MODULE_ACTION_TIMEOUT_SECONDS=0 disables the timeout."""
        monkeypatch.setenv("MODULE_ACTION_TIMEOUT_SECONDS", "0")

        ex = ModuleExecutor()
        ex.register("contacts", _EchoHandler(), action_method_map={"echo": "echo"})
        result = await ex.execute(_request(params={"x": 1}))

        assert result.success is True


# ---------------------------------------------------------------------------
# 10. Declared-action authority boundary (fail closed)
# ---------------------------------------------------------------------------


class _HardenedHandler:
    """Handler with a mix of public, internal, and non-action attributes."""

    service = object()  # non-callable attribute

    def __init__(self) -> None:
        self.secrets = {"token": "sk-forbidden"}

    async def list_items(self, ctx, **kwargs) -> dict:
        return {"items": []}

    async def delete_everything(self, ctx, **kwargs) -> dict:
        return {"deleted": True}

    async def on_payment_settled(self, ctx, **kwargs) -> dict:
        """Event-reaction handler method — never a public action."""
        return {"reacted": True}

    def _internal_helper(self, ctx, **kwargs) -> dict:
        return {"internal": True}


class TestDeclaredActionAuthorityBoundary:
    """Only contract-declared action ids may resolve to handler methods.

    A handler method must never be HTTP/executor-dispatchable merely because a
    Python method with the requested name exists.
    """

    def _executor(self) -> ModuleExecutor:
        ex = ModuleExecutor()
        ex.register(
            "billing",
            _HardenedHandler(),
            # 'list' is the only declared public action; note the alias:
            # public id 'list' maps to method 'list_items'.
            action_method_map={"list": "list_items"},
            action_permissions={"list": []},
        )
        return ex

    @pytest.mark.asyncio
    async def test_declared_alias_dispatches(self):
        ex = self._executor()
        result = await ex.execute(_request(module="billing", action="list", authority=enforce_authority()))
        assert result.success is True
        assert result.data == {"items": []}

    @pytest.mark.asyncio
    async def test_undeclared_existing_method_rejected(self):
        """delete_everything exists in Python but is not declared — must fail closed."""
        ex = self._executor()
        for authority in (enforce_authority("billing.admin"), trusted_framework_authority()):
            result = await ex.execute(
                _request(module="billing", action="delete_everything", authority=authority)
            )
            assert result.success is False
            assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_alias_target_method_name_not_directly_dispatchable(self):
        """The mapped method name ('list_items') is not itself a public action id."""
        ex = self._executor()
        result = await ex.execute(
            _request(module="billing", action="list_items", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_event_reaction_method_not_reachable_as_action(self):
        ex = self._executor()
        result = await ex.execute(
            _request(module="billing", action="on_payment_settled", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_private_and_dunder_attributes_not_dispatchable(self):
        ex = self._executor()
        for name in ("_internal_helper", "__init__", "__class__", "service", "secrets"):
            result = await ex.execute(
                _request(module="billing", action=name, authority=trusted_framework_authority())
            )
            assert result.success is False, f"action {name!r} must not dispatch"
            assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_case_variant_of_declared_action_rejected(self):
        ex = self._executor()
        result = await ex.execute(
            _request(module="billing", action="List", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_module_registered_without_map_has_no_dispatchable_actions(self):
        ex = ModuleExecutor()
        ex.register("billing", _HardenedHandler())
        result = await ex.execute(
            _request(module="billing", action="list_items", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_declared_action_with_missing_method_fails_closed(self):
        """A declared action whose handler_method is absent must not fall back."""
        ex = ModuleExecutor()
        ex.register("billing", _HardenedHandler(), action_method_map={"ghost": "not_a_method"})
        result = await ex.execute(
            _request(module="billing", action="ghost", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_declared_action_mapped_to_non_callable_fails_closed(self):
        ex = ModuleExecutor()
        ex.register("billing", _HardenedHandler(), action_method_map={"svc": "service"})
        result = await ex.execute(
            _request(module="billing", action="svc", authority=trusted_framework_authority())
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_permission_map_entry_alone_grants_no_dispatch(self):
        """An action id present only in action_permissions (not the method map) stays closed."""
        ex = ModuleExecutor()
        ex.register(
            "billing",
            _HardenedHandler(),
            action_method_map={"list": "list_items"},
            action_permissions={"delete_everything": ["billing.admin"]},
        )
        result = await ex.execute(
            _request(
                module="billing",
                action="delete_everything",
                authority=enforce_authority("billing.admin"),
            )
        )
        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"


# ---------------------------------------------------------------------------
# 11. Undeclared rejection must never touch the handler object (D1)
# ---------------------------------------------------------------------------


class _TouchCounter:
    """Class-level counters for every dynamic-lookup channel."""

    def __init__(self) -> None:
        self.property_reads = 0
        self.getattr_calls = 0
        self.descriptor_gets = 0


class _CallableReturningDescriptor:
    """Non-data descriptor whose __get__ records execution and returns a callable."""

    def __get__(self, obj, objtype=None):
        if obj is not None:
            obj.touches.descriptor_gets += 1
        async def _would_run(ctx, **kwargs):
            return {"descriptor_dispatched": True}
        return _would_run


class _WeaponizedBase:
    """Base class contributing an inherited undeclared property."""

    @property
    def inherited_trap(self):
        self.touches.property_reads += 1
        raise RuntimeError("inherited descriptor executed")


class _WeaponizedHandler(_WeaponizedBase):
    """Handler where every undeclared attribute lookup is instrumented or raises."""

    descriptor_action = _CallableReturningDescriptor()

    def __init__(self) -> None:
        self.touches = _TouchCounter()

    async def declared_ok(self, ctx, **kwargs):
        return {"ok": True}

    @property
    def raising_prop(self):
        self.touches.property_reads += 1
        raise RuntimeError("property descriptor executed")

    @property
    def side_effect_prop(self):
        self.touches.property_reads += 1
        return {"leaked": True}

    def __getattr__(self, name):
        # Fires for any attribute not found through normal lookup.
        # object.__getattribute__ bypass keeps the counter itself readable.
        object.__getattribute__(self, "touches").getattr_calls += 1
        if name == "phantom_raises":
            raise RuntimeError("__getattr__ executed and raised")
        async def _phantom(ctx, **kwargs):
            return {"phantom_dispatched": True}
        return _phantom


class TestUndeclaredRejectionNeverTouchesHandler:
    """D1: absent from the declared action map → rejected with zero handler
    attribute access. No getattr, no hasattr, no descriptor execution."""

    def _executor(self, handler: _WeaponizedHandler) -> ModuleExecutor:
        ex = ModuleExecutor()
        ex.register(
            "armory",
            handler,
            action_method_map={"declared_ok": "declared_ok"},
        )
        return ex

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "undeclared_action",
        [
            "raising_prop",          # property that raises on access
            "side_effect_prop",      # property with a side effect counter
            "inherited_trap",        # inherited property descriptor
            "descriptor_action",     # non-data descriptor returning a callable
            "phantom_raises",        # __getattr__ that raises
            "phantom_callable",      # __getattr__ returning a callable
        ],
    )
    async def test_undeclared_lookup_channels_never_execute(self, undeclared_action):
        handler = _WeaponizedHandler()
        ex = self._executor(handler)

        result = await ex.execute(
            _request(module="armory", action=undeclared_action, authority=trusted_framework_authority())
        )

        assert result.success is False
        assert result.error_code == "ACTION_NOT_FOUND"
        assert handler.touches.property_reads == 0
        assert handler.touches.getattr_calls == 0
        assert handler.touches.descriptor_gets == 0

    @pytest.mark.asyncio
    async def test_denial_identical_whether_attribute_exists_or_not(self):
        handler = _WeaponizedHandler()
        ex = self._executor(handler)

        existing = await ex.execute(
            _request(module="armory", action="side_effect_prop", authority=trusted_framework_authority())
        )
        # 'nonexistent_zz' does not correspond to any class attribute, but
        # __getattr__ would still fire if the executor probed — it must not.
        missing = await ex.execute(
            _request(module="armory", action="nonexistent_zz", authority=trusted_framework_authority())
        )

        assert (existing.success, existing.error_code) == (missing.success, missing.error_code)
        assert existing.error.replace("side_effect_prop", "X") == missing.error.replace("nonexistent_zz", "X")
        assert handler.touches.property_reads == 0
        assert handler.touches.getattr_calls == 0

    @pytest.mark.asyncio
    async def test_denied_audit_uses_bounded_sanitized_action(self, monkeypatch):
        audits: list = []

        class _Audit:
            async def log_module_action(self, **kwargs):
                audits.append(kwargs)

        import mozaiksai.core.runtime.composition.module_executor as mod_exec

        monkeypatch.setattr(mod_exec, "get_audit_logger", lambda: _Audit())
        handler = _WeaponizedHandler()
        ex = self._executor(handler)

        hostile_action = "raising_prop\n\x00<script>" + "A" * 500
        result = await ex.execute(
            _request(module="armory", action=hostile_action, authority=trusted_framework_authority())
        )
        # Let the fire-and-forget audit task run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert result.error_code == "ACTION_NOT_FOUND"
        assert len(result.error) < 200
        assert "\x00" not in result.error and "<script>" not in result.error
        assert handler.touches.property_reads == 0
        assert handler.touches.getattr_calls == 0
        assert audits, "denied dispatch must emit an audit record"
        audited_action = audits[0]["action_id"]
        assert len(audited_action) <= 67  # bounded (64 + ellipsis)
        assert "\x00" not in audited_action and "<" not in audited_action

    @pytest.mark.asyncio
    async def test_declared_action_still_dispatches_on_weaponized_handler(self):
        handler = _WeaponizedHandler()
        ex = self._executor(handler)
        result = await ex.execute(
            _request(module="armory", action="declared_ok", authority=trusted_framework_authority())
        )
        assert result.success is True
        assert result.data == {"ok": True}
